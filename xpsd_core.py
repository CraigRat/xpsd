"""Core configuration, backup, state-resolution, and asset utilities for XPSD.

This module is shared by both the CLI runtime bridge (`xpsd.py`) and the dark
Tkinter configuration studio (`xpsd_gui.py`). It provides:

- Backward-compatible normalization from legacy v1 layouts (`layout.json`,
  `profiles/c172.json`, `profiles/c208.json`) to the v2 flat-file schema.
- Defensive parsing and recovery for corrupted profile, settings, and dataref
  cache JSON files, including automatic quarantine and latest-valid-backup lookup.
- Atomic flat-file JSON writes (`tempfile` + `os.fsync` + `os.replace`) and
  timestamped backup rotation inside `backups/`.
- Button visual resolution (labels, colors, LED indicator bars, multi-state
  matching, and read-only format strings).
- Static and animated image (GIF / WebP / APNG / PNG) inspection, frame loading,
  resizing import, and multi-frame GIF assembly.
- X-Plane 12 Local Web API (`/api/v2/` with `/api/v1/` fallback) and offline
  `DataRefs.txt` / `Commands.txt` catalog synchronization and filtering.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageSequence, UnidentifiedImageError

# --- Project Path & Hardware Constants ---
PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_PROFILES_DIR = PROJECT_ROOT / "profiles"
DEFAULT_ASSETS_DIR = PROJECT_ROOT / "assets"
DEFAULT_BACKUPS_DIR = PROJECT_ROOT / "backups"
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "settings.json"
DEFAULT_DATAREF_CACHE_PATH = PROJECT_ROOT / "datarefs_cache.json"
BRIDGE_STATE_PATH = PROJECT_ROOT / ".xpsd_bridge.json"
BRIDGE_RELOAD_PATH = PROJECT_ROOT / ".xpsd_reload.json"

DECK_COLS = 5
DECK_ROWS = 3
KEY_COUNT = DECK_COLS * DECK_ROWS  # 15 keys (0..14)

SCHEMA_VERSION = 2

BUTTON_MODES = (
    "write_only",
    "toggle_led",
    "stateful",
    "read_only",
    "nav",
)

MODE_LABELS = {
    "write_only": "Action / Write-Only",
    "toggle_led": "Toggle + LED Bar",
    "stateful": "Multi-State Feedback",
    "read_only": "Read-Only Telemetry",
    "nav": "Page Navigation",
}

ACTION_TYPES = ("vjoy", "hotkey", "xp_command", "xp_dataref", "command", "nav", "none")

ACTION_LABELS = {
    "vjoy": "Virtual Joystick (BTN_*)",
    "hotkey": "Keyboard Hotkey (KEY_*)",
    "xp_command": "X-Plane Command (UDP CMND)",
    "xp_dataref": "Write X-Plane Dataref (UDP DREF)",
    "command": "Shell Command / Script",
    "nav": "Switch Page / Screen",
    "none": "None (Display Only)",
}

DREF_WRITE_MODES = ("set", "toggle", "momentary")

DREF_WRITE_MODE_LABELS = {
    "set": "Set Value on Press",
    "toggle": "Toggle Value / Off Value",
    "momentary": "Hold Value (Off on Release)",
}

PROFILE_CATEGORIES = (
    "X-Plane",
    "Game",
    "Desktop Tool",
    "Streaming / Media",
    "Other",
)

SUPPORTED_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".apng", ".tif", ".tiff")
SUPPORTED_ANIM_EXTS = (".gif", ".webp", ".apng", ".png")

VJOY_NAMES: List[str] = [f"BTN_{i}" for i in range(256)]

COMMON_HOTKEYS: List[str] = [
    # Function keys
    *[f"KEY_F{i}" for i in range(1, 25)],
    # Modifiers
    "KEY_LEFTCTRL",
    "KEY_RIGHTCTRL",
    "KEY_LEFTSHIFT",
    "KEY_RIGHTSHIFT",
    "KEY_LEFTALT",
    "KEY_RIGHTALT",
    "KEY_LEFTMETA",
    # Letters
    *[f"KEY_{ch}" for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"],
    # Digits
    *[f"KEY_{d}" for d in "0123456789"],
    # Navigation & editing
    "KEY_ESC",
    "KEY_TAB",
    "KEY_ENTER",
    "KEY_SPACE",
    "KEY_BACKSPACE",
    "KEY_DELETE",
    "KEY_INSERT",
    "KEY_HOME",
    "KEY_END",
    "KEY_PAGEUP",
    "KEY_PAGEDOWN",
    "KEY_UP",
    "KEY_DOWN",
    "KEY_LEFT",
    "KEY_RIGHT",
    # Punctuation
    "KEY_MINUS",
    "KEY_EQUAL",
    "KEY_LEFTBRACE",
    "KEY_RIGHTBRACE",
    "KEY_SEMICOLON",
    "KEY_APOSTROPHE",
    "KEY_GRAVE",
    "KEY_BACKSLASH",
    "KEY_COMMA",
    "KEY_DOT",
    "KEY_SLASH",
    # Media & volume
    "KEY_VOLUMEUP",
    "KEY_VOLUMEDOWN",
    "KEY_MUTE",
    "KEY_PLAYPAUSE",
    "KEY_STOPCD",
    "KEY_NEXTSONG",
    "KEY_PREVIOUSSONG",
    "KEY_RECORD",
    # Numpad
    *[f"KEY_KP{d}" for d in range(10)],
    "KEY_KPENTER",
    "KEY_KPPLUS",
    "KEY_KPMINUS",
    "KEY_KPASTERISK",
    "KEY_KPSLASH",
    "KEY_KPDOT",
    "KEY_SYSRQ",
    "KEY_PAUSE",
]

# Curated X-Plane 12 datarefs for quick selection in the GUI
COMMON_XPLANE_DATAREFS: List[Tuple[str, str]] = [
    ("Autopilot Mode (0=Off, 1=FD, 2=On)", "sim/cockpit/autopilot/autopilot_mode"),
    ("Flight Director Mode", "sim/cockpit2/autopilot/flight_director_mode"),
    ("Elevator Trim (-1..1)", "sim/cockpit2/controls/elevator_trim"),
    ("Aileron Trim (-1..1)", "sim/cockpit2/controls/aileron_trim"),
    ("Rudder Trim (-1..1)", "sim/cockpit2/controls/rudder_trim"),
    ("Flap Handle Ratio (0..1)", "sim/cockpit2/controls/flap_ratio"),
    ("Flap Actual Ratio (0..1)", "sim/flightmodel2/controls/flap1_deploy_ratio"),
    ("Parking Brake Ratio (0..1)", "sim/cockpit2/controls/parking_brake_ratio"),
    ("Gear Handle Down (0/1)", "sim/cockpit2/controls/gear_handle_down"),
    ("Landing Lights On (0/1)", "sim/cockpit2/switches/landing_lights_on"),
    ("Taxi Lights On (0/1)", "sim/cockpit2/switches/taxi_light_on"),
    ("Nav Lights On (0/1)", "sim/cockpit2/switches/navigation_lights_on"),
    ("Beacon Lights On (0/1)", "sim/cockpit2/switches/beacon_on"),
    ("Strobe Lights On (0/1)", "sim/cockpit2/switches/strobe_lights_on"),
    ("Battery On (0/1)", "sim/cockpit2/electrical/battery_on[0]"),
    ("Avionics Power On (0/1)", "sim/cockpit2/switches/avionics_power_on"),
    ("Master Caution (0/1)", "sim/cockpit2/annunciators/master_caution"),
    ("Master Warning (0/1)", "sim/cockpit2/annunciators/master_warning"),
    ("Pitot Heat On (0/1)", "sim/cockpit2/ice/ice_pitot_heat_on_pilot"),
    ("COM1 Active Freq (10kHz, e.g. 12700)", "sim/cockpit2/radios/actuators/com1_frequency_hz"),
    ("COM1 Active Freq 8.33kHz (kHz, e.g. 127000)", "sim/cockpit2/radios/actuators/com1_frequency_hz_833"),
    ("HDG Bug (deg)", "sim/cockpit2/autopilot/heading_dial_deg_mag_pilot"),
    ("ALT Dial (ft)", "sim/cockpit2/autopilot/altitude_dial_ft"),
    ("VS Dial (fpm)", "sim/cockpit2/autopilot/vvi_dial_fpm"),
    ("IAS Indicated (kt)", "sim/cockpit2/gauges/indicators/airspeed_kts_pilot"),
    ("Altitude Indicated (ft)", "sim/cockpit2/gauges/indicators/altitude_ft_pilot"),
    ("Heading Indicated (deg)", "sim/cockpit2/gauges/indicators/heading_electric_deg_mag_pilot"),
]

# Curated X-Plane 12 commands for quick selection in the GUI
COMMON_XPLANE_COMMANDS: List[Tuple[str, str]] = [
    ("Autopilot Servos Toggle", "sim/autopilot/servos_toggle"),
    ("Autopilot Flight Director Toggle", "sim/autopilot/fdir_toggle"),
    ("Autopilot Heading Mode", "sim/autopilot/heading"),
    ("Autopilot NAV Mode", "sim/autopilot/NAV"),
    ("Autopilot Altitude Hold", "sim/autopilot/altitude_hold"),
    ("Autopilot Vertical Speed", "sim/autopilot/vertical_speed"),
    ("Autopilot Approach Mode", "sim/autopilot/approach"),
    ("Heading Bug Up", "sim/autopilot/heading_up"),
    ("Heading Bug Down", "sim/autopilot/heading_down"),
    ("Pitch Trim Up", "sim/flight_controls/pitch_trim_up"),
    ("Pitch Trim Down", "sim/flight_controls/pitch_trim_down"),
    ("Flaps Down One Notch", "sim/flight_controls/flaps_down"),
    ("Flaps Up One Notch", "sim/flight_controls/flaps_up"),
    ("Landing Gear Toggle", "sim/flight_controls/landing_gear_toggle"),
    ("Parking Brake Toggle", "sim/flight_controls/brakes_toggle_max"),
    ("Landing Lights Toggle", "sim/lights/landing_lights_toggle"),
    ("Taxi Lights Toggle", "sim/lights/taxi_lights_toggle"),
    ("Nav Lights Toggle", "sim/lights/nav_lights_toggle"),
    ("Beacon Lights Toggle", "sim/lights/beacon_lights_toggle"),
    ("Strobe Lights Toggle", "sim/lights/strobe_lights_toggle"),
    ("COM1 Flip Standby", "sim/radios/com1_standy_flip"),
    ("NAV1 Flip Standby", "sim/radios/nav1_standy_flip"),
    ("Sim Pause Toggle", "sim/operation/pause_toggle"),
]

# Common feedback dataref value scaling presets for the GUI
DATAREF_SCALE_PRESETS: List[Tuple[str, float]] = [
    ("× 1 (Raw)", 1.0),
    ("÷ 10 (× 0.1)", 0.1),
    ("÷ 100 (× 0.01 — NAV / 25kHz 11250 → 112.50)", 0.01),
    ("÷ 1000 (× 0.001 — COM1 8.33kHz 127000 → 127.000)", 0.001),
    ("× 100 (Ratio 0.5 → 50%)", 100.0),
]

# Mapping from Tkinter keysyms to Linux uinput KEY_* names
TK_KEYSYM_TO_UINPUT: Dict[str, str] = {
    "Control_L": "KEY_LEFTCTRL",
    "Control_R": "KEY_RIGHTCTRL",
    "Shift_L": "KEY_LEFTSHIFT",
    "Shift_R": "KEY_RIGHTSHIFT",
    "Alt_L": "KEY_LEFTALT",
    "Alt_R": "KEY_RIGHTALT",
    "Super_L": "KEY_LEFTMETA",
    "Super_R": "KEY_RIGHTMETA",
    "Escape": "KEY_ESC",
    "Tab": "KEY_TAB",
    "Return": "KEY_ENTER",
    "KP_Enter": "KEY_KPENTER",
    "space": "KEY_SPACE",
    "BackSpace": "KEY_BACKSPACE",
    "Delete": "KEY_DELETE",
    "Insert": "KEY_INSERT",
    "Home": "KEY_HOME",
    "End": "KEY_END",
    "Prior": "KEY_PAGEUP",
    "Next": "KEY_PAGEDOWN",
    "Up": "KEY_UP",
    "Down": "KEY_DOWN",
    "Left": "KEY_LEFT",
    "Right": "KEY_RIGHT",
    "minus": "KEY_MINUS",
    "equal": "KEY_EQUAL",
    "bracketleft": "KEY_LEFTBRACE",
    "bracketright": "KEY_RIGHTBRACE",
    "semicolon": "KEY_SEMICOLON",
    "apostrophe": "KEY_APOSTROPHE",
    "grave": "KEY_GRAVE",
    "backslash": "KEY_BACKSLASH",
    "comma": "KEY_COMMA",
    "period": "KEY_DOT",
    "slash": "KEY_SLASH",
    "Print": "KEY_SYSRQ",
    "Pause": "KEY_PAUSE",
    "KP_Add": "KEY_KPPLUS",
    "KP_Subtract": "KEY_KPMINUS",
    "KP_Multiply": "KEY_KPASTERISK",
    "KP_Divide": "KEY_KPSLASH",
    "KP_Decimal": "KEY_KPDOT",
}
for _idx in range(1, 25):
    TK_KEYSYM_TO_UINPUT[f"F{_idx}"] = f"KEY_F{_idx}"
for _ch in "abcdefghijklmnopqrstuvwxyz":
    TK_KEYSYM_TO_UINPUT[_ch] = f"KEY_{_ch.upper()}"
    TK_KEYSYM_TO_UINPUT[_ch.upper()] = f"KEY_{_ch.upper()}"
for _digit in "0123456789":
    TK_KEYSYM_TO_UINPUT[_digit] = f"KEY_{_digit}"
    TK_KEYSYM_TO_UINPUT[f"KP_{_digit}"] = f"KEY_KP{_digit}"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "xp_ip": "127.0.0.1",
    "xp_port": 49000,
    "listen_port": 49005,
    "xp_api_port": 8086,
    "telemetry_freq": 10,
    "max_backups": 25,
    "backups_dir": "backups",
    "last_profile": "",
    "show_bindings_overlay": True,
    "play_animations": True,
}


# --- Custom Exceptions ---
class ConfigCorruptedError(ValueError):
    """Raised when a configuration JSON file is unreadable, truncated, or structurally invalid.

    Attributes:
        path: Path to the corrupted configuration file.
        reason: Human-readable explanation of why parsing or validation failed.
        latestBackup: Optional path to the newest valid backup that can restore this file.
    """

    def __init__(self, path: Path | str, reason: str, latestBackup: Optional[Path] = None):
        """Initialize the error with the offending file path, reason, and optional recovery backup."""
        self.path = Path(path)
        self.reason = reason
        self.latestBackup = latestBackup
        super().__init__(f"Corrupted configuration file '{self.path}': {reason}")


# --- Scalar Coercion & Validation Utilities ---
def _safe_int(val: Any, fallback: int) -> int:
    """Safely convert a value to an integer, ignoring booleans and invalid strings.

    Args:
        val: Candidate value to convert.
        fallback: Default integer returned when conversion fails.

    Returns:
        Parsed integer or `fallback`.
    """
    if isinstance(val, bool):
        return fallback
    try:
        return int(val)
    except (TypeError, ValueError):
        return fallback


def _safe_float(val: Any, fallback: float) -> float:
    """Safely convert a value to a finite float, ignoring booleans and invalid strings.

    Args:
        val: Candidate numeric or string value.
        fallback: Default float returned when conversion fails.

    Returns:
        Parsed float or `fallback`.
    """
    if isinstance(val, bool):
        return fallback
    try:
        parsed = float(val)
        if parsed != parsed or parsed in (float("inf"), float("-inf")):
            return fallback
        return parsed
    except (TypeError, ValueError):
        return fallback


def parse_scale_expression(expr: Any, fallback: float = 1.0) -> float:
    """Parse a numeric scale multiplier or division shorthand (`0.01`, `'/100'`, `'1/100'`).

    Args:
        expr: Numeric value or string expression (`'/100'`, `'1/100'`, `'0.01'`, etc.).
        fallback: Default scale returned when `expr` is invalid or divides by zero.

    Returns:
        Finite floating-point multiplier.
    """
    if isinstance(expr, bool) or expr is None:
        return fallback
    if isinstance(expr, (int, float)):
        return _safe_float(expr, fallback)
    if not isinstance(expr, str):
        return fallback
    cleaned = expr.strip()
    if not cleaned:
        return fallback
    if "/" in cleaned:
        parts = cleaned.split("/", 1)
        numStr = parts[0].strip()
        denStr = parts[1].strip()
        numVal = 1.0 if not numStr else _safe_float(numStr, float("nan"))
        denVal = _safe_float(denStr, float("nan"))
        if numVal != numVal or denVal != denVal or abs(denVal) < 1e-12:
            return fallback
        return _safe_float(numVal / denVal, fallback)
    return _safe_float(cleaned, fallback)


def apply_dataref_transform(rawVal: Any, scale: float = 1.0, offset: float = 0.0) -> Any:
    """Apply `rawVal * scale + offset` to a numeric telemetry value, preserving `None`."""
    if rawVal is None:
        return None
    if scale == 1.0 and offset == 0.0:
        return rawVal
    try:
        return float(rawVal) * float(scale) + float(offset)
    except (TypeError, ValueError):
        return rawVal


def _safe_str(val: Any, fallback: str = "") -> str:
    """Return a stripped string when `val` is a string or scalar, else `fallback`.

    Prevents structured JSON values (dicts, lists, booleans, None) from turning
    into literal strings like `"None"` or `"[1, 2]"`.

    Args:
        val: Candidate JSON field value.
        fallback: Default string used when `val` is None or non-scalar.

    Returns:
        Sanitized string value.
    """
    if val is None or isinstance(val, (dict, list, bool)):
        return fallback
    return str(val)


def _safe_bool(val: Any, fallback: bool) -> bool:
    """Coerce a JSON value to a boolean safely.

    Args:
        val: Candidate boolean, integer, or string (`"true"`, `"false"`, etc.).
        fallback: Default boolean when `val` cannot be interpreted.

    Returns:
        Coerced boolean value.
    """
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        lowered = val.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return fallback


def validate_port(val: Any, fallback: int) -> int:
    """Validate and coerce a TCP/UDP port number into the legal range 1..65535.

    Args:
        val: Candidate port value from JSON or user input.
        fallback: Port number returned when `val` is invalid or out of range.

    Returns:
        Valid port integer between 1 and 65535.
    """
    port = _safe_int(val, fallback)
    if 1 <= port <= 65535:
        return port
    return fallback


# --- Color & Path Utilities ---
def clamp_rgb(color: Any, default: Tuple[int, int, int] = (40, 40, 40)) -> List[int]:
    """Normalize an RGB sequence or hex string into a clamped `[R, G, B]` list.

    Args:
        color: A 3-element sequence of numbers, a `#RRGGBB` / `#RGB` string, or invalid input.
        default: Fallback RGB tuple used when `color` cannot be parsed.

    Returns:
        A 3-element list of integers clamped to `[0, 255]`.
    """
    if isinstance(color, str):
        return list(hex_to_rgb(color, default))
    if isinstance(color, (list, tuple)) and len(color) >= 3:
        try:
            if any(isinstance(color[i], bool) for i in range(3)):
                return list(default)
            return [max(0, min(255, int(color[i]))) for i in range(3)]
        except (TypeError, ValueError):
            pass
    return list(default)


def rgb_to_hex(color: Any, default: Tuple[int, int, int] = (40, 40, 40)) -> str:
    """Convert an RGB sequence or hex string into a lowercase `#rrggbb` color string.

    Args:
        color: Color value accepted by `clamp_rgb`.
        default: Fallback RGB tuple if `color` is invalid.

    Returns:
        Hex color string such as `"#282828"`.
    """
    red, green, blue = clamp_rgb(color, default)
    return f"#{red:02x}{green:02x}{blue:02x}"


def hex_to_rgb(hexStr: str, default: Tuple[int, int, int] = (40, 40, 40)) -> Tuple[int, int, int]:
    """Parse a `#RGB` or `#RRGGBB` hex color string into an `(R, G, B)` tuple.

    Args:
        hexStr: Hex string with or without a leading `#`.
        default: Fallback RGB tuple returned when parsing fails.

    Returns:
        3-tuple of integer RGB channel values in `0..255`.
    """
    if not isinstance(hexStr, str):
        return default
    cleaned = hexStr.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        return default
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return default


def resolve_project_path(pathStr: Optional[str], baseDir: Optional[Path] = None) -> Optional[Path]:
    """Resolve a stored relative or absolute path against `baseDir` (defaults to `PROJECT_ROOT`).

    Args:
        pathStr: Relative or absolute filesystem path string.
        baseDir: Base directory for relative paths; defaults to `PROJECT_ROOT`.

    Returns:
        Resolved `Path`, or `None` when `pathStr` is empty or not a string.
    """
    if not pathStr or not isinstance(pathStr, str):
        return None
    candidate = Path(pathStr).expanduser()
    if candidate.is_absolute():
        return candidate
    return (baseDir or PROJECT_ROOT) / candidate


def to_portable_path(path: Path | str, baseDir: Optional[Path] = None) -> str:
    """Convert a path inside `baseDir` to a forward-slash relative path for JSON portability.

    Args:
        path: Source filesystem path.
        baseDir: Root directory to relativize against; defaults to `PROJECT_ROOT`.

    Returns:
        POSIX relative path if `path` is inside `baseDir`, otherwise the resolved path string.
    """
    base = (baseDir or PROJECT_ROOT).resolve()
    resolved = Path(path).expanduser().resolve()
    try:
        return resolved.relative_to(base).as_posix()
    except ValueError:
        return str(resolved)


def sanitize_filename(name: str, fallback: str = "item") -> str:
    """Convert an arbitrary label into a safe filesystem stem without spaces or special characters.

    Args:
        name: Raw name string.
        fallback: Replacement stem if `name` contains no valid filename characters.

    Returns:
        Filesystem-safe stem string.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", _safe_str(name).strip()).strip("._-")
    return cleaned or fallback


# --- Button / Profile Normalization ---
def default_led_config(enabled: bool = False) -> Dict[str, Any]:
    """Build a default LED indicator bar configuration dictionary.

    Args:
        enabled: Whether the LED bar should be enabled by default.

    Returns:
        Normalized LED settings dictionary with optional `state_colors` map.
    """
    return {
        "enabled": bool(enabled),
        "position": "bottom",
        "height": 8,
        "width": 60,
        "offset": 4,
        "on_value": "1.0",
        "color_on": [46, 204, 113],
        "color_off": [60, 60, 68],
        "state_colors": {},
    }


def default_button(mode: str = "write_only", label: str = "") -> Dict[str, Any]:
    """Create a complete v2 button configuration dictionary with sensible defaults.

    Args:
        mode: Button operating mode (one of `BUTTON_MODES`).
        label: Initial key label text.

    Returns:
        Normalized button configuration dictionary.
    """
    safeMode = mode if mode in BUTTON_MODES else "write_only"
    actionType = "nav" if safeMode == "nav" else ("none" if safeMode == "read_only" else "vjoy")
    return {
        "mode": safeMode,
        "label": _safe_str(label),
        "label_format": "{val:.2f}",
        "bg": [42, 46, 56],
        "fg": [240, 244, 250],
        "font_size": 10,
        "font_bold": True,
        "font_italic": False,
        "font_underline": False,
        "image": None,
        "animation_fps": 10,
        "dataref": "",
        "dataref_scale": 1.0,
        "dataref_offset": 0.0,
        "vjoy": "",
        "target": "",
        "action": {
            "type": actionType,
            "vjoy": "",
            "hotkey": "",
            "command": "",
            "target": "",
            "xp_command": "",
            "xp_dataref": "",
            "dref_mode": "set",
            "dref_value": 1.0,
            "dref_off_value": 0.0,
            "repeat": False,
            "repeat_delay_ms": 300,
            "repeat_interval_ms": 100,
        },
        "led": default_led_config(enabled=(safeMode == "toggle_led")),
        "states": {},
        "notes": "",
    }


def normalize_state_entry(
    entry: Any,
    fallbackBg: Optional[List[int]] = None,
    fallbackLabel: str = "",
) -> Dict[str, Any]:
    """Normalize a single feedback state entry from legacy string or v2 dictionary format.

    Args:
        entry: State definition (image path string, partial dict, or malformed value).
        fallbackBg: Default background RGB color when omitted from `entry`.
        fallbackLabel: Default label text when omitted from `entry`.

    Returns:
        Complete state entry dict with `label`, `image`, `bg`, `fg`, and `animation_fps`.
    """
    defaultBg = clamp_rgb(fallbackBg, (42, 46, 56)) if fallbackBg is not None else [42, 46, 56]
    if isinstance(entry, str):
        imgPath = entry.strip() or None
        return {
            "label": fallbackLabel,
            "image": imgPath,
            "bg": list(defaultBg),
            "fg": [240, 244, 250],
            "animation_fps": 10,
        }
    if not isinstance(entry, dict):
        return {
            "label": fallbackLabel,
            "image": None,
            "bg": list(defaultBg),
            "fg": [240, 244, 250],
            "animation_fps": 10,
        }
    rawImg = entry.get("image")
    imgPath = rawImg.strip() if isinstance(rawImg, str) and rawImg.strip() else None
    fps = max(1, min(60, _safe_int(entry.get("animation_fps", 10), 10)))
    rawLabel = entry.get("label")
    labelVal = _safe_str(rawLabel, fallbackLabel) if rawLabel is not None else fallbackLabel
    return {
        "label": labelVal,
        "image": imgPath,
        "bg": clamp_rgb(entry.get("bg", defaultBg), tuple(defaultBg)),
        "fg": clamp_rgb(entry.get("fg", [240, 244, 250]), (240, 244, 250)),
        "animation_fps": fps,
    }


def normalize_button(raw: Any) -> Dict[str, Any]:
    """Normalize any legacy v1 or v2 button definition into a consistent v2 structure.

    Handles corrupted or partially missing fields gracefully by falling back to
    safe defaults while preserving unrecognized extra keys for forward compatibility.

    Args:
        raw: Raw button dictionary loaded from JSON (or invalid value).

    Returns:
        Normalized v2 button configuration dictionary.
    """
    if not isinstance(raw, dict):
        return default_button()

    btn = copy.deepcopy(raw)
    legacyType = _safe_str(btn.get("type")).strip().lower()
    mode = _safe_str(btn.get("mode")).strip().lower()

    # Determine mode from either v2 "mode" or legacy "type"
    if not mode:
        if legacyType == "nav":
            mode = "nav"
        elif legacyType == "toggle":
            mode = "stateful"
        elif legacyType == "read_only":
            mode = "read_only"
        elif legacyType == "momentary":
            mode = "write_only"
        elif isinstance(btn.get("states"), dict) and btn["states"]:
            mode = "stateful"
        elif isinstance(btn.get("image"), dict) and btn["image"]:
            mode = "stateful"
        else:
            mode = "write_only"
    elif mode == "write_only" and legacyType == "nav":
        mode = "nav"

    if mode not in BUTTON_MODES:
        mode = "write_only"

    baseBg = clamp_rgb(btn.get("bg", [42, 46, 56]))
    baseFg = clamp_rgb(btn.get("fg", [240, 244, 250]), (240, 244, 250))
    baseLabel = _safe_str(btn.get("label"))

    # Normalize states from explicit "states" or legacy image dict
    states: Dict[str, Dict[str, Any]] = {}
    if isinstance(btn.get("states"), dict):
        for stateKey, stateVal in btn["states"].items():
            keyStr = _safe_str(stateKey).strip()
            if keyStr:
                states[keyStr] = normalize_state_entry(stateVal, fallbackBg=baseBg, fallbackLabel=baseLabel)

    # Extract static/default image path; convert legacy image dict -> states
    rawImage = btn.get("image")
    imagePath: Optional[str] = None
    if isinstance(rawImage, str) and rawImage.strip():
        imagePath = rawImage.strip()
    elif isinstance(rawImage, dict):
        for stateKey, statePath in rawImage.items():
            stateKeyStr = _safe_str(stateKey).strip()
            if not stateKeyStr:
                continue
            if stateKeyStr not in states:
                stateLabel = f"{baseLabel}\n{stateKeyStr.upper()}" if baseLabel else ""
                states[stateKeyStr] = normalize_state_entry(
                    statePath, fallbackBg=baseBg, fallbackLabel=stateLabel
                )
        if "fallback" not in states:
            states["fallback"] = normalize_state_entry(
                {"label": baseLabel, "image": None, "bg": baseBg, "fg": baseFg}
            )
        if mode == "write_only":
            mode = "stateful"

    # If states has a fallback and button has no top-level label/bg, mirror nicely
    if not baseLabel and "fallback" in states:
        baseLabel = states["fallback"].get("label", "")
    if "bg" not in raw and "fallback" in states:
        baseBg = clamp_rgb(states["fallback"].get("bg", baseBg))

    # Normalize action fields safely
    rawAction = btn.get("action") if isinstance(btn.get("action"), dict) else {}
    vjoyName = _safe_str(rawAction.get("vjoy") or btn.get("vjoy")).strip()
    hotkeyStr = _safe_str(rawAction.get("hotkey") or btn.get("hotkey")).strip()
    commandStr = _safe_str(rawAction.get("command") or btn.get("command")).strip()
    targetPage = _safe_str(rawAction.get("target") or btn.get("target")).strip()
    xpCommandStr = _safe_str(rawAction.get("xp_command") or btn.get("xp_command")).strip()
    xpDatarefStr = _safe_str(rawAction.get("xp_dataref") or btn.get("xp_dataref")).strip()
    drefMode = _safe_str(rawAction.get("dref_mode"), "set").strip().lower()
    if drefMode not in DREF_WRITE_MODES:
        drefMode = "set"
    drefValue = _safe_float(rawAction.get("dref_value", 1.0), 1.0)
    drefOffValue = _safe_float(rawAction.get("dref_off_value", 0.0), 0.0)
    repeatEnabled = _safe_bool(rawAction.get("repeat"), False)
    repeatDelayMs = max(0, min(5000, _safe_int(rawAction.get("repeat_delay_ms", 300), 300)))
    repeatIntervalMs = max(20, min(5000, _safe_int(rawAction.get("repeat_interval_ms", 100), 100)))

    actionType = _safe_str(rawAction.get("type")).strip().lower()
    if actionType not in ACTION_TYPES:
        if mode == "nav" or targetPage:
            actionType = "nav"
        elif mode == "read_only":
            actionType = "none"
        elif xpCommandStr:
            actionType = "xp_command"
        elif xpDatarefStr:
            actionType = "xp_dataref"
        elif commandStr:
            actionType = "command"
        elif hotkeyStr:
            actionType = "hotkey"
        elif vjoyName:
            actionType = "vjoy"
        else:
            actionType = "none"

    # Keep nav mode and nav action aligned
    if mode == "nav":
        actionType = "nav"

    # Normalize LED config
    rawLed = btn.get("led") if isinstance(btn.get("led"), dict) else {}
    ledHeight = max(2, min(24, _safe_int(rawLed.get("height", 8), 8)))
    ledWidth = max(4, min(144, _safe_int(rawLed.get("width", 60), 60)))
    ledOffset = max(0, min(64, _safe_int(rawLed.get("offset", 4), 4)))
    ledPos = _safe_str(rawLed.get("position"), "bottom").strip().lower()
    if ledPos not in ("top", "bottom"):
        ledPos = "bottom"
    rawLedEnabled = rawLed.get("enabled")
    ledEnabled = (mode == "toggle_led") if rawLedEnabled is None else _safe_bool(rawLedEnabled, mode == "toggle_led")
    onValueStr = _safe_str(rawLed.get("on_value"), "1.0").strip() or "1.0"
    ledColorOn = clamp_rgb(rawLed.get("color_on", [46, 204, 113]), (46, 204, 113))
    ledColorOff = clamp_rgb(rawLed.get("color_off", [60, 60, 68]), (60, 60, 68))

    ledStateColors: Dict[str, List[int]] = {}
    rawStateColors = rawLed.get("state_colors")
    if isinstance(rawStateColors, dict):
        for sKey, sCol in rawStateColors.items():
            cleanKey = _safe_str(sKey).strip()
            if cleanKey:
                ledStateColors[cleanKey] = clamp_rgb(sCol, tuple(ledColorOn))

    fps = max(1, min(60, _safe_int(btn.get("animation_fps", 10), 10)))
    fontSize = max(6, min(48, _safe_int(btn.get("font_size", 10), 10)))
    fontBold = _safe_bool(btn.get("font_bold"), True)
    fontItalic = _safe_bool(btn.get("font_italic"), False)
    fontUnderline = _safe_bool(btn.get("font_underline"), False)
    rawLabelFmt = btn.get("label_format")
    labelFormat = _safe_str(rawLabelFmt, "{val:.2f}") if isinstance(rawLabelFmt, str) and rawLabelFmt else "{val:.2f}"

    normalized: Dict[str, Any] = {
        "mode": mode,
        "label": baseLabel,
        "label_format": labelFormat,
        "bg": baseBg,
        "fg": baseFg,
        "font_size": fontSize,
        "font_bold": fontBold,
        "font_italic": fontItalic,
        "font_underline": fontUnderline,
        "image": imagePath,
        "animation_fps": fps,
        "dataref": _safe_str(btn.get("dataref")).strip(),
        "dataref_scale": parse_scale_expression(btn.get("dataref_scale", 1.0), 1.0),
        "dataref_offset": _safe_float(btn.get("dataref_offset", 0.0), 0.0),
        "vjoy": vjoyName if actionType == "vjoy" else "",
        "target": targetPage if actionType == "nav" else "",
        "action": {
            "type": actionType,
            "vjoy": vjoyName,
            "hotkey": hotkeyStr,
            "command": commandStr,
            "target": targetPage,
            "xp_command": xpCommandStr,
            "xp_dataref": xpDatarefStr,
            "dref_mode": drefMode,
            "dref_value": drefValue,
            "dref_off_value": drefOffValue,
            "repeat": repeatEnabled,
            "repeat_delay_ms": repeatDelayMs,
            "repeat_interval_ms": repeatIntervalMs,
        },
        "led": {
            "enabled": ledEnabled,
            "position": ledPos,
            "height": ledHeight,
            "width": ledWidth,
            "offset": ledOffset,
            "on_value": onValueStr,
            "color_on": ledColorOn,
            "color_off": ledColorOff,
            "state_colors": ledStateColors,
        },
        "states": states,
        "notes": _safe_str(btn.get("notes")),
    }

    # Preserve unrecognized top-level metadata keys for forward compatibility
    knownKeys = {
        "mode", "type", "label", "label_format", "bg", "fg",
        "font_size", "font_bold", "font_italic", "font_underline",
        "image", "animation_fps", "dataref", "dataref_scale", "dataref_offset",
        "vjoy", "hotkey", "command", "target",
        "xp_command", "xp_dataref", "action", "led", "states", "notes",
    }
    for key, val in btn.items():
        if key not in knownKeys:
            normalized[key] = val

    return normalized


def _profile_uses_datarefs(data: Dict[str, Any]) -> bool:
    """Return True if any button in `data` references an X-Plane dataref or UDP command action."""
    pages = data.get("pages", {})
    if not isinstance(pages, dict):
        return False
    for layout in pages.values():
        if not isinstance(layout, dict):
            continue
        for btn in layout.values():
            if not isinstance(btn, dict):
                continue
            if isinstance(btn.get("dataref"), str) and btn["dataref"].strip():
                return True
            action = btn.get("action")
            if isinstance(action, dict) and action.get("type") in ("xp_command", "xp_dataref"):
                return True
    return False


def normalize_profile(raw: Dict[str, Any], defaultName: str = "Untitled Profile") -> Dict[str, Any]:
    """Normalize any legacy v1 or v2 profile JSON object into the canonical v2 schema.

    Validates ports, telemetry settings, page dictionaries, and key indices `0..14`.

    Args:
        raw: Parsed JSON dictionary representing a profile.
        defaultName: Fallback display name if the profile omits `name` and `aircraft`.

    Returns:
        Normalized v2 profile dictionary.

    Raises:
        ValueError: If `raw` is not a dictionary.
    """
    if not isinstance(raw, dict):
        raise ValueError("Profile JSON root must be a JSON object.")

    data = copy.deepcopy(raw)
    name = (_safe_str(data.get("name")) or _safe_str(data.get("aircraft")) or defaultName).strip() or defaultName
    category = _safe_str(data.get("category")).strip()
    if not category:
        category = "X-Plane" if ("aircraft" in data or _profile_uses_datarefs(data)) else "Game"

    rawTel = data.get("telemetry") if isinstance(data.get("telemetry"), dict) else {}
    rawTelEnabled = rawTel.get("enabled")
    defaultTelEnabled = category == "X-Plane" or _profile_uses_datarefs(data)
    telEnabled = defaultTelEnabled if rawTelEnabled is None else _safe_bool(rawTelEnabled, defaultTelEnabled)

    xpIp = _safe_str(rawTel.get("xp_ip"), "127.0.0.1").strip() or "127.0.0.1"
    telemetry = {
        "enabled": telEnabled,
        "type": _safe_str(rawTel.get("type"), "xplane_udp").strip() or "xplane_udp",
        "xp_ip": xpIp,
        "xp_port": validate_port(rawTel.get("xp_port", 49000), 49000),
        "listen_port": validate_port(rawTel.get("listen_port", 49005), 49005),
        "xp_api_port": validate_port(rawTel.get("xp_api_port", 8086), 8086),
        "freq": max(1, min(60, _safe_int(rawTel.get("freq", 10), 10))),
    }

    rawPages = data.get("pages")
    if not isinstance(rawPages, dict) or not rawPages:
        rawPages = {"MAIN": {}}

    pages: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for pageName, layout in rawPages.items():
        cleanPageName = _safe_str(pageName).strip() or "MAIN"
        cleanLayout: Dict[str, Dict[str, Any]] = {}
        if isinstance(layout, dict):
            for keyIdx, btn in layout.items():
                idx = _safe_int(keyIdx, -1)
                if 0 <= idx < KEY_COUNT:
                    cleanLayout[str(idx)] = normalize_button(btn)
        pages[cleanPageName] = cleanLayout

    if not pages:
        pages["MAIN"] = {}

    currentPage = _safe_str(data.get("current_page")).strip()
    if currentPage not in pages:
        currentPage = next(iter(pages.keys()))

    profile: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "aircraft": name,  # Kept in sync for legacy tools/scripts
        "category": category,
        "description": _safe_str(data.get("description")),
        "telemetry": telemetry,
        "current_page": currentPage,
        "pages": pages,
    }
    return profile


def normalize_settings(raw: Any) -> Dict[str, Any]:
    """Validate and coerce studio/network settings from `settings.json` into safe types.

    Args:
        raw: Parsed JSON dictionary (or malformed value).

    Returns:
        Complete settings dictionary with validated ports, bounds, and booleans.
    """
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return merged

    xpIp = _safe_str(raw.get("xp_ip"), merged["xp_ip"]).strip()
    merged["xp_ip"] = xpIp or DEFAULT_SETTINGS["xp_ip"]
    merged["xp_port"] = validate_port(raw.get("xp_port", merged["xp_port"]), DEFAULT_SETTINGS["xp_port"])
    merged["listen_port"] = validate_port(raw.get("listen_port", merged["listen_port"]), DEFAULT_SETTINGS["listen_port"])
    merged["xp_api_port"] = validate_port(raw.get("xp_api_port", merged["xp_api_port"]), DEFAULT_SETTINGS["xp_api_port"])
    merged["telemetry_freq"] = max(1, min(60, _safe_int(raw.get("telemetry_freq", merged["telemetry_freq"]), DEFAULT_SETTINGS["telemetry_freq"])))
    merged["max_backups"] = max(1, min(500, _safe_int(raw.get("max_backups", merged["max_backups"]), DEFAULT_SETTINGS["max_backups"])))

    backupsDirStr = _safe_str(raw.get("backups_dir"), merged["backups_dir"]).strip()
    merged["backups_dir"] = backupsDirStr or DEFAULT_SETTINGS["backups_dir"]
    merged["last_profile"] = _safe_str(raw.get("last_profile"), "").strip()
    merged["show_bindings_overlay"] = _safe_bool(raw.get("show_bindings_overlay"), DEFAULT_SETTINGS["show_bindings_overlay"])
    merged["play_animations"] = _safe_bool(raw.get("play_animations"), DEFAULT_SETTINGS["play_animations"])
    return merged


# --- State Evaluation & Visual Resolution ---
def _values_match(stateKey: str, rawVal: Any) -> bool:
    """Compare a configured state key against a telemetry value.

    Supports exact string equality, floating-point epsilon equality (`"2" == 2.0`),
    and boolean/on-off aliases (`"on"` matches `> 0.0`, `"off"` matches `0.0`).

    Args:
        stateKey: Key configured in a button's `states` map or `led.on_value`.
        rawVal: Live or simulated telemetry value.

    Returns:
        True when `rawVal` matches `stateKey`.
    """
    if rawVal is None:
        return False
    stateStr = str(stateKey).strip()
    valStr = str(rawVal).strip()
    if stateStr == valStr:
        return True

    # Numeric equality ("2" == "2.0", "0" == 0.0)
    try:
        if abs(float(stateStr) - float(valStr)) < 1e-4:
            return True
    except ValueError:
        pass

    # Boolean / on-off aliases
    stateLower = stateStr.lower()
    valLower = valStr.lower()
    if stateLower == valLower:
        return True
    try:
        numVal = float(valStr)
        if stateLower in ("on", "true", "active", "enabled") and numVal > 0.0:
            return True
        if stateLower in ("off", "false", "inactive", "disabled") and abs(numVal) < 1e-4:
            return True
    except ValueError:
        pass
    return False


def match_state_key(button: Dict[str, Any], rawVal: Any) -> Optional[str]:
    """Find the first matching key in `button['states']` for a given telemetry value.

    Falls back to `"fallback"` when present and no specific state matches.

    Args:
        button: Normalized (or raw) button dictionary.
        rawVal: Current telemetry value (or `None` if unavailable).

    Returns:
        Matched state key string, `"fallback"`, or `None` if no states are defined.
    """
    states = button.get("states") or {}
    if not isinstance(states, dict) or not states:
        return None
    for stateKey in states:
        if stateKey == "fallback":
            continue
        if _values_match(stateKey, rawVal):
            return stateKey
    if "fallback" in states:
        return "fallback"
    return None


def parse_led_match_values(onValueStr: str) -> List[str]:
    """Split a comma-separated LED `on_value` string (e.g. `'1.0, 2.0'`) into non-empty tokens."""
    if not isinstance(onValueStr, str):
        return ["1.0"]
    tokens = [tok.strip() for tok in onValueStr.split(",") if tok.strip()]
    return tokens or ["1.0"]


def resolve_led_state(ledCfg: Dict[str, Any], rawVal: Any) -> Tuple[bool, Tuple[int, int, int]]:
    """Resolve the active flag and RGB color for an LED indicator bar given a telemetry value.

    Evaluation order:
    1. Exact/numeric/alias match in `ledCfg['state_colors']` (ignoring `'fallback'`).
       Each state key may also contain comma-separated values (e.g. `'1.0, 2.0'`).
    2. Any comma-separated match in `ledCfg['on_value']` -> `(True, color_on)`.
    3. `'fallback'` entry in `ledCfg['state_colors']` if present.
    4. Default `ledCfg['color_off']`.

    Args:
        ledCfg: Normalized LED configuration dictionary.
        rawVal: Live or simulated telemetry value (or `None`).

    Returns:
        Tuple `(ledActive, rgbColor)`.
    """
    colorOn = tuple(clamp_rgb(ledCfg.get("color_on", [46, 204, 113]), (46, 204, 113)))
    colorOff = tuple(clamp_rgb(ledCfg.get("color_off", [60, 60, 68]), (60, 60, 68)))
    stateColors = ledCfg.get("state_colors") if isinstance(ledCfg.get("state_colors"), dict) else {}

    if rawVal is not None:
        for stateKey, stateRgb in stateColors.items():
            if stateKey == "fallback":
                continue
            for token in parse_led_match_values(stateKey):
                if _values_match(token, rawVal):
                    matchedRgb = tuple(clamp_rgb(stateRgb, colorOn))
                    return (matchedRgb != colorOff), matchedRgb

        for token in parse_led_match_values(_safe_str(ledCfg.get("on_value"), "1.0")):
            if _values_match(token, rawVal):
                return True, colorOn

    if "fallback" in stateColors:
        fallbackRgb = tuple(clamp_rgb(stateColors["fallback"], colorOff))
        return False, fallbackRgb
    return False, colorOff


def resolve_button_visual(button: Dict[str, Any], rawVal: Any = None) -> Dict[str, Any]:
    """Compute the final rendered visual properties for a button given its telemetry value.

    Args:
        button: Raw or normalized button configuration dictionary.
        rawVal: Optional live or simulated telemetry value.

    Returns:
        Dictionary containing:
        - `label` (`str`): Resolved label text.
        - `bg` (`tuple[int, int, int]`): Background RGB color.
        - `fg` (`tuple[int, int, int]`): Foreground text RGB color.
        - `image` (`str | None`): Relative or absolute image path.
        - `animation_fps` (`int`): Fallback animation FPS.
        - `led_enabled` (`bool`): Whether an LED bar should be rendered.
        - `led_active` (`bool`): Whether the LED bar is currently lit.
        - `led_color` (`tuple[int, int, int]`): Resolved LED bar RGB color.
        - `led_config` (`dict`): LED geometry and color configuration.
        - `matched_state` (`str | None`): State key matched, if any.
    """
    btn = normalize_button(button)
    mode = btn["mode"]
    label = btn["label"]
    bg = tuple(btn["bg"])
    fg = tuple(btn["fg"])
    image = btn["image"]
    animFps = btn["animation_fps"]
    led = btn["led"]
    scale = btn.get("dataref_scale", 1.0)
    offset = btn.get("dataref_offset", 0.0)
    scaledVal = apply_dataref_transform(rawVal, scale=scale, offset=offset)
    ledEnabled = bool(led.get("enabled", False)) or mode == "toggle_led"
    ledActive, ledColor = resolve_led_state(led, scaledVal) if ledEnabled else (False, tuple(led["color_off"]))
    matchedState: Optional[str] = None

    states = btn.get("states") or {}

    if mode == "read_only":
        rawNum = 0.0 if rawVal is None else rawVal
        val = apply_dataref_transform(rawNum, scale=scale, offset=offset)
        fmt = btn.get("label_format") or "{val:.2f}"
        try:
            label = fmt.format(val=val, raw=rawNum)
        except Exception:
            try:
                label = fmt.format(val=float(val), raw=rawNum)
            except Exception:
                label = f"{val}"
        # Allow optional state-driven color/image override on read-only buttons
        if states:
            matchedState = match_state_key(btn, scaledVal)
            if matchedState and matchedState != "fallback":
                st = states[matchedState]
                bg = tuple(st["bg"])
                fg = tuple(st["fg"])
                if st.get("image"):
                    image = st["image"]
                    animFps = st.get("animation_fps", animFps)

    elif mode == "toggle_led":
        if states:
            matchedState = match_state_key(btn, scaledVal)
            if matchedState:
                st = states[matchedState]
                if st.get("label"):
                    label = st["label"]
                bg = tuple(st["bg"])
                fg = tuple(st["fg"])
                if st.get("image"):
                    image = st["image"]
                    animFps = st.get("animation_fps", animFps)

    elif mode == "stateful" or states:
        matchedState = match_state_key(btn, scaledVal)
        if matchedState:
            st = states[matchedState]
            label = st.get("label", label)
            bg = tuple(st.get("bg", bg))
            fg = tuple(st.get("fg", fg))
            if st.get("image") is not None:
                image = st.get("image")
            animFps = st.get("animation_fps", animFps)

    return {
        "label": label,
        "bg": bg,
        "fg": fg,
        "font_size": btn["font_size"],
        "font_bold": btn["font_bold"],
        "font_italic": btn["font_italic"],
        "font_underline": btn["font_underline"],
        "image": image,
        "animation_fps": animFps,
        "led_enabled": ledEnabled,
        "led_active": ledActive,
        "led_color": ledColor,
        "led_config": led,
        "matched_state": matchedState,
    }


def format_binding_badge(button: Dict[str, Any]) -> str:
    """Format a compact binding badge string for display on the 5x3 emulator.

    Args:
        button: Raw or normalized button dictionary.

    Returns:
        Short badge string (e.g., `"BTN_0"`, `"Ctrl+M"`, `"CMD"`, `"-> COMMS"`, `"READ"`).
    """
    btn = normalize_button(button)
    action = btn["action"]
    actionType = action["type"]
    repeatSuffix = " ↻" if action.get("repeat") and actionType not in ("nav", "none") else ""
    if actionType == "nav":
        target = action.get("target") or "?"
        return f"-> {target}"
    if actionType == "vjoy":
        base = action.get("vjoy") or ""
        return f"{base}{repeatSuffix}" if base else ""
    if actionType == "hotkey":
        hotkeyStr = action.get("hotkey") or ""
        base = (
            hotkeyStr.replace("KEY_LEFTCTRL", "Ctrl")
            .replace("KEY_RIGHTCTRL", "RCtrl")
            .replace("KEY_LEFTSHIFT", "Shift")
            .replace("KEY_RIGHTSHIFT", "RShift")
            .replace("KEY_LEFTALT", "Alt")
            .replace("KEY_RIGHTALT", "RAlt")
            .replace("KEY_LEFTMETA", "Meta")
            .replace("KEY_", "")
        )
        return f"{base}{repeatSuffix}" if base else ""
    if actionType == "xp_command":
        return f"XP CMD{repeatSuffix}"
    if actionType == "xp_dataref":
        drefMode = action.get("dref_mode", "set")
        if drefMode == "toggle":
            return f"DREF TGL{repeatSuffix}"
        if drefMode == "momentary":
            return "DREF HLD"
        val = action.get("dref_value", 1.0)
        return f"DREF={val:g}{repeatSuffix}"
    if actionType == "command":
        return f"CMD{repeatSuffix}"
    if btn["mode"] == "read_only":
        return "READ"
    return ""


def parse_hotkey(hotkeyStr: str) -> List[str]:
    """Split a hotkey string such as `'ctrl+shift+m'` into normalized `KEY_*` uinput names.

    Args:
        hotkeyStr: Plus-separated key specification string.

    Returns:
        List of uppercase Linux `uinput` key names (e.g. `['KEY_LEFTCTRL', 'KEY_M']`).
    """
    if not hotkeyStr or not isinstance(hotkeyStr, str):
        return []
    tokens = [tok.strip().upper() for tok in hotkeyStr.split("+") if tok.strip()]
    normalized: List[str] = []
    aliases = {
        "CTRL": "KEY_LEFTCTRL",
        "CONTROL": "KEY_LEFTCTRL",
        "SHIFT": "KEY_LEFTSHIFT",
        "ALT": "KEY_LEFTALT",
        "META": "KEY_LEFTMETA",
        "SUPER": "KEY_LEFTMETA",
        "WIN": "KEY_LEFTMETA",
    }
    for tok in tokens:
        if tok in aliases:
            normalized.append(aliases[tok])
        elif tok.startswith("KEY_"):
            normalized.append(tok)
        else:
            normalized.append(f"KEY_{tok}")
    return normalized


def find_binding_conflicts(profile: Dict[str, Any]) -> Dict[str, List[str]]:
    """Detect duplicate `vjoy` or `hotkey` bindings assigned to multiple keys on the same page.

    Args:
        profile: Profile dictionary.

    Returns:
        Mapping from `"<PAGE> · <BINDING>"` signature to list of conflicting `"Key N"` strings.
    """
    conflicts: Dict[str, List[str]] = {}
    pages = profile.get("pages", {})
    if not isinstance(pages, dict):
        return conflicts
    for pageName, layout in pages.items():
        if not isinstance(layout, dict):
            continue
        seen: Dict[str, List[str]] = {}
        for keyIdx, rawBtn in layout.items():
            btn = normalize_button(rawBtn)
            action = btn["action"]
            actionType = action["type"]
            sig: Optional[str] = None
            if actionType == "vjoy" and action.get("vjoy"):
                sig = f"{pageName} · {action['vjoy']}"
            elif actionType == "hotkey" and action.get("hotkey"):
                sig = f"{pageName} · {action['hotkey']}"
            if sig:
                seen.setdefault(sig, []).append(f"Key {keyIdx}")
        for sig, keys in seen.items():
            if len(keys) > 1:
                conflicts[sig] = keys
    return conflicts


def find_next_unused_vjoy(profile: Dict[str, Any]) -> str:
    """Return the lowest `BTN_N` (`0..255`) not currently assigned anywhere in the profile.

    Args:
        profile: Profile dictionary.

    Returns:
        First unused `BTN_*` identifier, or `"BTN_0"` if all 256 are already used.
    """
    used = set()
    pages = profile.get("pages", {})
    if isinstance(pages, dict):
        for layout in pages.values():
            if not isinstance(layout, dict):
                continue
            for rawBtn in layout.values():
                btn = normalize_button(rawBtn)
                if btn["action"]["type"] == "vjoy" and btn["action"].get("vjoy"):
                    used.add(btn["action"]["vjoy"])
    for name in VJOY_NAMES:
        if name not in used:
            return name
    return "BTN_0"


# --- Atomic Flat-File Persistence & Backup Manager ---
def atomic_write_json(path: Path | str, data: Any) -> Path:
    """Write JSON atomically via a temporary file, `fsync`, and `os.replace`.

    Prevents truncated or half-written configuration files on power loss or crash.

    Args:
        path: Destination file path.
        data: JSON-serializable Python object.

    Returns:
        Destination `Path` written.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"
    fd, tmpName = tempfile.mkstemp(prefix=f".{target.stem}_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmpName, target)
    except Exception:
        try:
            os.unlink(tmpName)
        except OSError:
            pass
        raise
    return target


def create_backup(
    path: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
    reason: str = "save",
) -> Optional[Path]:
    """Create a timestamped backup copy of an existing flat file and prune older copies.

    Args:
        path: Existing file to back up.
        backupsDir: Directory where backup snapshots are stored.
        maxBackups: Maximum number of backups to retain for `path.stem`.
        reason: Short label appended to the backup filename (e.g., `"save"`, `"manual"`, `"corrupted"`).

    Returns:
        Path to the newly created backup file, or `None` if `path` does not exist.
    """
    src = Path(path)
    if not src.exists() or not src.is_file():
        return None
    bdir = Path(backupsDir)
    bdir.mkdir(parents=True, exist_ok=True)

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    safeReason = sanitize_filename(reason, "save")
    backupName = f"{src.stem}__{ts}__{safeReason}{src.suffix}"
    dest = bdir / backupName
    counter = 1
    while dest.exists():
        dest = bdir / f"{src.stem}__{ts}_{counter}__{safeReason}{src.suffix}"
        counter += 1

    shutil.copy2(src, dest)
    prune_backups(src.stem, bdir, maxBackups=maxBackups, suffix=src.suffix)
    return dest


def quarantine_corrupted_file(
    path: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
) -> Optional[Path]:
    """Preserve a corrupted configuration file in `backups/` before recovery or overwrite.

    Args:
        path: Path to the corrupted file.
        backupsDir: Backup directory where the quarantined copy will be stored.
        maxBackups: Maximum retained backups for this file stem.

    Returns:
        Path to the quarantined copy, or `None` if the source could not be backed up.
    """
    try:
        return create_backup(path, backupsDir=backupsDir, maxBackups=maxBackups, reason="corrupted")
    except OSError:
        return None


def prune_backups(
    stem: str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
    suffix: str = ".json",
) -> int:
    """Keep only the newest `maxBackups` files matching `stem__*<suffix>`.

    Args:
        stem: Base filename stem (e.g. `"c172"`).
        backupsDir: Directory containing backups.
        maxBackups: Maximum snapshots to retain (`<= 0` disables pruning).
        suffix: File extension filter (default `".json"`).

    Returns:
        Number of old backup files removed.
    """
    if maxBackups <= 0:
        return 0
    bdir = Path(backupsDir)
    if not bdir.exists():
        return 0
    matches = sorted(
        (p for p in bdir.glob(f"{stem}__*{suffix}") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for old in matches[maxBackups:]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def list_backups(
    targetPath: Optional[Path | str] = None,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
) -> List[Dict[str, Any]]:
    """List JSON backup snapshots newest-first, optionally filtered to a specific config file.

    Args:
        targetPath: Optional target config file whose stem should be matched.
        backupsDir: Directory containing backup snapshots.

    Returns:
        List of metadata dicts (`path`, `name`, `stem`, `timestamp`, `ts_raw`, `reason`, `size`, `mtime`).
    """
    bdir = Path(backupsDir)
    if not bdir.exists():
        return []
    stemFilter = Path(targetPath).stem if targetPath else None
    records: List[Dict[str, Any]] = []
    for entry in bdir.iterdir():
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        parts = entry.stem.split("__")
        stem = parts[0]
        if stemFilter and stem != stemFilter:
            continue
        tsRaw = parts[1] if len(parts) > 1 else ""
        reason = parts[2] if len(parts) > 2 else "backup"
        try:
            stat = entry.stat()
            mtime = dt.datetime.fromtimestamp(stat.st_mtime)
            size = stat.st_size
        except OSError:
            continue
        records.append({
            "path": entry,
            "name": entry.name,
            "stem": stem,
            "timestamp": mtime.strftime("%Y-%m-%d %H:%M:%S"),
            "ts_raw": tsRaw,
            "reason": reason,
            "size": size,
            "mtime": mtime.timestamp(),
        })
    records.sort(key=lambda r: r["mtime"], reverse=True)
    return records


def _read_json_object(path: Path | str) -> Dict[str, Any]:
    """Read and parse a UTF-8 JSON file, asserting it is a non-empty JSON object.

    Args:
        path: Path to the JSON file.

    Returns:
        Parsed JSON dictionary.

    Raises:
        FileNotFoundError: If `path` does not exist.
        ConfigCorruptedError: If the file is empty, not valid UTF-8, invalid JSON, or not a JSON object.
    """
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Configuration file not found: {target}")
    try:
        rawText = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigCorruptedError(target, f"Invalid UTF-8 encoding ({exc})") from exc
    except OSError as exc:
        raise ConfigCorruptedError(target, f"Unreadable file ({exc})") from exc

    if not rawText.strip():
        raise ConfigCorruptedError(target, "File is empty.")

    try:
        parsed = json.loads(rawText)
    except json.JSONDecodeError as exc:
        raise ConfigCorruptedError(
            target, f"Invalid JSON syntax at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc

    if not isinstance(parsed, dict):
        raise ConfigCorruptedError(
            target, f"Expected a JSON object at root, found {type(parsed).__name__}."
        )
    return parsed


def load_profile(path: Path | str) -> Dict[str, Any]:
    """Load, validate, and normalize a profile JSON file.

    Args:
        path: Path to the profile JSON file.

    Returns:
        Normalized v2 profile dictionary.

    Raises:
        FileNotFoundError: If the profile file does not exist.
        ConfigCorruptedError: If the file is empty, unreadable, invalid JSON, or non-object JSON.
    """
    target = Path(path)
    raw = _read_json_object(target)
    try:
        return normalize_profile(raw, defaultName=target.stem)
    except ValueError as exc:
        raise ConfigCorruptedError(target, str(exc)) from exc


def find_latest_valid_backup(
    targetPath: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
) -> Optional[Path]:
    """Return the newest backup snapshot for `targetPath` that parses as a valid profile.

    Skips any corrupted backups (including previously quarantined `corrupted` snapshots).

    Args:
        targetPath: Original profile file path whose backups should be searched.
        backupsDir: Directory where backups are stored.

    Returns:
        Path to the newest valid backup, or `None` if none exists.
    """
    records = list_backups(targetPath=targetPath, backupsDir=backupsDir)
    for rec in records:
        if rec.get("reason") == "corrupted":
            continue
        try:
            load_profile(rec["path"])
            return rec["path"]
        except (ConfigCorruptedError, FileNotFoundError, OSError):
            continue
    return None


def load_profile_with_recovery(
    path: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
    autoRecover: bool = False,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Load a profile with optional automatic recovery from the newest valid backup.

    When `path` is corrupted and `autoRecover` is True and a valid backup exists:
    1. Quarantines the corrupted file to `backups/<stem>__<ts>__corrupted.json`.
    2. Atomically restores the newest valid backup over `path`.
    3. Returns `(profile, recoveryInfo)` describing the backup used.

    When `path` is corrupted and recovery is not enabled (or no valid backup exists),
    raises `ConfigCorruptedError` with `latestBackup` populated if a valid backup exists.

    Args:
        path: Profile file path to load.
        backupsDir: Backup directory to search for recovery snapshots.
        maxBackups: Retention limit for quarantine/restore backups.
        autoRecover: Whether to automatically restore from backup if `path` is corrupted.

    Returns:
        Tuple of `(normalizedProfile, recoveryInfoOrNone)`.

    Raises:
        FileNotFoundError: If `path` does not exist.
        ConfigCorruptedError: If `path` is corrupted and not recovered.
    """
    target = Path(path)
    try:
        return load_profile(target), None
    except ConfigCorruptedError as err:
        latestBackup = find_latest_valid_backup(target, backupsDir=backupsDir)
        if not autoRecover or latestBackup is None:
            raise ConfigCorruptedError(target, err.reason, latestBackup=latestBackup) from err

        quarantinePath = quarantine_corrupted_file(target, backupsDir=backupsDir, maxBackups=maxBackups)
        recovered = load_profile(latestBackup)
        atomic_write_json(target, recovered)
        recoveryInfo = {
            "reason": err.reason,
            "restored_from": latestBackup,
            "quarantined_to": quarantinePath,
        }
        return recovered, recoveryInfo


def save_profile(
    path: Path | str,
    profile: Dict[str, Any],
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
    reason: str = "save",
) -> Tuple[Path, Optional[Path]]:
    """Back up any existing file at `path`, then atomically save the normalized profile.

    Args:
        path: Destination profile path.
        profile: Profile dictionary to normalize and write.
        backupsDir: Directory for timestamped backups.
        maxBackups: Maximum number of backups retained per profile stem.
        reason: Backup reason suffix (default `"save"`).

    Returns:
        Tuple of `(savedPath, backupPathOrNone)`.
    """
    target = Path(path)
    backupPath = create_backup(target, backupsDir=backupsDir, maxBackups=maxBackups, reason=reason)
    normalized = normalize_profile(profile, defaultName=target.stem)
    atomic_write_json(target, normalized)
    return target, backupPath


def delete_profile(
    path: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
) -> Optional[Path]:
    """Back up a profile file with reason `'delete'` and remove it from disk.

    Args:
        path: Profile file path to delete.
        backupsDir: Backup directory.
        maxBackups: Maximum backups to retain.

    Returns:
        Path to the delete backup snapshot, or `None` if `path` did not exist.
    """
    target = Path(path)
    backupPath = create_backup(target, backupsDir=backupsDir, maxBackups=maxBackups, reason="delete")
    if target.exists():
        target.unlink()
    return backupPath


def restore_backup(
    backupPath: Path | str,
    destPath: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Safely restore a validated profile backup over `destPath` using an atomic write.

    Creates a `pre_restore` safety backup of `destPath` before overwriting it.

    Args:
        backupPath: Path to the backup JSON snapshot to restore.
        destPath: Destination profile file path.
        backupsDir: Directory for the `pre_restore` safety backup.
        maxBackups: Maximum backups to retain.

    Returns:
        Tuple of `(restoredNormalizedProfile, preRestoreBackupPathOrNone)`.

    Raises:
        FileNotFoundError: If `backupPath` does not exist.
        ConfigCorruptedError: If the backup file itself is corrupted.
    """
    srcBackup = Path(backupPath)
    dest = Path(destPath)
    if not srcBackup.exists():
        raise FileNotFoundError(f"Backup not found: {srcBackup}")
    # Validate JSON and profile structure before modifying dest
    profile = load_profile(srcBackup)
    preBackup = create_backup(dest, backupsDir=backupsDir, maxBackups=maxBackups, reason="pre_restore")
    atomic_write_json(dest, profile)
    return profile, preBackup


def restore_json_backup(
    backupPath: Path | str,
    destPath: Path | str,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 25,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Safely restore a non-profile JSON backup (such as `settings.json` or `datarefs_cache.json`).

    Validates that the backup is a valid JSON object, saves a `pre_restore` backup of
    `destPath`, and writes the restored JSON atomically.

    Args:
        backupPath: Path to the backup JSON file.
        destPath: Destination file path.
        backupsDir: Backup directory for the `pre_restore` safety copy.
        maxBackups: Maximum retained backups.

    Returns:
        Tuple of `(restoredDict, preRestoreBackupPathOrNone)`.
    """
    srcBackup = Path(backupPath)
    dest = Path(destPath)
    data = _read_json_object(srcBackup)
    preBackup = create_backup(dest, backupsDir=backupsDir, maxBackups=maxBackups, reason="pre_restore")
    atomic_write_json(dest, data)
    return data, preBackup


def discover_profiles(projectRoot: Path | str = PROJECT_ROOT) -> List[Path]:
    """Discover all JSON profiles in `profiles/` plus root `layout.json` if present.

    Args:
        projectRoot: Root directory of the XPSD workspace.

    Returns:
        Sorted list of profile `Path` objects.
    """
    root = Path(projectRoot)
    results: List[Path] = []
    profilesDir = root / "profiles"
    if profilesDir.exists():
        results.extend(sorted(p for p in profilesDir.glob("*.json") if p.is_file()))
    layout = root / "layout.json"
    if layout.exists() and layout.is_file():
        results.append(layout)
    return results


def load_settings(
    settingsPath: Path | str = DEFAULT_SETTINGS_PATH,
    backupsDir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Load and validate studio/network settings from `settings.json`.

    If the file is missing, returns defaults. If the file is corrupted (bad UTF-8,
    invalid JSON, or non-object JSON), quarantines a backup copy, logs a warning
    to `stderr`, and returns clean defaults so startup never crashes.

    Args:
        settingsPath: Path to `settings.json`.
        backupsDir: Optional backup directory for quarantining a corrupted file.

    Returns:
        Normalized settings dictionary.
    """
    path = Path(settingsPath)
    if not path.exists():
        return copy.deepcopy(DEFAULT_SETTINGS)
    try:
        raw = _read_json_object(path)
        return normalize_settings(raw)
    except ConfigCorruptedError as exc:
        quarantineDir = Path(backupsDir) if backupsDir is not None else DEFAULT_BACKUPS_DIR
        qPath = quarantine_corrupted_file(path, backupsDir=quarantineDir)
        qNote = f" (quarantined to {qPath.name})" if qPath else ""
        print(f"[xpsd] Warning: {exc}; using defaults{qNote}.", file=sys.stderr)
        return copy.deepcopy(DEFAULT_SETTINGS)


def save_settings(
    settings: Dict[str, Any],
    settingsPath: Path | str = DEFAULT_SETTINGS_PATH,
    backupsDir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Normalize, back up, and atomically write `settings.json`.

    Args:
        settings: Settings dictionary (partial or full).
        settingsPath: Destination `settings.json` path.
        backupsDir: Optional override for backup directory.

    Returns:
        Path to the created settings backup, or `None` on first save.
    """
    path = Path(settingsPath)
    normalized = normalize_settings(settings)
    bdir = (
        Path(backupsDir)
        if backupsDir is not None
        else (resolve_project_path(normalized.get("backups_dir", "backups")) or DEFAULT_BACKUPS_DIR)
    )
    maxB = max(1, _safe_int(normalized.get("max_backups", 25), 25))
    backupPath = create_backup(path, backupsDir=bdir, maxBackups=maxB, reason="settings")
    atomic_write_json(path, normalized)
    return backupPath


# --- Profile Starter Templates ---
def create_template_profile(name: str, category: str = "Game", template: str = "blank") -> Dict[str, Any]:
    """Generate a ready-to-use v2 profile dictionary from a starter template.

    Supported templates: `"xplane"`, `"game"`, `"desktop"`, `"blank"`.

    Args:
        name: Profile display name.
        category: Profile category (see `PROFILE_CATEGORIES`).
        template: Starter layout template identifier.

    Returns:
        Complete v2 profile dictionary.
    """
    isXplane = template == "xplane" or category == "X-Plane"
    profile: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "aircraft": name,
        "category": category,
        "description": "",
        "telemetry": {
            "enabled": isXplane,
            "type": "xplane_udp",
            "xp_ip": "127.0.0.1",
            "xp_port": 49000,
            "listen_port": 49005,
            "xp_api_port": 8086,
            "freq": 10,
        },
        "current_page": "MAIN",
        "pages": {"MAIN": {}},
    }

    if template == "xplane":
        apBtn = default_button("stateful", "AP")
        apBtn["dataref"] = "sim/cockpit/autopilot/autopilot_mode"
        apBtn["vjoy"] = "BTN_0"
        apBtn["action"]["vjoy"] = "BTN_0"
        apBtn["led"]["enabled"] = True
        apBtn["led"]["on_value"] = "2.0"
        apBtn["states"] = {
            "0.0": {"label": "AP\nOFF", "image": None, "bg": [45, 48, 56], "fg": [220, 224, 232], "animation_fps": 10},
            "1.0": {"label": "AP\nFD", "image": None, "bg": [32, 74, 135], "fg": [255, 255, 255], "animation_fps": 10},
            "2.0": {"label": "AP\nENG", "image": None, "bg": [28, 125, 68], "fg": [255, 255, 255], "animation_fps": 10},
            "fallback": {"label": "AP\n---", "image": None, "bg": [60, 40, 40], "fg": [240, 200, 200], "animation_fps": 10},
        }
        trimRo = default_button("read_only", "TRIM")
        trimRo["dataref"] = "sim/cockpit2/controls/elevator_trim"
        trimRo["label_format"] = "TRIM\n{val:+.2f}"
        trimRo["bg"] = [26, 30, 42]

        navBtn = default_button("nav", "COMMS\n-->")
        navBtn["bg"] = [30, 62, 110]
        navBtn["action"]["target"] = "COMMS"
        navBtn["target"] = "COMMS"

        backBtn = default_button("nav", "<--\nMAIN")
        backBtn["bg"] = [30, 62, 110]
        backBtn["action"]["target"] = "MAIN"
        backBtn["target"] = "MAIN"

        profile["description"] = "X-Plane 12 starter profile with autopilot states and live trim readout."
        profile["pages"]["MAIN"] = {"0": apBtn, "2": trimRo, "14": navBtn}
        profile["pages"]["COMMS"] = {"14": backBtn}

    elif template == "game":
        profile["description"] = "General game profile using virtual joystick buttons and keyboard hotkeys."
        for idx, (lbl, hk, bg) in enumerate([
            ("MAP", "KEY_M", [44, 58, 78]),
            ("INV", "KEY_I", [58, 52, 78]),
            ("RELOAD", "KEY_R", [74, 50, 44]),
            ("USE", "KEY_E", [42, 72, 56]),
            ("PUSH\nTALK", "KEY_V", [84, 62, 34]),
        ]):
            btn = default_button("write_only", lbl)
            btn["bg"] = bg
            btn["action"] = {"type": "hotkey", "vjoy": "", "hotkey": hk, "command": "", "target": ""}
            profile["pages"]["MAIN"][str(idx)] = btn

    elif template == "desktop":
        profile["description"] = "Desktop & media utility shortcuts using hotkeys and shell commands."
        items = [
            ("0", "MUTE", "hotkey", "KEY_MUTE", "", [90, 42, 48]),
            ("1", "VOL\n-", "hotkey", "KEY_VOLUMEDOWN", "", [42, 50, 66]),
            ("2", "VOL\n+", "hotkey", "KEY_VOLUMEUP", "", [42, 50, 66]),
            ("3", "PLAY /\nPAUSE", "hotkey", "KEY_PLAYPAUSE", "", [36, 86, 62]),
            ("4", "NEXT", "hotkey", "KEY_NEXTSONG", "", [42, 62, 86]),
            ("5", "TERM", "command", "", "x-terminal-emulator", [40, 44, 52]),
        ]
        for keyIdx, lbl, actionType, hk, cmd, bg in items:
            btn = default_button("write_only", lbl)
            btn["bg"] = bg
            btn["action"] = {"type": actionType, "vjoy": "", "hotkey": hk, "command": cmd, "target": ""}
            profile["pages"]["MAIN"][keyIdx] = btn

    return profile


# --- Asset & Animated Image Utilities ---
def inspect_image(path: Path | str) -> Dict[str, Any]:
    """Inspect a static or animated image file and return its metadata.

    Args:
        path: Filesystem path to an image file.

    Returns:
        Dictionary containing `path`, `name`, `format`, `width`, `height`,
        `n_frames`, `is_animated`, `durations`, and `size_bytes`.

    Raises:
        FileNotFoundError: If `path` does not exist.
        ValueError: If the image file is corrupted or in an unsupported format.
    """
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Image file not found: {target}")
    try:
        with Image.open(target) as img:
            numFrames = int(getattr(img, "n_frames", 1) or 1)
            isAnimated = bool(getattr(img, "is_animated", False) or numFrames > 1)
            durations: List[int] = []
            if isAnimated:
                for frame in ImageSequence.Iterator(img):
                    rawDur = frame.info.get("duration", img.info.get("duration", 100))
                    durations.append(max(20, _safe_int(rawDur, 100)))
            else:
                durations = [0]
            return {
                "path": target,
                "name": target.name,
                "format": img.format or target.suffix.lstrip(".").upper(),
                "width": img.width,
                "height": img.height,
                "n_frames": numFrames,
                "is_animated": isAnimated,
                "durations": durations,
                "size_bytes": target.stat().st_size,
            }
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError(f"Corrupted or unsupported image '{target.name}': {exc}") from exc


def load_image_frames(
    path: Path | str,
    size: Optional[Tuple[int, int]] = None,
    fallbackFps: int = 10,
) -> Tuple[List[Image.Image], List[int]]:
    """Load all frames of a static or animated image as RGBA PIL Images with millisecond durations.

    Args:
        path: Filesystem path to the image.
        size: Optional `(width, height)` target resize tuple.
        fallbackFps: Frame rate used when an animated image omits per-frame durations.

    Returns:
        Tuple of `(rgbaFrames, durationsMs)`.

    Raises:
        FileNotFoundError: If `path` does not exist.
        ValueError: If the image file is corrupted or unreadable.
    """
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Image file not found: {target}")
    frames: List[Image.Image] = []
    durations: List[int] = []
    defaultMs = max(20, int(1000 / max(1, fallbackFps)))

    try:
        with Image.open(target) as img:
            numFrames = int(getattr(img, "n_frames", 1) or 1)
            if numFrames > 1:
                for frame in ImageSequence.Iterator(img):
                    rgba = frame.convert("RGBA")
                    if size and rgba.size != size:
                        rgba = rgba.resize(size, Image.Resampling.LANCZOS)
                    frames.append(rgba)
                    rawDur = frame.info.get("duration", img.info.get("duration", defaultMs))
                    durMs = _safe_int(rawDur, defaultMs) or defaultMs
                    durations.append(max(30, durMs))
            else:
                rgba = img.convert("RGBA")
                if size and rgba.size != size:
                    rgba = rgba.resize(size, Image.Resampling.LANCZOS)
                frames.append(rgba)
                durations.append(0)
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValueError(f"Failed to decode image '{target.name}': {exc}") from exc

    if not frames:
        raise ValueError(f"Image '{target.name}' contains no decodable frames.")
    return frames, durations


def import_asset(
    sourcePath: Path | str,
    destName: Optional[str] = None,
    assetsDir: Path | str = DEFAULT_ASSETS_DIR,
    resizeTo: Optional[Tuple[int, int]] = None,
    loop: int = 0,
) -> str:
    """Import a static or animated image into `assets/`, preserving animation frames.

    Args:
        sourcePath: Path to the source image file.
        destName: Optional target filename (sanitized automatically).
        assetsDir: Destination assets directory.
        resizeTo: Optional `(width, height)` to resize frames during import.
        loop: GIF/WebP/APNG loop count (`0` means infinite loop).

    Returns:
        Portable POSIX path relative to `PROJECT_ROOT` (e.g. `'assets/ap_pulse.gif'`).

    Raises:
        FileNotFoundError: If `sourcePath` does not exist.
        ValueError: If `sourcePath` is not a valid image.
    """
    src = Path(sourcePath).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source image not found: {src}")

    # Validate image integrity before copying into assets/
    inspect_image(src)

    adir = Path(assetsDir)
    adir.mkdir(parents=True, exist_ok=True)

    ext = src.suffix.lower() or ".png"
    if destName:
        targetNamePath = Path(destName)
        stem = sanitize_filename(targetNamePath.stem, "asset")
        outExt = targetNamePath.suffix.lower() or ext
    else:
        stem = sanitize_filename(src.stem, "asset")
        outExt = ext

    dest = adir / f"{stem}{outExt}"

    # If no resize requested, copy directly unless source and destination are identical
    if resizeTo is None:
        if src != dest.resolve():
            shutil.copy2(src, dest)
        return to_portable_path(dest)

    frames, durations = load_image_frames(src, size=resizeTo)
    if len(frames) > 1:
        if outExt not in (".gif", ".webp", ".png", ".apng"):
            outExt = ".gif"
            dest = adir / f"{stem}{outExt}"
        if outExt == ".gif":
            gifFrames = [f.convert("P", palette=Image.Palette.ADAPTIVE) for f in frames]
            gifFrames[0].save(
                dest,
                save_all=True,
                append_images=gifFrames[1:],
                duration=durations,
                loop=loop,
                optimize=False,
                disposal=2,
            )
        elif outExt == ".webp":
            frames[0].save(
                dest,
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=loop,
            )
        else:
            frames[0].save(
                dest,
                format="PNG",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=loop,
            )
    else:
        img = frames[0]
        if outExt in (".jpg", ".jpeg"):
            img = img.convert("RGB")
        img.save(dest)

    return to_portable_path(dest)


def build_animated_gif(
    framePaths: List[Path | str],
    outputName: str,
    assetsDir: Path | str = DEFAULT_ASSETS_DIR,
    fps: int = 8,
    size: Tuple[int, int] = (72, 72),
    loop: int = 0,
) -> str:
    """Assemble multiple static image files into an animated GIF inside `assets/`.

    Args:
        framePaths: Ordered sequence of image paths forming the animation frames.
        outputName: Output filename (or stem); saved with `.gif` extension.
        assetsDir: Destination assets directory.
        fps: Animation frame rate (`1..60`).
        size: Output `(width, height)` frame dimensions.
        loop: GIF loop count (`0` means infinite loop).

    Returns:
        Portable relative path to the newly generated GIF.

    Raises:
        ValueError: If `framePaths` is empty or any frame cannot be decoded.
    """
    if not framePaths:
        raise ValueError("Select at least one image frame.")
    adir = Path(assetsDir)
    adir.mkdir(parents=True, exist_ok=True)

    stem = sanitize_filename(Path(outputName).stem, "animation")
    dest = adir / f"{stem}.gif"

    durationMs = max(30, int(1000 / max(1, fps)))
    gifFrames: List[Image.Image] = []
    for framePath in framePaths:
        try:
            with Image.open(framePath) as img:
                rgba = img.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
                # Composite onto dark canvas so transparent PNG edges render cleanly in GIF
                bgCanvas = Image.new("RGBA", size, (0, 0, 0, 255))
                composited = Image.alpha_composite(bgCanvas, rgba).convert("RGB")
                gifFrames.append(composited.quantize(colors=256))
        except (UnidentifiedImageError, OSError, SyntaxError) as exc:
            raise ValueError(f"Could not read frame '{framePath}': {exc}") from exc

    gifFrames[0].save(
        dest,
        format="GIF",
        save_all=True,
        append_images=gifFrames[1:],
        duration=durationMs,
        loop=loop,
        disposal=2,
        optimize=False,
    )
    return to_portable_path(dest)


def list_assets(assetsDir: Path | str = DEFAULT_ASSETS_DIR) -> List[Path]:
    """List supported image asset files inside `assetsDir` sorted alphabetically.

    Args:
        assetsDir: Directory to scan for supported image extensions.

    Returns:
        Sorted list of matching asset `Path` objects.
    """
    adir = Path(assetsDir)
    if not adir.exists():
        return []
    return sorted(
        p for p in adir.iterdir()
        if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS
    )


# --- X-Plane 12 Web API Dataref & Command Catalog ---
def _normalize_dataref_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """Normalize a raw dataref record from the X-Plane Web API, DataRefs.txt, or cache.

    Args:
        raw: Candidate dataref dictionary.

    Returns:
        Normalized dataref dict, or `None` if `raw` lacks a valid `name`.
    """
    if not isinstance(raw, dict):
        return None
    name = _safe_str(raw.get("name")).strip()
    if not name:
        return None
    valType = _safe_str(raw.get("value_type") or raw.get("type")).strip()
    writableRaw = raw.get("is_writable")
    if writableRaw is None:
        writableRaw = raw.get("writable")
    if isinstance(writableRaw, bool):
        writable: Optional[bool] = writableRaw
    elif isinstance(writableRaw, str):
        wLower = writableRaw.strip().lower()
        writable = (
            True if wLower in ("y", "yes", "true", "1", "rw")
            else (False if wLower in ("n", "no", "false", "0", "r", "ro") else None)
        )
    else:
        writable = None
    return {
        "name": name,
        "value_type": valType,
        "writable": writable,
        "units": _safe_str(raw.get("units")).strip(),
        "description": _safe_str(raw.get("description")).strip(),
    }


def _normalize_command_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """Normalize a raw X-Plane command record from the Web API, Commands.txt, or cache.

    Args:
        raw: Candidate command dictionary.

    Returns:
        Normalized command dict (`name`, `description`), or `None` if invalid.
    """
    if not isinstance(raw, dict):
        return None
    name = _safe_str(raw.get("name")).strip()
    if not name:
        return None
    return {
        "name": name,
        "description": _safe_str(raw.get("description")).strip(),
    }


def _http_get_json(url: str, timeout: float = 8.0) -> Any:
    """Perform an HTTP GET request expecting a JSON payload.

    Args:
        url: Full HTTP(S) URL to request.
        timeout: Socket timeout in seconds.

    Returns:
        Decoded JSON structure.
    """
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "XPSD-Studio/2"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        rawBody = resp.read().decode("utf-8", errors="replace")
    return json.loads(rawBody)


def fetch_xplane_api_resource(
    baseUrl: str,
    resource: str,
    timeout: float = 8.0,
    apiVersions: Tuple[str, ...] = ("v2", "v1"),
    pageSize: int = 2000,
) -> Tuple[List[Dict[str, Any]], str]:
    """Fetch all `datarefs` or `commands` from the X-Plane 12 Local Web API.

    Tries API versions in order (`v2`, then `v1`) and paginates automatically when
    `meta.total` exceeds the initial page length, with an upper page-iteration guard.

    Args:
        baseUrl: X-Plane Web API base URL (e.g., `"http://127.0.0.1:8086"`).
        resource: Endpoint resource name (`"datarefs"` or `"commands"`).
        timeout: Per-request timeout in seconds.
        apiVersions: Ordered API versions to probe.
        pageSize: Number of entries requested per pagination call.

    Returns:
        Tuple of `(itemsList, matchedEndpointUrl)`.

    Raises:
        ConnectionError: If none of the API versions could be reached or returned valid data.
    """
    base = baseUrl.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"http://{base}"

    lastErr: Optional[Exception] = None
    for ver in apiVersions:
        endpoint = f"{base}/api/{ver}/{resource}"
        try:
            payload = _http_get_json(endpoint, timeout=timeout)
        except urllib.error.HTTPError as exc:
            lastErr = exc
            code, reason = exc.code, exc.reason
            try:
                exc.close()
            except Exception:
                pass
            if code in (404, 405):
                continue
            raise ConnectionError(f"X-Plane API returned HTTP {code} for {endpoint}: {reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            lastErr = exc
            continue

        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            lastErr = ValueError(f"Unexpected JSON response from {endpoint}")
            continue

        items: List[Dict[str, Any]] = list(payload["data"])
        meta = payload.get("meta")
        total = meta.get("total") if isinstance(meta, dict) else None
        if isinstance(total, int) and total > len(items):
            start = len(items)
            maxPages = 200
            pageCount = 0
            while start < total and pageCount < maxPages:
                sep = "&" if "?" in endpoint else "?"
                pagedUrl = f"{endpoint}{sep}start={start}&limit={pageSize}"
                pagePayload = _http_get_json(pagedUrl, timeout=timeout)
                chunk = pagePayload.get("data") if isinstance(pagePayload, dict) else None
                if not isinstance(chunk, list) or not chunk:
                    break
                items.extend(chunk)
                start += len(chunk)
                pageCount += 1

        return items, endpoint

    raise ConnectionError(
        f"Could not reach X-Plane Web API at {base} for '{resource}'. "
        "Ensure X-Plane 12 (12.1.1+) is running with its Web API enabled on port 8086, "
        "or import Resources/plugins/DataRefs.txt offline."
    ) from lastErr


def default_dataref_catalog() -> Dict[str, Any]:
    """Return a starter catalog populated with curated common X-Plane 12 datarefs."""
    entries = [
        {
            "name": ref,
            "value_type": "",
            "writable": None,
            "units": "",
            "description": desc,
        }
        for desc, ref in COMMON_XPLANE_DATAREFS
    ]
    entries.sort(key=lambda e: e["name"].lower())
    return {
        "schema_version": 1,
        "updated_at": "",
        "source": "built-in defaults",
        "datarefs": entries,
        "commands": [],
    }


def load_dataref_cache(cachePath: Path | str = DEFAULT_DATAREF_CACHE_PATH) -> Dict[str, Any]:
    """Load the cached X-Plane dataref/command catalog, safely falling back on corruption.

    Guards against corrupted JSON, non-object roots, and non-list `datarefs` / `commands`
    fields so the studio always has a usable catalog.

    Args:
        cachePath: Path to `datarefs_cache.json`.

    Returns:
        Normalized dataref catalog dictionary.
    """
    path = Path(cachePath)
    if not path.exists():
        return default_dataref_catalog()
    try:
        raw = _read_json_object(path)
    except ConfigCorruptedError as exc:
        print(f"[xpsd] Warning: {exc}; falling back to built-in datarefs.", file=sys.stderr)
        return default_dataref_catalog()

    rawDatarefs = raw.get("datarefs")
    rawCommands = raw.get("commands")
    datarefs = [
        d for d in (_normalize_dataref_entry(x) for x in rawDatarefs) if d
    ] if isinstance(rawDatarefs, list) else []
    commands = [
        c for c in (_normalize_command_entry(x) for x in rawCommands) if c
    ] if isinstance(rawCommands, list) else []

    if not datarefs:
        datarefs = default_dataref_catalog()["datarefs"]

    return {
        "schema_version": 1,
        "updated_at": _safe_str(raw.get("updated_at")),
        "source": _safe_str(raw.get("source"), "cache") or "cache",
        "datarefs": datarefs,
        "commands": commands,
    }


def save_dataref_cache(
    catalog: Dict[str, Any],
    cachePath: Path | str = DEFAULT_DATAREF_CACHE_PATH,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 10,
) -> Tuple[Path, Optional[Path]]:
    """Save the X-Plane dataref/command catalog flat file atomically with a timestamped backup.

    Args:
        catalog: Catalog dictionary to write.
        cachePath: Destination path (`datarefs_cache.json`).
        backupsDir: Directory for backup snapshots.
        maxBackups: Maximum cache backups to retain.

    Returns:
        Tuple of `(savedPath, backupPathOrNone)`.
    """
    target = Path(cachePath)
    backupPath = create_backup(target, backupsDir=backupsDir, maxBackups=maxBackups, reason="datarefs")
    atomic_write_json(target, catalog)
    return target, backupPath


def _merge_datarefs(
    primary: List[Dict[str, Any]],
    existingDescriptions: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Deduplicate, enrich missing descriptions/units from existing cache, and sort by name.

    Args:
        primary: Primary list of raw dataref dicts.
        existingDescriptions: Optional map of previously known dataref metadata by name.

    Returns:
        Sorted, deduplicated list of normalized dataref entries.
    """
    byName: Dict[str, Dict[str, Any]] = {}
    fallbackDesc = {ref: desc for desc, ref in COMMON_XPLANE_DATAREFS}
    for raw in primary:
        entry = _normalize_dataref_entry(raw)
        if not entry:
            continue
        name = entry["name"]
        if existingDescriptions and name in existingDescriptions:
            prev = existingDescriptions[name]
            if not entry["description"] and prev.get("description"):
                entry["description"] = prev["description"]
            if not entry["units"] and prev.get("units"):
                entry["units"] = prev["units"]
            if entry["writable"] is None and prev.get("writable") is not None:
                entry["writable"] = prev["writable"]
        if not entry["description"] and name in fallbackDesc:
            entry["description"] = fallbackDesc[name]
        byName[name] = entry
    return [byName[k] for k in sorted(byName.keys(), key=str.lower)]


def sync_xplane_api_catalog(
    xpIp: str = "127.0.0.1",
    xpApiPort: int = 8086,
    baseUrl: Optional[str] = None,
    cachePath: Path | str = DEFAULT_DATAREF_CACHE_PATH,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 10,
    timeout: float = 10.0,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Pull all datarefs (and commands if available) from the X-Plane 12 Web API and cache locally.

    Args:
        xpIp: Hostname or IP of the X-Plane 12 machine.
        xpApiPort: Local Web API port (default `8086`).
        baseUrl: Optional explicit full URL overriding `xpIp` and `xpApiPort`.
        cachePath: Local flat-file JSON cache path.
        backupsDir: Backup directory for previous cache snapshots.
        maxBackups: Maximum cache backups to retain.
        timeout: HTTP timeout per request in seconds.

    Returns:
        Tuple of `(updatedCatalog, backupPathOrNone)`.
    """
    url = baseUrl.strip() if baseUrl else f"http://{xpIp}:{xpApiPort}"
    existing = load_dataref_cache(cachePath)
    existingMap = {d["name"]: d for d in existing.get("datarefs", [])}

    rawRefs, refsEndpoint = fetch_xplane_api_resource(url, "datarefs", timeout=timeout)
    datarefs = _merge_datarefs(rawRefs, existingDescriptions=existingMap)

    commands: List[Dict[str, Any]] = list(existing.get("commands", []))
    cmdSource = ""
    try:
        rawCmds, cmdSource = fetch_xplane_api_resource(url, "commands", timeout=timeout, apiVersions=("v2", "v1"))
        byCmd: Dict[str, Dict[str, Any]] = {}
        for rawCmd in rawCmds:
            cmdEntry = _normalize_command_entry(rawCmd)
            if cmdEntry:
                byCmd[cmdEntry["name"]] = cmdEntry
        commands = [byCmd[k] for k in sorted(byCmd.keys(), key=str.lower)]
    except ConnectionError:
        # Web API v1 does not expose /commands — retain any previously cached commands.
        pass

    sourceDesc = refsEndpoint + (f" (+ {len(commands)} commands)" if cmdSource else "")
    catalog = {
        "schema_version": 1,
        "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": sourceDesc,
        "datarefs": datarefs,
        "commands": commands,
    }
    _, backupPath = save_dataref_cache(catalog, cachePath=cachePath, backupsDir=backupsDir, maxBackups=maxBackups)
    return catalog, backupPath


def parse_datarefs_txt(path: Path | str) -> List[Dict[str, Any]]:
    """Parse X-Plane's tab-delimited `Resources/plugins/DataRefs.txt` file.

    Args:
        path: Path to `DataRefs.txt`.

    Returns:
        Sorted, deduplicated list of normalized dataref dictionaries.
    """
    target = Path(path)
    entries: List[Dict[str, Any]] = []
    with target.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = line.rstrip("\r\n").split("\t")
            name = parts[0].strip()
            if "/" not in name:
                continue
            valType = parts[1].strip() if len(parts) > 1 else ""
            writableTok = parts[2].strip() if len(parts) > 2 else ""
            units = parts[3].strip() if len(parts) > 3 else ""
            desc = parts[4].strip() if len(parts) > 4 else ""
            entry = _normalize_dataref_entry({
                "name": name,
                "value_type": valType,
                "writable": writableTok,
                "units": units,
                "description": desc,
            })
            if entry:
                entries.append(entry)
    return _merge_datarefs(entries)


def parse_commands_txt(path: Path | str) -> List[Dict[str, Any]]:
    """Parse X-Plane's `Resources/plugins/Commands.txt` file.

    Args:
        path: Path to `Commands.txt`.

    Returns:
        Sorted list of normalized command dictionaries (`name`, `description`).
    """
    target = Path(path)
    byName: Dict[str, Dict[str, Any]] = {}
    with target.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = stripped.split(None, 1)
            name = parts[0].strip()
            if "/" not in name:
                continue
            desc = parts[1].strip() if len(parts) > 1 else ""
            byName[name] = {"name": name, "description": desc}
    return [byName[k] for k in sorted(byName.keys(), key=str.lower)]


def import_datarefs_txt(
    path: Path | str,
    cachePath: Path | str = DEFAULT_DATAREF_CACHE_PATH,
    backupsDir: Path | str = DEFAULT_BACKUPS_DIR,
    maxBackups: int = 10,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Import X-Plane's `DataRefs.txt` (and sibling `Commands.txt` if present) into the local cache.

    Args:
        path: Path to `DataRefs.txt`.
        cachePath: Destination cache JSON path.
        backupsDir: Directory for backup snapshots.
        maxBackups: Maximum cache backups to retain.

    Returns:
        Tuple of `(updatedCatalog, backupPathOrNone)`.

    Raises:
        ValueError: If no valid dataref entries are found in `path`.
    """
    target = Path(path)
    datarefs = parse_datarefs_txt(target)
    if not datarefs:
        raise ValueError(f"No valid datarefs found in {target}")

    existing = load_dataref_cache(cachePath)
    commands = list(existing.get("commands", []))
    siblingCmds = target.parent / "Commands.txt"
    sourceDesc = str(target.name)
    if siblingCmds.exists():
        try:
            commands = parse_commands_txt(siblingCmds)
            sourceDesc += f" + {siblingCmds.name}"
        except Exception:
            pass

    catalog = {
        "schema_version": 1,
        "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": sourceDesc,
        "datarefs": datarefs,
        "commands": commands,
    }
    _, backupPath = save_dataref_cache(catalog, cachePath=cachePath, backupsDir=backupsDir, maxBackups=maxBackups)
    return catalog, backupPath


def extract_dataref_namespaces(entries: List[Dict[str, Any]]) -> List[str]:
    """Return sorted namespace prefixes (e.g., `'sim/cockpit2'`) for GUI filter dropdowns.

    Args:
        entries: List of dataref catalog entries.

    Returns:
        List starting with `"All"`, followed by sorted `sim/<group>` namespaces and
        `"Custom / 3rd Party"` if non-`sim/` datarefs are present.
    """
    namespaces = set()
    hasCustom = False
    for entry in entries:
        name = entry.get("name", "")
        if name.startswith("sim/"):
            parts = name.split("/")
            if len(parts) >= 2:
                namespaces.add(f"{parts[0]}/{parts[1]}")
        elif name:
            hasCustom = True
    result = ["All", *sorted(namespaces)]
    if hasCustom:
        result.append("Custom / 3rd Party")
    return result


def filter_datarefs(
    entries: List[Dict[str, Any]],
    query: str = "",
    namespace: str = "All",
    valueType: str = "All",
    writableOnly: bool = False,
) -> List[Dict[str, Any]]:
    """Filter dataref entries using multi-token search across name, type, units, and description.

    Args:
        entries: Full list of dataref catalog entries.
        query: Space-separated search tokens (all tokens must match).
        namespace: Namespace prefix filter (`"All"`, `"sim/..."`, or `"Custom / 3rd Party"`).
        valueType: Value type filter (`"All"`, `"int"`, `"float"`, etc.).
        writableOnly: When True, retain only entries with `writable is True`.

    Returns:
        Filtered list of matching dataref dictionaries.
    """
    tokens = [tok.lower() for tok in query.strip().split() if tok.strip()]
    valTypeLower = valueType.strip().lower() if valueType and valueType != "All" else ""
    nsFilter = namespace.strip() if namespace and namespace != "All" else ""

    out: List[Dict[str, Any]] = []
    for entry in entries:
        name = entry.get("name", "")
        if nsFilter == "Custom / 3rd Party":
            if name.startswith("sim/"):
                continue
        elif nsFilter and not name.startswith(nsFilter + "/"):
            continue
        if valTypeLower and str(entry.get("value_type", "")).lower() != valTypeLower:
            continue
        if writableOnly and entry.get("writable") is not True:
            continue
        if tokens:
            haystack = f"{name} {entry.get('description', '')} {entry.get('value_type', '')} {entry.get('units', '')}".lower()
            if not all(tok in haystack for tok in tokens):
                continue
        out.append(entry)
    return out


# --- Live Bridge State & Hot-Reload IPC Helpers ---
def is_xpsd_bridge_pid_alive(pid: int) -> bool:
    """Return True if `pid` refers to a currently running `xpsd.py` bridge process.

    Verifies both process existence (`os.kill(pid, 0)`) and, when `/proc/<pid>/cmdline`
    is available on Linux, that the command line invokes `xpsd.py` so recycled PIDs are
    never signaled by mistake.

    Args:
        pid: Process ID to inspect.

    Returns:
        True when `pid` is an active `xpsd.py` process.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmdlinePath = Path(f"/proc/{pid}/cmdline")
    if cmdlinePath.exists():
        try:
            rawCmd = cmdlinePath.read_bytes().decode("utf-8", errors="ignore")
            if "xpsd.py" not in rawCmd:
                return False
        except OSError:
            return False
    return True


def write_bridge_state(
    pid: int,
    configPath: Path | str,
    statePath: Path | str = BRIDGE_STATE_PATH,
) -> Path:
    """Atomically record the running bridge PID and active profile path for Studio discovery.

    Args:
        pid: Running `xpsd.py` process ID.
        configPath: Path to the active profile JSON file.
        statePath: Destination IPC state file (default `.xpsd_bridge.json`).

    Returns:
        Path to the written bridge state file.
    """
    resolvedCfg = str(Path(configPath).expanduser().resolve())
    payload = {
        "pid": int(pid),
        "config": resolvedCfg,
        "updated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    return atomic_write_json(statePath, payload)


def clear_bridge_state(
    expectedPid: Optional[int] = None,
    statePath: Path | str = BRIDGE_STATE_PATH,
) -> None:
    """Remove the bridge state file if it belongs to `expectedPid` (or unconditionally if None).

    Args:
        expectedPid: Optional PID guard so exiting bridge instances never clobber a newer one.
        statePath: Bridge state file path.
    """
    target = Path(statePath)
    if not target.exists():
        return
    if expectedPid is not None:
        try:
            raw = _read_json_object(target)
            if _safe_int(raw.get("pid"), -1) != expectedPid:
                return
        except (ConfigCorruptedError, FileNotFoundError, OSError):
            pass
    try:
        target.unlink()
    except OSError:
        pass


def find_running_bridge(statePath: Path | str = BRIDGE_STATE_PATH) -> Optional[Dict[str, Any]]:
    """Return metadata for a live `xpsd.py` bridge recorded in `statePath`, or `None`.

    Cleans up stale or corrupted state files automatically.

    Args:
        statePath: Path to `.xpsd_bridge.json`.

    Returns:
        Dict with `pid` (`int`) and `config` (`str`), or `None` if no live bridge is found.
    """
    target = Path(statePath)
    if not target.exists():
        return None
    try:
        raw = _read_json_object(target)
    except (ConfigCorruptedError, FileNotFoundError, OSError):
        clear_bridge_state(statePath=target)
        return None

    pid = _safe_int(raw.get("pid"), -1)
    if not is_xpsd_bridge_pid_alive(pid):
        clear_bridge_state(statePath=target)
        return None
    return {
        "pid": pid,
        "config": _safe_str(raw.get("config")).strip(),
    }


def write_reload_request(
    configPath: Path | str,
    reloadPath: Path | str = BRIDGE_RELOAD_PATH,
) -> Path:
    """Atomically write the target profile path into `.xpsd_reload.json` for a live bridge.

    Args:
        configPath: Profile JSON path the live bridge should load.
        reloadPath: Destination reload request file path.

    Returns:
        Path to the written reload request file.
    """
    resolvedCfg = str(Path(configPath).expanduser().resolve())
    return atomic_write_json(reloadPath, {"config": resolvedCfg})


def consume_reload_request(reloadPath: Path | str = BRIDGE_RELOAD_PATH) -> Optional[str]:
    """Read and remove a pending reload request file, returning its target config path or `None`.

    Args:
        reloadPath: Path to `.xpsd_reload.json`.

    Returns:
        Requested config path string, or `None` if no valid request exists.
    """
    target = Path(reloadPath)
    if not target.exists():
        return None
    cfgPath: Optional[str] = None
    try:
        raw = _read_json_object(target)
        parsed = _safe_str(raw.get("config")).strip()
        cfgPath = parsed or None
    except (ConfigCorruptedError, FileNotFoundError, OSError):
        cfgPath = None
    try:
        target.unlink()
    except OSError:
        pass
    return cfgPath


def signal_bridge_reload(
    configPath: Path | str,
    pid: Optional[int] = None,
    statePath: Path | str = BRIDGE_STATE_PATH,
    reloadPath: Path | str = BRIDGE_RELOAD_PATH,
) -> bool:
    """Instruct a running `xpsd.py` bridge to hot-reload `configPath` via `.xpsd_reload.json` + `SIGHUP`.

    Args:
        configPath: Profile JSON file to load on the hardware Stream Deck.
        pid: Optional explicit bridge PID (auto-discovered from `statePath` when omitted).
        statePath: Bridge PID state file path.
        reloadPath: Reload request handoff file path.

    Returns:
        True if a live bridge process was signaled, False if no running bridge was available.
    """
    targetPid = pid
    if targetPid is None:
        running = find_running_bridge(statePath=statePath)
        if not running:
            return False
        targetPid = running["pid"]
    elif not is_xpsd_bridge_pid_alive(targetPid):
        return False

    write_reload_request(configPath, reloadPath=reloadPath)
    try:
        os.kill(targetPid, signal.SIGHUP)
        return True
    except OSError:
        clear_bridge_state(expectedPid=targetPid, statePath=statePath)
        return False
