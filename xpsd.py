#!/usr/bin/env python3
"""XPSD — Stream Deck Virtual Controller & X-Plane 12 Telemetry Bridge.

Connects an Elgato Stream Deck (5x3) to Linux virtual input (`uinput`) and
optional X-Plane 12 UDP `RREF` telemetry. Supports:

- Virtual joystick buttons (`BTN_0`..`BTN_255`) and keyboard hotkeys (`KEY_*`).
- Shell command execution and multi-page screen navigation (`nav`).
- Dynamic key rendering with labels, LED indicator bars, and static or animated
  images (`GIF`, `WebP`, `APNG`, `PNG`).
- Safe profile loading with corruption detection and optional automatic recovery
  from the newest valid backup (`--recover`).
- Offline/online X-Plane 12 Web API dataref & command catalog syncing
  (`--sync-datarefs`).

Usage:
    python3 xpsd.py --config profiles/c172.json [--debug] [--recover]
    python3 xpsd.py --sync-datarefs [--api-url http://127.0.0.1:8086]
"""

from __future__ import annotations

import argparse
import atexit
import os
import shlex
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from xpsd_core import (
    BRIDGE_RELOAD_PATH,
    BRIDGE_STATE_PATH,
    DEFAULT_BACKUPS_DIR,
    DEFAULT_DATAREF_CACHE_PATH,
    ConfigCorruptedError,
    clear_bridge_state,
    consume_reload_request,
    load_image_frames,
    load_profile_with_recovery,
    parse_hotkey,
    resolve_button_visual,
    resolve_project_path,
    sync_xplane_api_catalog,
    write_bridge_state,
)

# --- Constants ---
# Linux kernel input event type for keys/buttons is 1 (EV_KEY)
EV_KEY = 1
VJOY_MAP: Dict[str, Tuple[int, int]] = {f"BTN_{i}": (EV_KEY, 256 + i) for i in range(256)}
MAX_IMAGE_CACHE_ENTRIES = 256
RREF_HEADER = b"RREF\x00"
RREF_STRUCT_FMT = "<5sii400s"
CMND_HEADER = b"CMND\x00"
DREF_HEADER = b"DREF\x00"
DREF_STRUCT_FMT = "<5sf500s"

# --- Runtime State Containers ---
configPath = "layout.json"
activeProfile: Dict[str, Any] = {}
pagesMap: Dict[str, Dict[str, Dict[str, Any]]] = {}
currentPage = "MAIN"
datarefCache: Dict[str, float] = {}
writtenDrefCache: Dict[str, float] = {}
deckDevice = None
deckLock = threading.Lock()
stateLock = threading.Lock()
vjoyDevice = None
_vjoyEventSig: Optional[frozenset] = None
debugMode = False
stopEvent = threading.Event()
reloadEvent = threading.Event()
telemetryStopEvent = threading.Event()
_netThread: Optional[threading.Thread] = None
_xpSenderSock: Optional[socket.socket] = None
_xpSenderLock = threading.Lock()

# Cached decoded animation/image frames: cacheKey -> (nativeFrames, durationsSec)
_imageCache: Dict[Tuple[Any, ...], Tuple[List[Any], List[float]]] = {}
# Cached TrueType PIL fonts: (fontSize, bold, italic) -> ImageFont
_fontCache: Dict[Tuple[int, bool, bool], Any] = {}
# Active per-key animation runtime state: keyIndex -> {"cacheKey": ..., "frameIdx": 0, "nextAt": float}
_keyAnimState: Dict[int, Dict[str, Any]] = {}
_animLock = threading.Lock()
# Active per-key repeat-while-held cancel events: keyIndex -> threading.Event
_activeRepeats: Dict[int, threading.Event] = {}
_repeatLock = threading.Lock()


# --- X-Plane UDP Network Driver ---
class XPlaneUDP:
    """UDP client for subscribing to and decoding X-Plane 12 `RREF` dataref packets.

    Binds a local UDP listener socket (defaulting to `0.0.0.0` so both local and
    LAN X-Plane instances are supported) and sends 413-byte `RREF\\0` subscription
    packets to X-Plane's inbound UDP port.
    """

    def __init__(
        self,
        xpIp: str = "127.0.0.1",
        xpPort: int = 49000,
        listenPort: int = 49005,
        bindIp: str = "0.0.0.0",
    ):
        """Initialize and bind the UDP socket for X-Plane `RREF` telemetry.

        Args:
            xpIp: Target X-Plane host IP address.
            xpPort: X-Plane inbound UDP port (default `49000`).
            listenPort: Local UDP port receiving X-Plane telemetry (default `49005`).
            bindIp: Local interface address to bind (default `"0.0.0.0"`).
        """
        self.xpAddress = (xpIp, xpPort)
        self.listenPort = listenPort
        self.datarefs: Dict[int, str] = {}

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bindIp, self.listenPort))
        self.sock.settimeout(0.5)

    @staticmethod
    def build_rref_packet(datarefString: str, index: int, freq: int = 10) -> bytes:
        """Build a 413-byte X-Plane `RREF` dataref request packet.

        Args:
            datarefString: X-Plane dataref path (max 399 UTF-8 bytes).
            index: Client-assigned integer identifier echoed back in responses.
            freq: Requested update frequency in Hz (`0` unsubscribes).

        Returns:
            Packed 413-byte `RREF` binary payload.

        Raises:
            ValueError: If `datarefString` exceeds 399 UTF-8 bytes.
        """
        encodedBytes = datarefString.encode("utf-8")
        if len(encodedBytes) >= 400:
            raise ValueError(f"Dataref path exceeds 399 bytes: {datarefString}")
        encodedString = encodedBytes + b"\x00"
        return struct.pack(RREF_STRUCT_FMT, RREF_HEADER, int(freq), int(index), encodedString)

    @staticmethod
    def build_cmnd_packet(commandString: str) -> bytes:
        """Build an X-Plane `CMND` UDP packet to invoke an X-Plane command once.

        Args:
            commandString: X-Plane command path (e.g. `'sim/autopilot/servos_toggle'`).

        Returns:
            Packed `CMND\\0<command>\\0` binary payload.

        Raises:
            ValueError: If `commandString` is empty or exceeds 500 UTF-8 bytes.
        """
        cleaned = commandString.strip()
        if not cleaned:
            raise ValueError("X-Plane command path must not be empty.")
        encodedBytes = cleaned.encode("utf-8")
        if len(encodedBytes) >= 500:
            raise ValueError(f"Command path exceeds 499 bytes: {cleaned}")
        return CMND_HEADER + encodedBytes + b"\x00"

    @staticmethod
    def build_dref_packet(datarefString: str, value: float) -> bytes:
        """Build a 509-byte X-Plane `DREF` UDP packet to write a float value to a writable dataref.

        Args:
            datarefString: Writable X-Plane dataref path (max 499 UTF-8 bytes).
            value: Floating-point value to write.

        Returns:
            Packed 509-byte `DREF\\0<float32><500-byte path>` binary payload.

        Raises:
            ValueError: If `datarefString` is empty or exceeds 499 UTF-8 bytes.
        """
        cleaned = datarefString.strip()
        if not cleaned:
            raise ValueError("X-Plane dataref path must not be empty.")
        encodedBytes = cleaned.encode("utf-8")
        if len(encodedBytes) >= 500:
            raise ValueError(f"Dataref path exceeds 499 bytes: {cleaned}")
        return struct.pack(DREF_STRUCT_FMT, DREF_HEADER, float(value), encodedBytes + b"\x00")

    def send_command(self, commandString: str) -> None:
        """Send a UDP `CMND` packet to X-Plane to trigger a command."""
        msg = self.build_cmnd_packet(commandString)
        self.sock.sendto(msg, self.xpAddress)

    def write_dataref(self, datarefString: str, value: float) -> None:
        """Send a 509-byte UDP `DREF` packet to X-Plane to update a writable dataref."""
        msg = self.build_dref_packet(datarefString, value)
        self.sock.sendto(msg, self.xpAddress)

    def request_dataref(self, datarefString: str, index: int, freq: int = 10) -> None:
        """Subscribe (or unsubscribe when `freq == 0`) to a dataref on X-Plane.

        Args:
            datarefString: X-Plane dataref path.
            index: Numeric slot index mapped back to `datarefString`.
            freq: Update frequency in Hz (`0` stops updates).
        """
        try:
            msg = self.build_rref_packet(datarefString, index=index, freq=freq)
        except ValueError as exc:
            print(f"[xpsd] Skipping invalid dataref: {exc}", file=sys.stderr)
            return

        if freq > 0:
            self.datarefs[index] = datarefString
        if debugMode:
            actionVerb = "Subscribed" if freq > 0 else "Unsubscribed"
            print(f"[DEBUG] {actionVerb} Dataref [{index}]: {datarefString}")
        try:
            self.sock.sendto(msg, self.xpAddress)
        except OSError as exc:
            if debugMode:
                print(f"[DEBUG] Failed to send RREF packet for {datarefString}: {exc}")

    def read_incoming_data(self) -> Dict[str, float]:
        """Receive and decode one UDP `RREF` datagram from X-Plane.

        Returns:
            Mapping of dataref name to float value (empty dict on timeout or non-RREF packet).
        """
        results: Dict[str, float] = {}
        try:
            data, _ = self.sock.recvfrom(4096)
            if data.startswith(b"RREF"):
                payload = data[5:]
                numValues = len(payload) // 8
                for i in range(numValues):
                    chunk = payload[i * 8 : (i + 1) * 8]
                    if len(chunk) == 8:
                        idx, val = struct.unpack("<if", chunk)
                        if idx in self.datarefs:
                            results[self.datarefs[idx]] = val
        except socket.timeout:
            pass
        except OSError as exc:
            if not stopEvent.is_set():
                print(f"[xpsd] Network processing error: {exc}", file=sys.stderr)
        return results

    def close(self) -> None:
        """Unsubscribe all active datarefs (sending `freq=0`) and close the UDP socket."""
        for idx, refStr in list(self.datarefs.items()):
            try:
                self.request_dataref(refStr, index=idx, freq=0)
            except Exception:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


xpNet: Optional[XPlaneUDP] = None


# --- Virtual Input & Configuration Loading ---
def _build_virtual_input_device(profile: Dict[str, Any]):
    """Create a single Linux `uinput` device exposing all vJoy buttons and hotkeys in `profile`.

    If the profile uses no `vjoy` or `hotkey` bindings (for example, a pure X-Plane UDP
    `xp_command`/`xp_dataref` layout), returns `None` cleanly if `uinput` is unavailable.

    Args:
        profile: Normalized profile dictionary.

    Returns:
        An initialized `uinput.Device` instance, or `None` if no virtual input actions exist
        and `uinput` cannot be opened.

    Raises:
        RuntimeError: If the profile requires `vjoy`/`hotkey` bindings and `uinput` fails.
    """
    needsUinput = False
    for layout in profile.get("pages", {}).values():
        for btn in layout.values():
            action = btn.get("action", {})
            if action.get("type", "vjoy") in ("vjoy", "hotkey"):
                needsUinput = True
                break
        if needsUinput:
            break

    try:
        import uinput
    except ImportError as exc:
        if not needsUinput:
            return None
        raise RuntimeError(
            "Missing Python dependency 'python-uinput'. Install with: pip install python-uinput"
        ) from exc

    events = set()
    for layout in profile.get("pages", {}).values():
        for btn in layout.values():
            action = btn.get("action", {})
            actionType = action.get("type", "vjoy")
            if actionType == "vjoy":
                vjoyName = action.get("vjoy") or btn.get("vjoy")
                if vjoyName in VJOY_MAP:
                    events.add(VJOY_MAP[vjoyName])
            elif actionType == "hotkey":
                for keyName in parse_hotkey(action.get("hotkey", "")):
                    if hasattr(uinput, keyName):
                        events.add(getattr(uinput, keyName))
                    elif debugMode:
                        print(f"[DEBUG] Unknown uinput key skipped: {keyName}")

    if not events:
        if not needsUinput:
            return None
        events.add(uinput.BTN_0)

    global _vjoyEventSig
    eventSig = frozenset(events)
    if vjoyDevice is not None and _vjoyEventSig == eventSig:
        return vjoyDevice

    try:
        newDevice = uinput.Device(list(events), name="StreamDeck-Virtual-Controller")
        _vjoyEventSig = eventSig
        return newDevice
    except OSError as exc:
        if not needsUinput:
            if debugMode:
                print(f"[DEBUG] Skipping /dev/uinput (not needed by profile): {exc}")
            return None
        raise RuntimeError(
            f"Could not open /dev/uinput ({exc}). Ensure your user is in the 'input' group "
            "and /etc/udev/rules.d/99-uinput.rules grants 0660 access to /dev/uinput."
        ) from exc


def load_external_configuration(
    configFile: str,
    recoverFromBackup: bool = False,
    preservePage: bool = False,
) -> None:
    """Load, validate, and activate a profile JSON file and initialize its virtual controller.

    Validates the new profile and builds virtual inputs before swapping active globals so a
    failed reload leaves the previous working configuration intact.

    Args:
        configFile: Path to the profile JSON file.
        recoverFromBackup: When True, automatically recover from the newest valid backup
            if `configFile` is corrupted (quarantining the corrupted file first).
        preservePage: When True and the previous `currentPage` still exists in the newly
            loaded profile, remain on that page instead of jumping to `current_page`.

    Raises:
        FileNotFoundError: If `configFile` does not exist.
        ConfigCorruptedError: If `configFile` is corrupted and could not be recovered.
        RuntimeError: If the `uinput` virtual device cannot be created.
    """
    global activeProfile, pagesMap, currentPage, vjoyDevice, configPath, _vjoyEventSig
    if not os.path.exists(configFile):
        raise FileNotFoundError(f"Configuration profile layout file missing: {configFile}")

    loadedProfile, recoveryInfo = load_profile_with_recovery(
        configFile,
        backupsDir=DEFAULT_BACKUPS_DIR,
        autoRecover=recoverFromBackup,
    )
    if recoveryInfo is not None:
        print(
            f"[xpsd] Recovered corrupted profile '{configFile}' from backup "
            f"'{recoveryInfo['restored_from'].name}' "
            f"(quarantined broken file to '{recoveryInfo['quarantined_to'].name if recoveryInfo['quarantined_to'] else 'N/A'}').",
            file=sys.stderr,
        )

    nextVjoy = _build_virtual_input_device(loadedProfile)
    if nextVjoy is None:
        _vjoyEventSig = None

    newPages = loadedProfile["pages"]
    with stateLock:
        prevPage = currentPage
        activeProfile = loadedProfile
        pagesMap = newPages
        if preservePage and prevPage in newPages:
            currentPage = prevPage
        else:
            currentPage = activeProfile.get("current_page", next(iter(newPages.keys())))
        datarefCache.clear()
        writtenDrefCache.clear()

    configPath = configFile
    vjoyDevice = nextVjoy

    # Clear animation cache on profile reload
    with _animLock:
        _imageCache.clear()
        _keyAnimState.clear()

    profileName = activeProfile.get("name", activeProfile.get("aircraft", "Generic Profile"))
    category = activeProfile.get("category", "General")
    print(f"Loaded Profile: '{profileName}' [{category}] ({len(pagesMap)} pages).")


# --- Canvas Rendering Engine ---
def get_deck_dimensions(deck) -> Tuple[int, int]:
    """Query the Stream Deck hardware's native per-key image dimensions in pixels.

    Args:
        deck: Connected `StreamDeck` device instance.

    Returns:
        `(width, height)` pixel dimensions (defaults to `(72, 72)` if unspecified).
    """
    geom = deck.key_image_format()
    width = geom.get("width") or geom.get("size_width") or getattr(geom, "width", 72)
    height = geom.get("height") or geom.get("size_height") or getattr(geom, "height", 72)
    return int(width), int(height)


def _load_pil_font(fontSize: int = 10, bold: bool = True, italic: bool = False):
    """Load and cache a TrueType sans-serif font matching `fontSize`, `bold`, and `italic`.

    Falls back to Pillow's built-in default font if no system TrueType fonts are found.
    """
    clampedSize = max(6, min(48, int(fontSize)))
    cacheKey = (clampedSize, bool(bold), bool(italic))
    if cacheKey in _fontCache:
        return _fontCache[cacheKey]

    if bold and italic:
        filenames = ("DejaVuSans-BoldOblique.ttf", "LiberationSans-BoldItalic.ttf", "FreeSansBoldOblique.ttf")
    elif bold:
        filenames = ("DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "FreeSansBold.ttf")
    elif italic:
        filenames = ("DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf", "FreeSansOblique.ttf")
    else:
        filenames = ("DejaVuSans.ttf", "LiberationSans-Regular.ttf", "FreeSans.ttf")

    searchDirs = (
        "/usr/share/fonts/TTF",
        "/usr/share/fonts/truetype/dejavu",
        "/usr/share/fonts/liberation",
        "/usr/share/fonts/truetype/liberation",
        "/usr/share/fonts/gnu-free",
        "/usr/share/fonts/truetype/freefont",
        "",
    )
    loadedFont = None
    for fname in filenames:
        for baseDir in searchDirs:
            candidate = os.path.join(baseDir, fname) if baseDir else fname
            if baseDir and not os.path.exists(candidate):
                continue
            try:
                loadedFont = ImageFont.truetype(candidate, clampedSize)
                break
            except OSError:
                continue
        if loadedFont is not None:
            break

    if loadedFont is None:
        try:
            loadedFont = ImageFont.load_default(size=clampedSize)
        except TypeError:
            try:
                loadedFont = ImageFont.load_default()
            except IOError:
                loadedFont = None

    _fontCache[cacheKey] = loadedFont
    return loadedFont


def _compose_pil_key(
    width: int,
    height: int,
    label: str,
    bgColor: Tuple[int, int, int] = (40, 40, 40),
    fgColor: Tuple[int, int, int] = (255, 255, 255),
    baseRgba: Optional[Image.Image] = None,
    ledConfig: Optional[Dict[str, Any]] = None,
    ledEnabled: bool = False,
    ledActive: bool = False,
    ledColor: Optional[Tuple[int, int, int]] = None,
    fontSize: int = 10,
    fontBold: bool = True,
    fontItalic: bool = False,
    fontUnderline: bool = False,
) -> Image.Image:
    """Render a single Stream Deck key image with optional background frame, styled label, and LED bar.

    Args:
        width: Output image width in pixels.
        height: Output image height in pixels.
        label: Centered text label (supports newlines).
        bgColor: Solid RGB background color.
        fgColor: Label text RGB color.
        baseRgba: Optional RGBA image/animation frame composited over `bgColor`.
        ledConfig: Optional LED bar configuration dictionary (`position`, `height`, `width`, `offset`, `color_on`, `color_off`).
        ledEnabled: Whether to draw the LED bar.
        ledActive: Whether the LED bar should render in its `color_on` state when `ledColor` is omitted.
        ledColor: Optional explicit resolved RGB color for multi-state LED indicator bars.
        fontSize: Text font size in pixels (`6..48`).
        fontBold: Render label text in bold face.
        fontItalic: Render label text in italic/oblique face.
        fontUnderline: Draw a 1px underline beneath each non-empty label line.

    Returns:
        Rendered `RGB` Pillow `Image`.
    """
    if baseRgba is not None:
        canvas = Image.new("RGBA", (width, height), (*bgColor, 255))
        resizedBase = baseRgba
        if resizedBase.size != (width, height):
            resizedBase = resizedBase.resize((width, height), Image.Resampling.LANCZOS)
        image = Image.alpha_composite(canvas, resizedBase).convert("RGB")
    else:
        image = Image.new("RGB", (width, height), bgColor)

    draw = ImageDraw.Draw(image)
    if label:
        font = _load_pil_font(fontSize=fontSize, bold=fontBold, italic=fontItalic)
        if ledEnabled and ledConfig:
            ledPos = ledConfig.get("position", "bottom")
            textY = (height / 2) - 5 if ledPos == "bottom" else (height / 2) + 5
        else:
            textY = height / 2
        # Subtle drop shadow for legibility over images
        if baseRgba is not None:
            draw.text((width / 2 + 1, textY + 1), label, fill=(0, 0, 0), font=font, anchor="mm", align="center")
        draw.text((width / 2, textY), label, fill=fgColor, font=font, anchor="mm", align="center")

        if fontUnderline and font is not None:
            bbox = draw.multiline_textbbox((width / 2, textY), label, font=font, anchor="mm", align="center")
            lines = label.split("\n")
            totalH = max(1, bbox[3] - bbox[1])
            lineStep = totalH / max(1, len(lines))
            for idx, lineText in enumerate(lines):
                if not lineText.strip():
                    continue
                lineBox = draw.textbbox((0, 0), lineText, font=font)
                lineW = lineBox[2] - lineBox[0]
                ux0 = (width - lineW) / 2
                ux1 = ux0 + lineW
                uy = bbox[1] + (idx + 1) * lineStep
                draw.line([(ux0, uy), (ux1, uy)], fill=fgColor, width=1)

    if ledEnabled and ledConfig:
        ledHeight = max(1, min(height, int(ledConfig.get("height", 8))))
        ledWidth = max(4, min(width, int(ledConfig.get("width", max(4, width - 12)))))
        ledOffset = max(0, min(height - ledHeight, int(ledConfig.get("offset", 4))))
        resolvedLedColor = (
            tuple(ledColor)
            if ledColor is not None
            else (
                tuple(ledConfig.get("color_on", [46, 204, 113]))
                if ledActive
                else tuple(ledConfig.get("color_off", [60, 60, 68]))
            )
        )
        x0 = (width - ledWidth) // 2
        x1 = x0 + ledWidth - 1
        if ledConfig.get("position") == "bottom":
            y0 = height - ledHeight - ledOffset
            y1 = height - ledOffset - 1
        else:
            y0 = ledOffset
            y1 = ledOffset + ledHeight - 1
        draw.rectangle([x0, y0, x1, y1], fill=resolvedLedColor)

    return image


def _get_native_frames(
    deck,
    imagePath: str,
    width: int,
    height: int,
    label: str,
    bgColor: Tuple[int, int, int],
    fgColor: Tuple[int, int, int],
    ledConfig: Optional[Dict[str, Any]],
    ledEnabled: bool,
    ledActive: bool,
    ledColor: Optional[Tuple[int, int, int]] = None,
    fallbackFps: int = 10,
    fontSize: int = 10,
    fontBold: bool = True,
    fontItalic: bool = False,
    fontUnderline: bool = False,
) -> Optional[Tuple[List[Any], List[float], Tuple[Any, ...]]]:
    """Load, composite, and cache hardware-native key frames for a static or animated image.

    Caps `_imageCache` to `MAX_IMAGE_CACHE_ENTRIES` so dynamic telemetry labels over
    images never grow memory without bound.

    Args:
        deck: Connected `StreamDeck` device instance.
        imagePath: Portable or absolute path to the image asset.
        width: Target key width in pixels.
        height: Target key height in pixels.
        label: Text overlay label.
        bgColor: Background RGB tuple.
        fgColor: Label text RGB tuple.
        ledConfig: LED bar config dict.
        ledEnabled: Whether LED bar is rendered.
        ledActive: Whether LED bar is lit.
        ledColor: Optional explicit resolved RGB color for the LED bar.
        fallbackFps: Fallback FPS when animation frame durations are missing.

    Returns:
        Tuple `(nativeFrames, durationsSec, cacheKey)`, or `None` if the asset is missing/invalid.
    """
    from StreamDeck.ImageHelpers import PILHelper

    resolved = resolve_project_path(imagePath)
    if not resolved or not resolved.exists():
        if debugMode:
            print(f"[DEBUG] Missing image asset: {imagePath}")
        return None

    ledSig = (
        ledEnabled,
        ledActive,
        tuple(ledColor) if ledColor is not None else None,
        ledConfig.get("position") if ledConfig else None,
        ledConfig.get("height") if ledConfig else None,
        ledConfig.get("width") if ledConfig else None,
        ledConfig.get("offset") if ledConfig else None,
        tuple(ledConfig.get("color_on", [])) if ledConfig else None,
        tuple(ledConfig.get("color_off", [])) if ledConfig else None,
    )
    fontSig = (fontSize, fontBold, fontItalic, fontUnderline)
    cacheKey = (str(resolved), width, height, fallbackFps, label, bgColor, fgColor, ledSig, fontSig)
    with _animLock:
        if cacheKey in _imageCache:
            frames, durs = _imageCache[cacheKey]
            return frames, durs, cacheKey

    try:
        rgbaFrames, dursMs = load_image_frames(resolved, size=(width, height), fallbackFps=fallbackFps)
        nativeFrames = []
        for frame in rgbaFrames:
            composed = _compose_pil_key(
                width,
                height,
                label=label,
                bgColor=bgColor,
                fgColor=fgColor,
                baseRgba=frame,
                ledConfig=ledConfig,
                ledEnabled=ledEnabled,
                ledActive=ledActive,
                ledColor=ledColor,
                fontSize=fontSize,
                fontBold=fontBold,
                fontItalic=fontItalic,
                fontUnderline=fontUnderline,
            )
            nativeFrames.append(PILHelper.to_native_format(deck, composed))
        dursSec = [max(0.03, dur / 1000.0) if dur > 0 else 0.0 for dur in dursMs]
        with _animLock:
            if len(_imageCache) >= MAX_IMAGE_CACHE_ENTRIES:
                # Evict oldest entry (FIFO) while preserving entries actively animating
                activeKeys = {st["cacheKey"] for st in _keyAnimState.values()}
                for oldKey in list(_imageCache.keys()):
                    if oldKey not in activeKeys:
                        _imageCache.pop(oldKey, None)
                        if len(_imageCache) < MAX_IMAGE_CACHE_ENTRIES:
                            break
            _imageCache[cacheKey] = (nativeFrames, dursSec)
        return nativeFrames, dursSec, cacheKey
    except Exception as exc:
        print(f"[xpsd] Failed to load image asset {imagePath}: {exc}", file=sys.stderr)
        return None


def _set_deck_key_image(keyIndex: int, nativeImage: Any) -> None:
    """Thread-safely write a native key image to the Stream Deck hardware."""
    if not deckDevice:
        return
    with deckLock:
        try:
            deckDevice.set_key_image(keyIndex, nativeImage)
        except Exception as exc:
            if not stopEvent.is_set():
                print(f"[xpsd] Hardware key render error on key {keyIndex}: {exc}", file=sys.stderr)


def refresh_entire_deck() -> None:
    """Re-render every physical key on the active Stream Deck page from current state."""
    if not deckDevice:
        return
    from StreamDeck.ImageHelpers import PILHelper

    width, height = get_deck_dimensions(deckDevice)
    with stateLock:
        pageLayout = dict(pagesMap.get(currentPage, {}))
        telemetrySnapshot = dict(datarefCache)
    now = time.monotonic()

    for keyIndex in range(deckDevice.key_count()):
        strKey = str(keyIndex)
        if strKey in pageLayout:
            btn = pageLayout[strKey]
            dataref = btn.get("dataref") or ""
            rawVal = telemetrySnapshot.get(dataref) if dataref else None
            vis = resolve_button_visual(btn, rawVal)

            imgPath = vis["image"]
            if imgPath:
                loaded = _get_native_frames(
                    deckDevice,
                    imagePath=imgPath,
                    width=width,
                    height=height,
                    label=vis["label"],
                    bgColor=vis["bg"],
                    fgColor=vis["fg"],
                    ledConfig=vis["led_config"],
                    ledEnabled=vis["led_enabled"],
                    ledActive=vis["led_active"],
                    ledColor=vis["led_color"],
                    fallbackFps=vis["animation_fps"],
                    fontSize=vis["font_size"],
                    fontBold=vis["font_bold"],
                    fontItalic=vis["font_italic"],
                    fontUnderline=vis["font_underline"],
                )
                if loaded is not None:
                    nativeFrames, dursSec, cacheKey = loaded
                    with _animLock:
                        prev = _keyAnimState.get(keyIndex)
                        if len(nativeFrames) > 1:
                            if prev and prev.get("cacheKey") == cacheKey:
                                frameIdx = prev["frameIdx"] % len(nativeFrames)
                            else:
                                frameIdx = 0
                                _keyAnimState[keyIndex] = {
                                    "cacheKey": cacheKey,
                                    "frameIdx": 0,
                                    "nextAt": now + (dursSec[0] or 0.1),
                                }
                        else:
                            frameIdx = 0
                            _keyAnimState.pop(keyIndex, None)
                    _set_deck_key_image(keyIndex, nativeFrames[frameIdx])
                    continue

            # Fallback / solid-color render
            with _animLock:
                _keyAnimState.pop(keyIndex, None)
            composed = _compose_pil_key(
                width,
                height,
                label=vis["label"],
                bgColor=vis["bg"],
                fgColor=vis["fg"],
                ledConfig=vis["led_config"],
                ledEnabled=vis["led_enabled"],
                ledActive=vis["led_active"],
                ledColor=vis["led_color"],
                fontSize=vis["font_size"],
                fontBold=vis["font_bold"],
                fontItalic=vis["font_italic"],
                fontUnderline=vis["font_underline"],
            )
            _set_deck_key_image(keyIndex, PILHelper.to_native_format(deckDevice, composed))
        else:
            with _animLock:
                _keyAnimState.pop(keyIndex, None)
            blank = Image.new("RGB", (width, height), (0, 0, 0))
            _set_deck_key_image(keyIndex, PILHelper.to_native_format(deckDevice, blank))


# --- Animation Ticker Loop ---
def animation_loop() -> None:
    """Background worker advancing active multi-frame key animations at 50 Hz cadence."""
    while not stopEvent.is_set():
        if deckDevice:
            now = time.monotonic()
            updates: List[Tuple[int, Any]] = []
            with _animLock:
                for keyIndex, animState in list(_keyAnimState.items()):
                    if now < animState["nextAt"]:
                        continue
                    cacheKey = animState["cacheKey"]
                    entry = _imageCache.get(cacheKey)
                    if not entry:
                        continue
                    frames, durs = entry
                    if len(frames) <= 1:
                        continue
                    nextIdx = (animState["frameIdx"] + 1) % len(frames)
                    animState["frameIdx"] = nextIdx
                    animState["nextAt"] = now + (durs[nextIdx] or 0.1)
                    updates.append((keyIndex, frames[nextIdx]))
            for keyIndex, frameImg in updates:
                _set_deck_key_image(keyIndex, frameImg)
        time.sleep(0.02)


# --- Physical Key Event Callbacks ---
def _emit_hotkey(hotkeyStr: str, pressed: bool) -> None:
    """Press or release all Linux `uinput` keys in a hotkey combination.

    Args:
        hotkeyStr: Hotkey definition such as `'KEY_LEFTCTRL+KEY_M'`.
        pressed: True on key press (presses in order), False on release (releases in reverse).
    """
    import uinput

    keys = parse_hotkey(hotkeyStr)
    if not keys or vjoyDevice is None:
        return
    if pressed:
        for keyName in keys:
            if hasattr(uinput, keyName):
                vjoyDevice.emit(getattr(uinput, keyName), 1)
    else:
        for keyName in reversed(keys):
            if hasattr(uinput, keyName):
                vjoyDevice.emit(getattr(uinput, keyName), 0)


def _run_command(cmdStr: str) -> None:
    """Launch a configured shell command or executable detached in a new session.

    Args:
        cmdStr: Command line string configured on a key.
    """
    cleaned = cmdStr.strip()
    if not cleaned:
        return
    try:
        tokens = shlex.split(cleaned)
    except ValueError as exc:
        print(f"[xpsd] Invalid command quoting '{cleaned}': {exc}", file=sys.stderr)
        return
    if not tokens:
        return
    try:
        subprocess.Popen(
            tokens,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        print(f"[xpsd] Failed to execute command '{cleaned}': {exc}", file=sys.stderr)


def _get_xplane_target() -> Tuple[str, int]:
    """Return the `(xpIp, xpPort)` UDP destination configured on the active profile."""
    telemetry = activeProfile.get("telemetry", {})
    xpIp = str(telemetry.get("xp_ip") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        xpPort = int(telemetry.get("xp_port", 49000))
    except (TypeError, ValueError):
        xpPort = 49000
    return xpIp, xpPort


def _send_xplane_udp_payload(payload: bytes) -> None:
    """Transmit a raw UDP packet (`CMND` or `DREF`) to X-Plane's inbound UDP port."""
    global _xpSenderSock
    targetAddr = _get_xplane_target()
    with _xpSenderLock:
        if xpNet is not None:
            try:
                xpNet.sock.sendto(payload, targetAddr)
                return
            except OSError:
                pass
        if _xpSenderSock is None:
            _xpSenderSock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            _xpSenderSock.sendto(payload, targetAddr)
        except OSError as exc:
            print(f"[xpsd] Failed to send UDP packet to {targetAddr}: {exc}", file=sys.stderr)


def _send_xplane_command(commandStr: str) -> None:
    """Send an X-Plane `CMND` UDP packet for `commandStr`."""
    cleaned = commandStr.strip()
    if not cleaned:
        return
    try:
        payload = XPlaneUDP.build_cmnd_packet(cleaned)
    except ValueError as exc:
        print(f"[xpsd] Invalid X-Plane command: {exc}", file=sys.stderr)
        return
    _send_xplane_udp_payload(payload)


def _write_xplane_dataref(datarefStr: str, value: float) -> None:
    """Send a 509-byte X-Plane `DREF` UDP packet writing `value` to `datarefStr`."""
    cleaned = datarefStr.strip()
    if not cleaned:
        return
    try:
        payload = XPlaneUDP.build_dref_packet(cleaned, value)
    except ValueError as exc:
        print(f"[xpsd] Invalid X-Plane dataref write: {exc}", file=sys.stderr)
        return
    _send_xplane_udp_payload(payload)
    with stateLock:
        writtenDrefCache[cleaned] = float(value)


def _stop_key_repeat(key: int) -> None:
    """Cancel any active repeat-while-held loop for physical `key`."""
    with _repeatLock:
        cancelEv = _activeRepeats.pop(key, None)
    if cancelEv is not None:
        cancelEv.set()


def _stop_all_repeats() -> None:
    """Cancel all active repeat-while-held loops (on page switch, live reload, or shutdown)."""
    with _repeatLock:
        events = list(_activeRepeats.values())
        _activeRepeats.clear()
    for cancelEv in events:
        cancelEv.set()


def _start_key_repeat(
    key: int,
    delayMs: int,
    intervalMs: int,
    actionFn: Callable[[], None],
) -> None:
    """Start a background daemon thread repeating `actionFn` while `key` stays held.

    Waits `delayMs` before the first repeat, then invokes `actionFn` every `intervalMs`
    until `_stop_key_repeat(key)` or `stopEvent` cancels it.

    Args:
        key: Physical key index (`0..14`).
        delayMs: Initial hold delay in milliseconds before repeating begins.
        intervalMs: Interval in milliseconds between repeated triggers.
        actionFn: Zero-argument callable invoked on each repeat tick.
    """
    _stop_key_repeat(key)
    cancelEv = threading.Event()
    with _repeatLock:
        _activeRepeats[key] = cancelEv

    delaySec = max(0.0, delayMs / 1000.0)
    intervalSec = max(0.02, intervalMs / 1000.0)

    def repeatWorker() -> None:
        """Sleep for initial delay then invoke `actionFn` periodically until released."""
        if delaySec > 0 and cancelEv.wait(delaySec):
            return
        while not cancelEv.is_set() and not stopEvent.is_set():
            try:
                actionFn()
            except Exception as exc:
                print(f"[xpsd] Repeat action error on key {key}: {exc}", file=sys.stderr)
            if cancelEv.wait(intervalSec):
                break

    threading.Thread(target=repeatWorker, daemon=True).start()


def _pulse_vjoy(vjoyName: str, pulseSec: float = 0.02) -> None:
    """Emit a brief press-and-release pulse on a virtual joystick button for repeat mode."""
    if vjoyName in VJOY_MAP and vjoyDevice is not None:
        vjoyDevice.emit(VJOY_MAP[vjoyName], 1)
        time.sleep(pulseSec)
        vjoyDevice.emit(VJOY_MAP[vjoyName], 0)


def _pulse_hotkey(hotkeyStr: str, pulseSec: float = 0.02) -> None:
    """Emit a brief press-and-release pulse on a keyboard hotkey combination for repeat mode."""
    _emit_hotkey(hotkeyStr, True)
    time.sleep(pulseSec)
    _emit_hotkey(hotkeyStr, False)


def key_change_callback(deck, key: int, state: bool) -> None:
    """Stream Deck HID callback invoked on physical key press (`state=True`) and release (`state=False`).

    Supports optional `action.repeat` (`repeat_delay_ms`, `repeat_interval_ms`) so holding
    a key continuously repeats its command/dataref/button/hotkey until released.

    Args:
        deck: Stream Deck device that fired the event.
        key: Physical key index (`0..14`).
        state: True when pressed, False when released.
    """
    global currentPage
    if not state:
        _stop_key_repeat(key)

    with stateLock:
        pageLayout = pagesMap.get(currentPage, {})
        config = pageLayout.get(str(key))
    if not config:
        return

    mode = config.get("mode", "write_only")
    # Read-only buttons ignore presses
    if mode == "read_only":
        return

    action = config.get("action", {})
    actionType = "nav" if mode == "nav" else action.get("type", "vjoy")
    repeatEnabled = bool(action.get("repeat", False))
    repeatDelayMs = int(action.get("repeat_delay_ms", 300))
    repeatIntervalMs = int(action.get("repeat_interval_ms", 100))

    if actionType == "nav" and state:
        target = action.get("target") or config.get("target")
        switched = False
        with stateLock:
            if target and target in pagesMap:
                currentPage = target
                switched = True
        if switched:
            _stop_all_repeats()
            refresh_entire_deck()
        elif debugMode:
            print(f"[DEBUG] Nav target page not found: {target}")
        return

    if actionType == "xp_command":
        if state:
            xpCmd = action.get("xp_command", "").strip()
            if xpCmd:
                def fireXpCmd() -> None:
                    """Dispatch one X-Plane UDP CMND packet."""
                    if debugMode:
                        print(f"[DEBUG] Sending X-Plane CMND: {xpCmd}")
                    _send_xplane_command(xpCmd)

                fireXpCmd()
                if repeatEnabled:
                    _start_key_repeat(key, repeatDelayMs, repeatIntervalMs, fireXpCmd)
        return

    if actionType == "xp_dataref":
        targetDref = (action.get("xp_dataref") or config.get("dataref") or "").strip()
        if not targetDref:
            return
        drefMode = action.get("dref_mode", "set")
        onVal = float(action.get("dref_value", 1.0))
        offVal = float(action.get("dref_off_value", 0.0))

        if drefMode == "set":
            if state:
                def fireDrefSet() -> None:
                    """Dispatch one X-Plane UDP DREF set write."""
                    if debugMode:
                        print(f"[DEBUG] Writing X-Plane DREF {targetDref} = {onVal}")
                    _write_xplane_dataref(targetDref, onVal)

                fireDrefSet()
                if repeatEnabled:
                    _start_key_repeat(key, repeatDelayMs, repeatIntervalMs, fireDrefSet)
        elif drefMode == "momentary":
            writeVal = onVal if state else offVal
            if debugMode:
                print(f"[DEBUG] Writing X-Plane DREF (momentary) {targetDref} = {writeVal}")
            _write_xplane_dataref(targetDref, writeVal)
        elif drefMode == "toggle":
            if state:
                def fireDrefToggle() -> None:
                    """Toggle the target X-Plane dataref between `onVal` and `offVal`."""
                    with stateLock:
                        curVal = datarefCache.get(targetDref, writtenDrefCache.get(targetDref, offVal))
                    nextVal = offVal if abs(float(curVal) - onVal) < 1e-4 else onVal
                    if debugMode:
                        print(f"[DEBUG] Writing X-Plane DREF (toggle) {targetDref} = {nextVal}")
                    _write_xplane_dataref(targetDref, nextVal)

                fireDrefToggle()
                if repeatEnabled:
                    _start_key_repeat(key, repeatDelayMs, repeatIntervalMs, fireDrefToggle)
        return

    if actionType == "hotkey":
        hotkeyStr = action.get("hotkey", "")
        if repeatEnabled:
            if state:
                def fireHotkeyPulse() -> None:
                    """Pulse the configured keyboard hotkey combination."""
                    if debugMode:
                        print(f"[DEBUG] Pulsing Hotkey {hotkeyStr}")
                    _pulse_hotkey(hotkeyStr)

                fireHotkeyPulse()
                _start_key_repeat(key, repeatDelayMs, repeatIntervalMs, fireHotkeyPulse)
        else:
            if debugMode:
                print(f"[DEBUG] Emitting Hotkey {hotkeyStr} -> {'DOWN' if state else 'UP'}")
            _emit_hotkey(hotkeyStr, bool(state))
        return

    if actionType == "command":
        if state:
            cmdStr = action.get("command", "")
            if cmdStr.strip():
                def fireShellCmd() -> None:
                    """Launch the configured shell command."""
                    if debugMode:
                        print(f"[DEBUG] Executing Command: {cmdStr}")
                    _run_command(cmdStr)

                fireShellCmd()
                if repeatEnabled:
                    _start_key_repeat(key, repeatDelayMs, repeatIntervalMs, fireShellCmd)
        return

    if actionType == "vjoy":
        vjoyName = action.get("vjoy") or config.get("vjoy")
        if vjoyName in VJOY_MAP and vjoyDevice is not None:
            if repeatEnabled:
                if state:
                    def fireVjoyPulse() -> None:
                        """Pulse the configured virtual joystick button."""
                        if debugMode:
                            print(f"[DEBUG] Pulsing Virtual Button {vjoyName}")
                        _pulse_vjoy(vjoyName)

                    fireVjoyPulse()
                    _start_key_repeat(key, repeatDelayMs, repeatIntervalMs, fireVjoyPulse)
            else:
                if debugMode:
                    print(f"[DEBUG] Emitting Virtual Button {vjoyName} -> {'DOWN' if state else 'UP'}")
                vjoyDevice.emit(VJOY_MAP[vjoyName], 1 if state else 0)


# --- Background Telemetry Loop ---
def dataref_listener(localStopEvent: Optional[threading.Event] = None) -> None:
    """Background worker subscribing to X-Plane `RREF` datarefs and refreshing keys on change.

    Args:
        localStopEvent: Per-session stop event set during live config reloads.
    """
    global xpNet

    sessionStop = localStopEvent or telemetryStopEvent
    telemetry = activeProfile.get("telemetry", {})
    if not telemetry.get("enabled", True):
        if debugMode:
            print("[DEBUG] Telemetry disabled for this profile.")
        return

    monitoredRefs = set()
    with stateLock:
        for layout in pagesMap.values():
            for btn in layout.values():
                if btn.get("dataref") and (
                    btn.get("mode") in ("toggle_led", "read_only", "stateful")
                    or btn.get("states")
                    or (isinstance(btn.get("led"), dict) and btn["led"].get("enabled"))
                ):
                    monitoredRefs.add(btn["dataref"])

    if not monitoredRefs:
        if debugMode:
            print("[DEBUG] No datarefs configured in profile; skipping UDP listener.")
        return

    xpIp = telemetry.get("xp_ip", "127.0.0.1")
    xpPort = int(telemetry.get("xp_port", 49000))
    listenPort = int(telemetry.get("listen_port", 49005))
    freq = int(telemetry.get("freq", 10))

    try:
        xpNet = XPlaneUDP(xpIp=xpIp, xpPort=xpPort, listenPort=listenPort)
    except OSError as exc:
        print(f"[xpsd] Telemetry UDP bind error on port {listenPort}: {exc}", file=sys.stderr)
        return

    sortedRefs = sorted(monitoredRefs)
    for index, refString in enumerate(sortedRefs):
        xpNet.request_dataref(refString, index=index, freq=freq)

    receivedAny = False
    lastSubscribeAt = time.monotonic()

    while not stopEvent.is_set() and not sessionStop.is_set():
        if deckDevice and xpNet:
            incomingData = xpNet.read_incoming_data()
            if incomingData:
                receivedAny = True
            changed = False
            with stateLock:
                for refString in monitoredRefs:
                    if refString in incomingData:
                        rawVal = incomingData[refString]
                        if datarefCache.get(refString) != rawVal:
                            datarefCache[refString] = rawVal
                            changed = True
            if changed:
                refresh_entire_deck()

            # Re-send initial subscription every 15s until X-Plane responds (handles sim starting after xpsd)
            if not receivedAny and (time.monotonic() - lastSubscribeAt) >= 15.0:
                for index, refString in enumerate(sortedRefs):
                    xpNet.request_dataref(refString, index=index, freq=freq)
                lastSubscribeAt = time.monotonic()
        time.sleep(0.02)

    if xpNet:
        xpNet.close()
        xpNet = None


def _start_telemetry_thread() -> None:
    """Start a fresh background `dataref_listener` thread for the active profile."""
    global telemetryStopEvent, _netThread
    telemetryStopEvent = threading.Event()
    localStop = telemetryStopEvent
    _netThread = threading.Thread(target=dataref_listener, args=(localStop,), daemon=True)
    _netThread.start()


def _stop_telemetry_thread() -> None:
    """Stop the active `dataref_listener` thread and wait briefly for UDP cleanup."""
    global _netThread
    telemetryStopEvent.set()
    if _netThread is not None and _netThread.is_alive():
        _netThread.join(timeout=1.5)
    _netThread = None


def reload_live_configuration(
    nextConfigFile: Optional[str] = None,
    recoverFromBackup: bool = False,
) -> bool:
    """Hot-reload the active (or a new) profile onto the live Stream Deck without restarting.

    Stops current telemetry subscriptions, loads and validates the target profile,
    refreshes every physical key immediately, restarts telemetry for the new datarefs,
    and updates `.xpsd_bridge.json`. If loading fails, keeps the previous config active.

    Args:
        nextConfigFile: Optional new profile JSON path (defaults to current `configPath`).
        recoverFromBackup: Whether to auto-recover if the target profile is corrupted.

    Returns:
        True when the reload succeeded, False if an error occurred and the previous config was kept.
    """
    targetFile = nextConfigFile or configPath
    try:
        sameFile = Path(targetFile).resolve() == Path(configPath).resolve()
    except OSError:
        sameFile = targetFile == configPath

    _stop_all_repeats()
    _stop_telemetry_thread()
    try:
        load_external_configuration(targetFile, recoverFromBackup=recoverFromBackup, preservePage=sameFile)
    except Exception as exc:
        print(f"[xpsd] Live reload failed for '{targetFile}': {exc} (keeping previous profile)", file=sys.stderr)
        _start_telemetry_thread()
        return False

    refresh_entire_deck()
    _start_telemetry_thread()
    try:
        write_bridge_state(os.getpid(), configPath, statePath=BRIDGE_STATE_PATH)
    except OSError:
        pass
    print(f"[xpsd] Stream Deck updated with '{configPath}' (page: {currentPage}).")
    return True


def _handle_sighup(_signum: int, _frame: Any) -> None:
    """Signal handler for `SIGHUP` requesting a live profile reload on the main thread."""
    reloadEvent.set()


def _handle_sigterm(_signum: int, _frame: Any) -> None:
    """Signal handler for `SIGTERM` triggering a clean hardware and UDP shutdown."""
    stopEvent.set()


def main() -> None:
    """Parse CLI arguments and start either the dataref sync utility or the Stream Deck runtime bridge."""
    global deckDevice, debugMode

    parser = argparse.ArgumentParser(description="XPSD - Stream Deck Virtual Controller & Telemetry Bridge")
    parser.add_argument("--config", type=str, default="layout.json", help="Path to profile JSON layout file")
    parser.add_argument("--debug", action="store_true", help="Enable terminal trace logging")
    parser.add_argument(
        "--recover",
        action="store_true",
        help="Automatically restore the newest valid backup from backups/ if the profile JSON is corrupted",
    )
    parser.add_argument(
        "--sync-datarefs",
        dest="syncDatarefs",
        action="store_true",
        help="Pull all datarefs (and commands) from the X-Plane 12 Web API into datarefs_cache.json and exit",
    )
    parser.add_argument(
        "--api-url",
        dest="apiUrl",
        type=str,
        default="http://127.0.0.1:8086",
        help="Base URL for X-Plane 12 Local Web API (default: http://127.0.0.1:8086)",
    )
    args = parser.parse_args()

    if args.syncDatarefs:
        try:
            catalog, backupPath = sync_xplane_api_catalog(
                baseUrl=args.apiUrl,
                cachePath=DEFAULT_DATAREF_CACHE_PATH,
                backupsDir=DEFAULT_BACKUPS_DIR,
            )
        except Exception as exc:
            print(f"[xpsd] Dataref sync failed: {exc}", file=sys.stderr)
            sys.exit(1)
        backupNote = f" (backup: {backupPath.name})" if backupPath else ""
        print(
            f"Synced {len(catalog['datarefs']):,} datarefs and {len(catalog['commands']):,} commands "
            f"from {catalog['source']} -> {DEFAULT_DATAREF_CACHE_PATH.name}{backupNote}"
        )
        return

    if args.debug:
        debugMode = True
        print("[DEBUG] Diagnostic trace output initialized.")

    try:
        load_external_configuration(args.config, recoverFromBackup=args.recover)
    except ConfigCorruptedError as exc:
        print(f"[xpsd] Error: {exc}", file=sys.stderr)
        if exc.latestBackup is not None:
            print(
                f"[xpsd] A valid backup exists ({exc.latestBackup.name}). "
                "Re-run with --recover to automatically restore it, or use XPSD Studio -> Backups.",
                file=sys.stderr,
            )
        sys.exit(1)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"[xpsd] Error: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        from StreamDeck.DeviceManager import DeviceManager
    except ImportError:
        print(
            "[xpsd] Error: Missing Python dependency 'streamdeck'. Install with: pip install streamdeck",
            file=sys.stderr,
        )
        sys.exit(1)

    streamdecks = DeviceManager().enumerate()
    if not streamdecks:
        print("Hardware Error: Missing active Elgato Stream Deck device interfaces.", file=sys.stderr)
        sys.exit(1)

    deckDevice = streamdecks[0]
    deckDevice.open()
    deckDevice.reset()

    deckDevice.set_key_callback(key_change_callback)
    refresh_entire_deck()

    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _handle_sighup)
    signal.signal(signal.SIGTERM, _handle_sigterm)

    myPid = os.getpid()
    try:
        write_bridge_state(myPid, configPath, statePath=BRIDGE_STATE_PATH)
    except OSError:
        pass
    atexit.register(clear_bridge_state, myPid, BRIDGE_STATE_PATH)

    _start_telemetry_thread()

    animThread = threading.Thread(target=animation_loop, daemon=True)
    animThread.start()

    try:
        while not stopEvent.is_set():
            if reloadEvent.is_set():
                reloadEvent.clear()
                requestedPath = consume_reload_request(BRIDGE_RELOAD_PATH)
                reload_live_configuration(requestedPath, recoverFromBackup=args.recover)
            time.sleep(0.1)
    except KeyboardInterrupt:
        stopEvent.set()
    finally:
        stopEvent.set()
        _stop_all_repeats()
        _stop_telemetry_thread()
        clear_bridge_state(expectedPid=myPid, statePath=BRIDGE_STATE_PATH)
        with _xpSenderLock:
            if _xpSenderSock is not None:
                try:
                    _xpSenderSock.close()
                except OSError:
                    pass
        with deckLock:
            try:
                deckDevice.reset()
                deckDevice.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
