#!/usr/bin/env python3
"""XPSD Studio — Dark Tkinter configuration builder for Elgato Stream Deck (5x3).

Provides a complete visual editor for XPSD flat-file JSON profiles (`xpsd_core.py`
v2 schema) and companion launcher for the CLI hardware bridge (`xpsd.py`):

- Interactive 5x3 Stream Deck emulator (keys `0..14`) with multi-page navigation,
  drag-and-drop key swapping, live binding badges, and animated key playback.
- Interactive X-Plane feedback state simulator (custom dataref values, presets,
  LED indicator bar preview, and simulated press cycling).
- X-Plane 12 Local Web API datarefs & commands browser (`datarefs_cache.json`)
  with offline `DataRefs.txt` / `Commands.txt` import and multi-token search.
- Animated image uploader (`GIF` / `WebP` / `APNG`) and multi-frame PNG-to-GIF
  builder with live rounded-key preview.
- Flat-file backup manager with JSON preview, manual snapshots, and safe restore
  (including corrupted-profile recovery prompts on load).

Usage:
    python3 xpsd_gui.py [--config profiles/c172.json]
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageTk

from xpsd_core import (
    ACTION_LABELS,
    ACTION_TYPES,
    BUTTON_MODES,
    COMMON_HOTKEYS,
    COMMON_XPLANE_COMMANDS,
    COMMON_XPLANE_DATAREFS,
    DATAREF_SCALE_PRESETS,
    DECK_COLS,
    DECK_ROWS,
    DEFAULT_ASSETS_DIR,
    DEFAULT_BACKUPS_DIR,
    DEFAULT_DATAREF_CACHE_PATH,
    DEFAULT_PROFILES_DIR,
    DEFAULT_SETTINGS_PATH,
    DREF_WRITE_MODE_LABELS,
    DREF_WRITE_MODES,
    KEY_COUNT,
    MODE_LABELS,
    PROFILE_CATEGORIES,
    PROJECT_ROOT,
    TK_KEYSYM_TO_UINPUT,
    VJOY_NAMES,
    ConfigCorruptedError,
    build_animated_gif,
    clamp_rgb,
    create_backup,
    create_template_profile,
    default_button,
    discover_profiles,
    extract_dataref_namespaces,
    filter_datarefs,
    find_binding_conflicts,
    find_next_unused_vjoy,
    find_running_bridge,
    format_binding_badge,
    hex_to_rgb,
    import_asset,
    import_datarefs_txt,
    inspect_image,
    list_assets,
    list_backups,
    load_dataref_cache,
    load_image_frames,
    load_profile_with_recovery,
    load_settings,
    normalize_button,
    normalize_state_entry,
    parse_led_match_values,
    parse_scale_expression,
    quarantine_corrupted_file,
    resolve_button_visual,
    resolve_project_path,
    restore_backup,
    restore_json_backup,
    rgb_to_hex,
    sanitize_filename,
    save_profile,
    save_settings,
    signal_bridge_reload,
    sync_xplane_api_catalog,
)

# --- Dark Theme Palette & Constants ---
PALETTE = {
    "bg": "#12141a",
    "panel": "#1a1d24",
    "panel_alt": "#161920",
    "card": "#21252e",
    "input": "#262b36",
    "border": "#303746",
    "bezel": "#0d0f14",
    "bezel_edge": "#272c38",
    "key_empty": "#171a21",
    "key_empty_border": "#2a303d",
    "accent": "#4c9aff",
    "accent_hover": "#6ab0ff",
    "accent_dim": "#24436b",
    "success": "#2ecc71",
    "warning": "#f39c12",
    "danger": "#e74c3c",
    "text": "#e6ebf5",
    "text_dim": "#9aa5b5",
    "text_muted": "#677185",
}

FONT_FAMILY = "DejaVu Sans"
FONT_MONO = "DejaVu Sans Mono"

ANIM_RESIZE_PRESETS = {
    "72 x 72 (Stream Deck Original/MK.2)": (72, 72),
    "96 x 96 (Stream Deck XL / Plus)": (96, 96),
    "144 x 144 (High-Res)": (144, 144),
    "Keep Original Size": None,
}


# --- Drawing & Theme Helpers ---
def rounded_rect_points(x1: float, y1: float, x2: float, y2: float, radius: float = 12) -> List[float]:
    """Compute polygon control points for drawing a smooth rounded rectangle on a Tkinter canvas."""
    clampedRadius = max(0.0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + clampedRadius, y1,
        x2 - clampedRadius, y1,
        x2, y1,
        x2, y1 + clampedRadius,
        x2, y2 - clampedRadius,
        x2, y2,
        x2 - clampedRadius, y2,
        x1 + clampedRadius, y2,
        x1, y2,
        x1, y2 - clampedRadius,
        x1, y1 + clampedRadius,
        x1, y1,
    ]


def draw_rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float = 12,
    **kwargs,
) -> int:
    """Draw a smooth rounded rectangle polygon on `canvas` and return its item ID."""
    return canvas.create_polygon(rounded_rect_points(x1, y1, x2, y2, radius), smooth=True, **kwargs)


def make_rounded_mask(size: Tuple[int, int], radius: int = 12) -> Image.Image:
    """Generate an 8-bit grayscale (`L`) rounded-corner alpha mask for Pillow key composites."""
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], radius=radius, fill=255)
    return mask


def apply_dark_theme(root: tk.Tk) -> ttk.Style:
    """Configure the dark `clam`-based ttk theme and Tk widget palette on `root`."""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    root.configure(bg=PALETTE["bg"])
    root.option_add("*TCombobox*Listbox.background", PALETTE["input"])
    root.option_add("*TCombobox*Listbox.foreground", PALETTE["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", PALETTE["accent_dim"])
    root.option_add("*TCombobox*Listbox.selectForeground", PALETTE["text"])
    root.option_add("*Menu.background", PALETTE["card"])
    root.option_add("*Menu.foreground", PALETTE["text"])
    root.option_add("*Menu.activeBackground", PALETTE["accent_dim"])
    root.option_add("*Menu.activeForeground", PALETTE["text"])
    root.option_add("*Menu.borderWidth", 1)

    style.configure(".", background=PALETTE["panel"], foreground=PALETTE["text"], font=(FONT_FAMILY, 9))
    style.configure("TFrame", background=PALETTE["panel"])
    style.configure("Dark.TFrame", background=PALETTE["bg"])
    style.configure("Card.TFrame", background=PALETTE["card"])
    style.configure("Alt.TFrame", background=PALETTE["panel_alt"])

    style.configure("TLabel", background=PALETTE["panel"], foreground=PALETTE["text"])
    style.configure("Dim.TLabel", background=PALETTE["panel"], foreground=PALETTE["text_dim"])
    style.configure("Muted.TLabel", background=PALETTE["panel"], foreground=PALETTE["text_muted"], font=(FONT_FAMILY, 8))
    style.configure("Card.TLabel", background=PALETTE["card"], foreground=PALETTE["text"])
    style.configure("Heading.TLabel", background=PALETTE["panel"], foreground=PALETTE["text"], font=(FONT_FAMILY, 10, "bold"))
    style.configure("Title.TLabel", background=PALETTE["panel_alt"], foreground=PALETTE["text"], font=(FONT_FAMILY, 11, "bold"))
    style.configure("Warn.TLabel", background=PALETTE["panel"], foreground=PALETTE["warning"], font=(FONT_FAMILY, 8))
    style.configure("Danger.TLabel", background=PALETTE["panel"], foreground=PALETTE["danger"], font=(FONT_FAMILY, 8))
    style.configure("Ok.TLabel", background=PALETTE["panel"], foreground=PALETTE["success"], font=(FONT_FAMILY, 8))

    style.configure(
        "TButton",
        background=PALETTE["card"],
        foreground=PALETTE["text"],
        bordercolor=PALETTE["border"],
        lightcolor=PALETTE["card"],
        darkcolor=PALETTE["card"],
        padding=(8, 4),
        relief="flat",
    )
    style.map(
        "TButton",
        background=[("active", PALETTE["input"]), ("pressed", PALETTE["accent_dim"]), ("disabled", PALETTE["panel"])],
        foreground=[("disabled", PALETTE["text_muted"])],
    )

    style.configure(
        "Toolbar.TButton",
        background=PALETTE["card"],
        foreground=PALETTE["text"],
        bordercolor=PALETTE["border"],
        lightcolor=PALETTE["card"],
        darkcolor=PALETTE["card"],
        padding=(6, 4),
        relief="flat",
    )
    style.map(
        "Toolbar.TButton",
        background=[("active", PALETTE["input"]), ("pressed", PALETTE["accent_dim"]), ("disabled", PALETTE["panel"])],
        foreground=[("disabled", PALETTE["text_muted"])],
    )

    style.configure(
        "Accent.TButton",
        background=PALETTE["accent"],
        foreground="#0d1117",
        bordercolor=PALETTE["accent"],
        font=(FONT_FAMILY, 9, "bold"),
        padding=(10, 4),
    )
    style.map(
        "Accent.TButton",
        background=[("active", PALETTE["accent_hover"]), ("pressed", "#3a84e8")],
    )

    style.configure(
        "Success.TButton",
        background="#1f7a46",
        foreground="#ecfff4",
        bordercolor="#2ecc71",
        font=(FONT_FAMILY, 9, "bold"),
        padding=(10, 4),
    )
    style.map(
        "Success.TButton",
        background=[("active", "#269354"), ("pressed", "#196138")],
    )

    style.configure(
        "Danger.TButton",
        background="#522426",
        foreground="#ffd5d8",
        bordercolor="#7a3236",
        padding=(8, 4),
    )
    style.map("Danger.TButton", background=[("active", "#6e2e31")])

    style.configure(
        "TEntry",
        fieldbackground=PALETTE["input"],
        foreground=PALETTE["text"],
        insertcolor=PALETTE["text"],
        bordercolor=PALETTE["border"],
        lightcolor=PALETTE["input"],
        darkcolor=PALETTE["input"],
        padding=4,
    )
    style.configure(
        "TCombobox",
        fieldbackground=PALETTE["input"],
        background=PALETTE["card"],
        foreground=PALETTE["text"],
        arrowcolor=PALETTE["text_dim"],
        bordercolor=PALETTE["border"],
        padding=3,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", PALETTE["input"])],
        foreground=[("readonly", PALETTE["text"])],
        selectbackground=[("readonly", PALETTE["input"])],
        selectforeground=[("readonly", PALETTE["text"])],
    )

    style.configure(
        "TSpinbox",
        fieldbackground=PALETTE["input"],
        foreground=PALETTE["text"],
        background=PALETTE["card"],
        arrowcolor=PALETTE["text_dim"],
        bordercolor=PALETTE["border"],
        padding=3,
    )

    style.configure(
        "TCheckbutton",
        background=PALETTE["panel"],
        foreground=PALETTE["text"],
        indicatorcolor=PALETTE["input"],
    )
    style.map(
        "TCheckbutton",
        background=[("active", PALETTE["panel"])],
        indicatorcolor=[("selected", PALETTE["accent"])],
    )

    style.configure(
        "TRadiobutton",
        background=PALETTE["panel"],
        foreground=PALETTE["text"],
        indicatorcolor=PALETTE["input"],
    )
    style.map(
        "TRadiobutton",
        background=[("active", PALETTE["panel"])],
        indicatorcolor=[("selected", PALETTE["accent"])],
    )

    style.configure("TLabelframe", background=PALETTE["panel"], bordercolor=PALETTE["border"])
    style.configure("TLabelframe.Label", background=PALETTE["panel"], foreground=PALETTE["accent"], font=(FONT_FAMILY, 9, "bold"))

    style.configure("TNotebook", background=PALETTE["panel"], bordercolor=PALETTE["border"], tabmargins=(0, 0, 0, 0))
    style.configure(
        "TNotebook.Tab",
        background=PALETTE["panel_alt"],
        foreground=PALETTE["text_dim"],
        padding=(10, 6),
        bordercolor=PALETTE["border"],
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", PALETTE["card"]), ("active", PALETTE["input"])],
        foreground=[("selected", PALETTE["text"])],
    )

    style.configure(
        "Treeview",
        background=PALETTE["input"],
        fieldbackground=PALETTE["input"],
        foreground=PALETTE["text"],
        bordercolor=PALETTE["border"],
        rowheight=23,
    )
    style.configure(
        "Treeview.Heading",
        background=PALETTE["card"],
        foreground=PALETTE["text_dim"],
        bordercolor=PALETTE["border"],
        font=(FONT_FAMILY, 8, "bold"),
    )
    style.map(
        "Treeview",
        background=[("selected", PALETTE["accent_dim"])],
        foreground=[("selected", PALETTE["text"])],
    )

    style.configure(
        "Vertical.TScrollbar",
        background=PALETTE["card"],
        troughcolor=PALETTE["panel_alt"],
        bordercolor=PALETTE["border"],
        arrowcolor=PALETTE["text_dim"],
    )
    style.configure(
        "Horizontal.TScale",
        background=PALETTE["panel_alt"],
        troughcolor=PALETTE["input"],
        bordercolor=PALETTE["border"],
    )
    return style


# --- Reusable Custom Widgets ---
class ScrollableFrame(ttk.Frame):
    """Dark vertically scrollable container used for inspector tabs and asset pickers."""

    def __init__(self, parent, bg: str = PALETTE["panel"]):
        """Initialize the scrollable canvas, scrollbar, and inner frame."""
        super().__init__(parent)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self._winId = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vsb.pack(side="right", fill="y")

        self._wheelBound = False
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._winId, width=e.width))
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)
        self.bind("<Destroy>", self._on_destroy)

    def _bind_wheel(self, _event=None) -> None:
        """Enable mouse-wheel scrolling while the pointer is inside this frame."""
        if not self._wheelBound:
            self.canvas.bind_all("<Button-4>", self._on_wheel)
            self.canvas.bind_all("<Button-5>", self._on_wheel)
            self.canvas.bind_all("<MouseWheel>", self._on_wheel)
            self._wheelBound = True

    def _unbind_wheel(self, _event=None) -> None:
        """Disable mouse-wheel bindings when the pointer leaves this frame."""
        if self._wheelBound:
            try:
                self.canvas.unbind_all("<Button-4>")
                self.canvas.unbind_all("<Button-5>")
                self.canvas.unbind_all("<MouseWheel>")
            except tk.TclError:
                pass
            self._wheelBound = False

    def _on_destroy(self, _event=None) -> None:
        """Clean up global wheel bindings when the widget is destroyed."""
        self._unbind_wheel()

    def _on_wheel(self, event) -> None:
        """Scroll the inner canvas vertically in response to Linux or Windows/macOS wheel events."""
        try:
            if not self.canvas.winfo_exists():
                self._unbind_wheel()
                return
            if event.num == 4 or (getattr(event, "delta", 0) > 0):
                self.canvas.yview_scroll(-2, "units")
            elif event.num == 5 or (getattr(event, "delta", 0) < 0):
                self.canvas.yview_scroll(2, "units")
        except tk.TclError:
            self._unbind_wheel()


class AnimatedPreviewCanvas(tk.Canvas):
    """Reusable rounded Stream Deck key preview widget supporting animated image playback."""

    def __init__(self, parent, size: int = 96, **kwargs):
        """Initialize the preview canvas at `size` x `size` pixels."""
        super().__init__(
            parent,
            width=size,
            height=size,
            bg=PALETTE["bezel"],
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            **kwargs,
        )
        self._size = size
        self._frames: List[ImageTk.PhotoImage] = []
        self._durations: List[int] = []
        self._frameIdx = 0
        self._afterId: Optional[str] = None
        self._mask = make_rounded_mask((size - 8, size - 8), radius=max(8, size // 8))
        self.bind("<Destroy>", self._on_destroy)

    def _on_destroy(self, _event=None) -> None:
        """Cancel pending animation timers on widget destruction."""
        self.stop()

    def stop(self) -> None:
        """Stop any scheduled animation timer."""
        if self._afterId is not None:
            try:
                self.after_cancel(self._afterId)
            except tk.TclError:
                pass
            self._afterId = None

    def show_message(self, text: str, bgHex: str = "#1c2029", fgHex: str = PALETTE["text_muted"]) -> None:
        """Display a centered placeholder or error message inside the key bezel."""
        self.stop()
        self._frames = []
        self.delete("all")
        draw_rounded_rect(
            self,
            4,
            4,
            self._size - 4,
            self._size - 4,
            radius=max(8, self._size // 8),
            fill=bgHex,
            outline=PALETTE["border"],
            width=1,
        )
        self.create_text(self._size / 2, self._size / 2, text=text, fill=fgHex, font=(FONT_FAMILY, 8), justify="center")

    def load_path(
        self,
        path: Optional[Path | str],
        fallbackFps: int = 10,
        bgRgb: Tuple[int, int, int] = (28, 32, 41),
    ) -> None:
        """Load and preview a static or animated image from disk."""
        self.stop()
        if not path:
            self.show_message("No\nImage")
            return
        imgPath = Path(path)
        if not imgPath.exists():
            self.show_message("Missing\nAsset", bgHex="#3a1e22", fgHex="#ff9aa2")
            return
        try:
            rgbaFrames, durs = load_image_frames(imgPath, size=(self._size - 8, self._size - 8), fallbackFps=fallbackFps)
        except Exception:
            self.show_message("Load\nError", bgHex="#3a1e22", fgHex="#ff9aa2")
            return
        self.load_pil_frames(rgbaFrames, durs, bgRgb=bgRgb)

    def load_pil_frames(
        self,
        rgbaFrames: List[Image.Image],
        durationsMs: List[int],
        bgRgb: Tuple[int, int, int] = (28, 32, 41),
    ) -> None:
        """Composite a list of Pillow RGBA frames onto `bgRgb` and begin animation playback."""
        self.stop()
        self._frames = []
        self._durations = durationsMs
        innerSize = self._size - 8
        for frame in rgbaFrames:
            base = Image.new("RGBA", (innerSize, innerSize), (*bgRgb, 255))
            resized = frame.convert("RGBA")
            if resized.size != (innerSize, innerSize):
                resized = resized.resize((innerSize, innerSize), Image.Resampling.LANCZOS)
            comp = Image.alpha_composite(base, resized)
            comp.putalpha(self._mask)
            self._frames.append(ImageTk.PhotoImage(comp))
        self._frameIdx = 0
        self._draw_current()

    def _draw_current(self) -> None:
        """Render the current frame and schedule the next frame if animated."""
        self.delete("all")
        if not self._frames:
            return
        draw_rounded_rect(
            self,
            3,
            3,
            self._size - 3,
            self._size - 3,
            radius=max(8, self._size // 8),
            fill=PALETTE["bezel"],
            outline=PALETTE["border"],
            width=1,
        )
        self.create_image(self._size / 2, self._size / 2, image=self._frames[self._frameIdx])
        if len(self._frames) > 1:
            delay = max(35, self._durations[self._frameIdx] or 100)
            self._frameIdx = (self._frameIdx + 1) % len(self._frames)
            self._afterId = self.after(delay, self._draw_current)


class ColorPickerControl(ttk.Frame):
    """Inline color swatch button paired with a `#rrggbb` hex entry field."""

    def __init__(self, parent, label: str, initialRgb: List[int], onChange: Callable[[List[int]], None]):
        """Initialize the labeled swatch and hex entry control."""
        super().__init__(parent)
        self._rgb = clamp_rgb(initialRgb)
        self._onChange = onChange
        ttk.Label(self, text=label, width=9).pack(side="left")
        self.swatch = tk.Button(
            self,
            width=3,
            relief="flat",
            bd=1,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            bg=rgb_to_hex(self._rgb),
            activebackground=rgb_to_hex(self._rgb),
            command=self._pick,
            cursor="hand2",
        )
        self.swatch.pack(side="left", padx=(2, 6))
        self.var = tk.StringVar(value=rgb_to_hex(self._rgb))
        self.entry = ttk.Entry(self, textvariable=self.var, width=9)
        self.entry.pack(side="left")
        self.entry.bind("<Return>", self._apply_hex)
        self.entry.bind("<FocusOut>", self._apply_hex)

    def set_rgb(self, rgb: List[int]) -> None:
        """Update both the color swatch and hex text box without firing `onChange`."""
        self._rgb = clamp_rgb(rgb)
        hexStr = rgb_to_hex(self._rgb)
        self.swatch.configure(bg=hexStr, activebackground=hexStr)
        self.var.set(hexStr)

    def get_rgb(self) -> List[int]:
        """Return a copy of the currently selected `[R, G, B]` list."""
        return list(self._rgb)

    def _pick(self) -> None:
        """Open the system color chooser dialog and apply any chosen color."""
        result = colorchooser.askcolor(color=rgb_to_hex(self._rgb), title="Choose Color", parent=self)
        if result and result[1]:
            self.set_rgb(list(hex_to_rgb(result[1])))
            self._onChange(self.get_rgb())

    def _apply_hex(self, _event=None) -> None:
        """Parse a manually entered hex string and notify listeners if changed."""
        hexStr = self.var.get().strip()
        rgb = list(hex_to_rgb(hexStr, tuple(self._rgb)))
        if rgb != self._rgb:
            self.set_rgb(rgb)
            self._onChange(self.get_rgb())


# --- Modal Dialogs ---
class NewProfileDialog(tk.Toplevel):
    """Modal dialog for creating a new profile from a starter template."""

    def __init__(self, parent):
        """Build and block on the new-profile creation dialog."""
        super().__init__(parent)
        self.title("New Configuration Profile")
        self.configure(bg=PALETTE["panel"])
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: Optional[Dict[str, Any]] = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Create New Profile", style="Heading.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        ttk.Label(body, text="Profile Name:").grid(row=1, column=0, sticky="w", pady=4)
        self.nameVar = tk.StringVar(value="My Game Profile")
        nameEnt = ttk.Entry(body, textvariable=self.nameVar, width=28)
        nameEnt.grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))
        nameEnt.bind("<KeyRelease>", self._sync_filename)

        ttk.Label(body, text="Filename:").grid(row=2, column=0, sticky="w", pady=4)
        self.fileVar = tk.StringVar(value="my_game_profile.json")
        ttk.Entry(body, textvariable=self.fileVar, width=28).grid(row=2, column=1, sticky="ew", pady=4, padx=(8, 0))

        ttk.Label(body, text="Category:").grid(row=3, column=0, sticky="w", pady=4)
        self.catVar = tk.StringVar(value="Game")
        ttk.Combobox(body, textvariable=self.catVar, values=PROFILE_CATEGORIES, state="readonly", width=26).grid(
            row=3, column=1, sticky="ew", pady=4, padx=(8, 0)
        )

        ttk.Label(body, text="Starter Template:").grid(row=4, column=0, sticky="nw", pady=6)
        self.tplVar = tk.StringVar(value="game")
        tplFrame = ttk.Frame(body)
        tplFrame.grid(row=4, column=1, sticky="w", padx=(8, 0), pady=4)
        for text, val in [
            ("X-Plane Aircraft (datarefs + AP + trim)", "xplane"),
            ("Generic Game (vJoy + hotkeys)", "game"),
            ("Desktop / Media Tools (hotkeys + cmds)", "desktop"),
            ("Blank 5x3 Layout", "blank"),
        ]:
            ttk.Radiobutton(tplFrame, text=text, variable=self.tplVar, value=val, command=self._on_tpl).pack(anchor="w", pady=1)

        btns = ttk.Frame(body)
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="Create Profile", style="Accent.TButton", command=self._create).pack(side="left")

        nameEnt.focus_set()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.wait_window(self)

    def _sync_filename(self, _event=None) -> None:
        """Auto-derive a sanitized `.json` filename from the typed profile name."""
        stem = sanitize_filename(self.nameVar.get().lower(), "profile")
        self.fileVar.set(f"{stem}.json")

    def _on_tpl(self) -> None:
        """Keep the category dropdown aligned with the selected starter template."""
        tpl = self.tplVar.get()
        if tpl == "xplane":
            self.catVar.set("X-Plane")
        elif tpl == "desktop":
            self.catVar.set("Desktop Tool")
        elif tpl == "game":
            self.catVar.set("Game")

    def _create(self) -> None:
        """Validate form values, populate `self.result`, and close the dialog."""
        name = self.nameVar.get().strip() or "Untitled Profile"
        fname = self.fileVar.get().strip() or f"{sanitize_filename(name.lower())}.json"
        if not fname.lower().endswith(".json"):
            fname += ".json"
        self.result = {
            "name": name,
            "filename": sanitize_filename(Path(fname).stem, "profile") + ".json",
            "category": self.catVar.get(),
            "template": self.tplVar.get(),
        }
        self.destroy()


class SettingsDialog(tk.Toplevel):
    """Modal dialog for editing default X-Plane network ports and backup retention settings."""

    def __init__(self, parent, settings: Dict[str, Any]):
        """Build and block on the studio settings dialog."""
        super().__init__(parent)
        self.title("XPSD Settings")
        self.configure(bg=PALETTE["panel"])
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: Optional[Dict[str, Any]] = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Default Network & Backup Settings", style="Heading.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        fields = [
            ("X-Plane IP:", "xp_ip", str(settings.get("xp_ip", "127.0.0.1"))),
            ("X-Plane Inbound Port:", "xp_port", str(settings.get("xp_port", 49000))),
            ("XPSD Listen Port:", "listen_port", str(settings.get("listen_port", 49005))),
            ("X-Plane Web API Port:", "xp_api_port", str(settings.get("xp_api_port", 8086))),
            ("Telemetry Freq (Hz):", "telemetry_freq", str(settings.get("telemetry_freq", 10))),
            ("Backups Directory:", "backups_dir", str(settings.get("backups_dir", "backups"))),
            ("Max Backups per File:", "max_backups", str(settings.get("max_backups", 25))),
        ]
        self.vars: Dict[str, tk.StringVar] = {}
        for idx, (lbl, key, val) in enumerate(fields, start=1):
            ttk.Label(body, text=lbl).grid(row=idx, column=0, sticky="w", pady=4)
            strVar = tk.StringVar(value=val)
            self.vars[key] = strVar
            ttk.Entry(body, textvariable=strVar, width=26).grid(row=idx, column=1, sticky="ew", pady=4, padx=(10, 0))

        ttk.Label(body, text="Settings are stored in settings.json (with backups).", style="Muted.TLabel").grid(
            row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=(8, 0)
        )

        btns = ttk.Frame(body)
        btns.grid(row=len(fields) + 2, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="Save Settings", style="Accent.TButton", command=self._save).pack(side="left")
        self.bind("<Escape>", lambda _e: self.destroy())
        self.wait_window(self)

    def _save(self) -> None:
        """Validate integer bounds/ports, store result dictionary, and close."""
        try:
            xpPort = int(self.vars["xp_port"].get())
            listenPort = int(self.vars["listen_port"].get())
            xpApiPort = int(self.vars["xp_api_port"].get())
            freq = max(1, min(60, int(self.vars["telemetry_freq"].get())))
            maxB = max(1, min(500, int(self.vars["max_backups"].get())))
        except ValueError:
            messagebox.showerror("Invalid Value", "Ports, frequency, and max backups must be integers.", parent=self)
            return
        for portLabel, portVal in (("X-Plane Inbound Port", xpPort), ("XPSD Listen Port", listenPort), ("X-Plane Web API Port", xpApiPort)):
            if not (1 <= portVal <= 65535):
                messagebox.showerror("Invalid Port", f"{portLabel} must be between 1 and 65535.", parent=self)
                return
        self.result = {
            "xp_ip": self.vars["xp_ip"].get().strip() or "127.0.0.1",
            "xp_port": xpPort,
            "listen_port": listenPort,
            "xp_api_port": xpApiPort,
            "telemetry_freq": freq,
            "backups_dir": self.vars["backups_dir"].get().strip() or "backups",
            "max_backups": maxB,
        }
        self.destroy()


class AssetPickerDialog(tk.Toplevel):
    """Dark thumbnail grid dialog for choosing an existing image asset from `assets/`."""

    def __init__(self, parent, assetsDir: Path = DEFAULT_ASSETS_DIR):
        """Build and display the thumbnail asset picker."""
        super().__init__(parent)
        self.title("Choose Asset from Library")
        self.configure(bg=PALETTE["panel"])
        self.geometry("620x460")
        self.transient(parent)
        self.grab_set()
        self.selectedPath: Optional[str] = None
        self._thumbs: List[ImageTk.PhotoImage] = []

        hdr = ttk.Frame(self, padding=(12, 10))
        hdr.pack(fill="x")
        ttk.Label(hdr, text=f"Assets Library ({assetsDir.name}/)", style="Heading.TLabel").pack(side="left")
        ttk.Button(hdr, text="Cancel", command=self.destroy).pack(side="right")

        scrollFrame = ScrollableFrame(self, bg=PALETTE["bg"])
        scrollFrame.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        assets = list_assets(assetsDir)
        if not assets:
            ttk.Label(
                scrollFrame.inner,
                text="No image assets found yet. Use 'Anim Uploader' or Browse to add images.",
                style="Dim.TLabel",
            ).pack(pady=40)
        else:
            cols = 4
            for idx, assetPath in enumerate(assets):
                row, col = divmod(idx, cols)
                card = tk.Frame(
                    scrollFrame.inner,
                    bg=PALETTE["card"],
                    highlightbackground=PALETTE["border"],
                    highlightthickness=1,
                    padx=6,
                    pady=6,
                )
                card.grid(row=row, column=col, padx=6, pady=6, sticky="nsew")
                scrollFrame.inner.columnconfigure(col, weight=1)
                badge = ""
                try:
                    info = inspect_image(assetPath)
                    badge = f"{info['format']} · {info['n_frames']}f" if info["is_animated"] else f"{info['width']}x{info['height']}"
                    frames, _ = load_image_frames(assetPath, size=(72, 72))
                    photo = ImageTk.PhotoImage(frames[0])
                    self._thumbs.append(photo)
                    imgLbl = tk.Label(card, image=photo, bg=PALETTE["bezel"], cursor="hand2")
                except Exception:
                    imgLbl = tk.Label(card, text="ERR", bg=PALETTE["bezel"], fg=PALETTE["danger"], width=10, height=4, cursor="hand2")
                imgLbl.pack()
                imgLbl.bind("<Button-1>", lambda _e, ap=assetPath: self._pick(ap))

                nameLbl = tk.Label(card, text=assetPath.name, bg=PALETTE["card"], fg=PALETTE["text"], font=(FONT_FAMILY, 8), wraplength=118)
                nameLbl.pack(pady=(4, 0))
                if badge:
                    tk.Label(
                        card,
                        text=badge,
                        bg=PALETTE["card"],
                        fg=PALETTE["accent"] if "f" in badge else PALETTE["text_muted"],
                        font=(FONT_FAMILY, 7),
                    ).pack()
                ttk.Button(card, text="Select", command=lambda ap=assetPath: self._pick(ap)).pack(fill="x", pady=(4, 0))

        self.bind("<Escape>", lambda _e: self.destroy())
        self.wait_window(self)

    def _pick(self, path: Path) -> None:
        """Record the selected asset as a portable relative path and close."""
        try:
            self.selectedPath = path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
        except ValueError:
            self.selectedPath = str(path)
        self.destroy()


class BackupManagerDialog(tk.Toplevel):
    """Flat-file backup browser, JSON inspector, manual backup trigger, and safe restore tool."""

    def __init__(
        self,
        parent,
        currentPath: Optional[Path],
        backupsDir: Path,
        maxBackups: int,
        onRestore: Callable[[Path, Dict[str, Any]], None],
        onNonProfileRestore: Optional[Callable[[str, Path], None]] = None,
    ):
        """Build the backup manager dialog for profiles, settings, and dataref caches."""
        super().__init__(parent)
        self.title("Flat-File Backups Manager")
        self.configure(bg=PALETTE["panel"])
        self.geometry("780x500")
        self.transient(parent)
        self.grab_set()

        self.currentPath = currentPath
        self.backupsDir = backupsDir
        self.maxBackups = maxBackups
        self.onRestore = onRestore
        self.onNonProfileRestore = onNonProfileRestore
        self._records: List[Dict[str, Any]] = []

        top = ttk.Frame(self, padding=12)
        top.pack(fill="x")
        ttk.Label(top, text="Configuration Backups", style="Heading.TLabel").pack(side="left")
        self.filterVar = tk.BooleanVar(value=bool(currentPath))
        ttk.Checkbutton(top, text="Current profile only", variable=self.filterVar, command=self._refresh).pack(side="left", padx=(16, 0))
        ttk.Button(top, text="Backup Current Now", command=self._manual_backup).pack(side="right", padx=(6, 0))
        ttk.Button(top, text="Open Folder", command=self._open_folder).pack(side="right")

        pane = ttk.PanedWindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        left = ttk.Frame(pane)
        pane.add(left, weight=3)
        cols = ("timestamp", "stem", "reason", "size")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("timestamp", text="Timestamp")
        self.tree.heading("stem", text="File")
        self.tree.heading("reason", text="Reason")
        self.tree.heading("size", text="Size")
        self.tree.column("timestamp", width=145)
        self.tree.column("stem", width=115)
        self.tree.column("reason", width=85)
        self.tree.column("size", width=65, anchor="e")
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        right = ttk.Frame(pane)
        pane.add(right, weight=2)
        ttk.Label(right, text="Backup JSON Preview", style="Dim.TLabel").pack(anchor="w", pady=(0, 4))
        self.preview = tk.Text(
            right,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            relief="flat",
            bd=4,
            font=(FONT_MONO, 8),
            wrap="none",
        )
        self.preview.pack(fill="both", expand=True)

        bottom = ttk.Frame(self, padding=(12, 6, 12, 12))
        bottom.pack(fill="x")
        self.infoLbl = ttk.Label(bottom, text=f"Folder: {backupsDir}", style="Muted.TLabel")
        self.infoLbl.pack(side="left")
        ttk.Button(bottom, text="Close", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bottom, text="Delete Backup", style="Danger.TButton", command=self._delete_selected).pack(side="right", padx=(6, 0))
        ttk.Button(bottom, text="Restore Selected", style="Accent.TButton", command=self._restore_selected).pack(side="right")

        self._refresh()
        self.bind("<Escape>", lambda _e: self.destroy())

    def _refresh(self) -> None:
        """Reload the backup table from disk honoring the current-profile filter."""
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        target = self.currentPath if (self.filterVar.get() and self.currentPath) else None
        self._records = list_backups(targetPath=target, backupsDir=self.backupsDir)
        for idx, rec in enumerate(self._records):
            sizeKb = f"{rec['size'] / 1024:.1f} KB"
            self.tree.insert("", "end", iid=str(idx), values=(rec["timestamp"], rec["stem"], rec["reason"], sizeKb))
        self.preview.delete("1.0", "end")
        self.infoLbl.configure(text=f"{len(self._records)} backup(s) · Folder: {self.backupsDir}")

    def _selected_record(self) -> Optional[Dict[str, Any]]:
        """Return the metadata dict for the currently highlighted tree row, if any."""
        sel = self.tree.selection()
        if not sel:
            return None
        idx = int(sel[0])
        return self._records[idx] if 0 <= idx < len(self._records) else None

    def _on_select(self, _event=None) -> None:
        """Display the raw text of the selected backup in the preview pane."""
        rec = self._selected_record()
        self.preview.delete("1.0", "end")
        if not rec:
            return
        try:
            text = rec["path"].read_text(encoding="utf-8", errors="replace")
            self.preview.insert("1.0", text)
        except Exception as exc:
            self.preview.insert("1.0", f"Error reading backup: {exc}")

    def _manual_backup(self) -> None:
        """Take an on-demand backup of the currently open profile."""
        if not self.currentPath or not self.currentPath.exists():
            messagebox.showinfo("No Saved File", "Save the profile to disk first before creating a manual backup.", parent=self)
            return
        backupPath = create_backup(self.currentPath, backupsDir=self.backupsDir, maxBackups=self.maxBackups, reason="manual")
        self._refresh()
        if backupPath:
            self.infoLbl.configure(text=f"Created backup: {backupPath.name}")

    def _resolve_restore_target(self, rec: Dict[str, Any]) -> Tuple[str, Path]:
        """Determine the kind (`profile`, `settings`, `datarefs`) and destination path for a backup."""
        stem = rec["stem"]
        reason = rec.get("reason", "")
        if stem == DEFAULT_SETTINGS_PATH.stem or reason == "settings":
            return "settings", DEFAULT_SETTINGS_PATH
        if stem == DEFAULT_DATAREF_CACHE_PATH.stem or reason == "datarefs":
            return "datarefs", DEFAULT_DATAREF_CACHE_PATH
        if self.currentPath and stem == self.currentPath.stem:
            return "profile", self.currentPath
        if stem == "layout":
            return "profile", PROJECT_ROOT / "layout.json"
        return "profile", DEFAULT_PROFILES_DIR / f"{stem}.json"

    def _restore_selected(self) -> None:
        """Validate and atomically restore the selected backup after confirmation."""
        rec = self._selected_record()
        if not rec:
            messagebox.showinfo("Select Backup", "Choose a backup from the list first.", parent=self)
            return
        kind, dest = self._resolve_restore_target(rec)
        if not messagebox.askyesno(
            "Restore Backup",
            f"Restore '{rec['name']}' to:\n{dest}\n\nA 'pre_restore' safety backup of the current file will be created first.",
            parent=self,
        ):
            return
        try:
            if kind == "profile":
                profile, _ = restore_backup(rec["path"], dest, backupsDir=self.backupsDir, maxBackups=self.maxBackups)
                self.onRestore(dest, profile)
            else:
                restore_json_backup(rec["path"], dest, backupsDir=self.backupsDir, maxBackups=self.maxBackups)
                if self.onNonProfileRestore:
                    self.onNonProfileRestore(kind, dest)
        except Exception as exc:
            messagebox.showerror("Restore Failed", str(exc), parent=self)
            return
        self.destroy()

    def _delete_selected(self) -> None:
        """Permanently delete the selected backup snapshot after confirmation."""
        rec = self._selected_record()
        if not rec:
            return
        if not messagebox.askyesno("Delete Backup", f"Permanently delete backup '{rec['name']}'?", parent=self):
            return
        try:
            rec["path"].unlink()
        except OSError as exc:
            messagebox.showerror("Delete Failed", str(exc), parent=self)
            return
        self._refresh()

    def _open_folder(self) -> None:
        """Open the backups directory in the desktop file manager via `xdg-open`."""
        self.backupsDir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(["xdg-open", str(self.backupsDir)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            messagebox.showinfo("Backups Folder", str(self.backupsDir), parent=self)


class DatarefBrowserDialog(tk.Toplevel):
    """Searchable X-Plane Dataref & Command browser backed by the X-Plane 12 Web API
    and offline `DataRefs.txt` import, cached locally in `datarefs_cache.json`.
    """

    MAX_DISPLAY_ROWS = 500

    def __init__(
        self,
        parent,
        catalog: Dict[str, Any],
        xpIp: str = "127.0.0.1",
        xpApiPort: int = 8086,
        backupsDir: Path = DEFAULT_BACKUPS_DIR,
        initialQuery: str = "",
        browserMode: str = "dataref",
        writableOnly: bool = False,
        onSelect: Optional[Callable[[str], None]] = None,
        onCatalogUpdated: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        """Build the dataref and command browser window.

        Args:
            parent: Parent Tk widget.
            catalog: Loaded dataref/command catalog dictionary.
            xpIp: X-Plane host IP for live Web API syncing.
            xpApiPort: X-Plane Local Web API port (default `8086`).
            backupsDir: Backup directory used when updating `datarefs_cache.json`.
            initialQuery: Optional pre-filled search string.
            browserMode: Initial tab/selection mode (`"dataref"` or `"command"`).
            writableOnly: When True, pre-checks the `Writable only` dataref filter.
            onSelect: Optional callback invoked with the chosen dataref or command name.
            onCatalogUpdated: Optional callback invoked when the catalog is synced/imported.
        """
        super().__init__(parent)
        self.title("X-Plane Datarefs & Commands Browser")
        self.configure(bg=PALETTE["panel"])
        self.geometry("920x620")
        self.minsize(720, 460)
        self.transient(parent)
        self.grab_set()

        self.catalog = catalog
        self.backupsDir = backupsDir
        self.browserMode = browserMode if browserMode in ("dataref", "command") else "dataref"
        self.onSelect = onSelect
        self.onCatalogUpdated = onCatalogUpdated
        self.selectedDataref: Optional[str] = None
        self._filteredRefs: List[Dict[str, Any]] = []
        self._filteredCmds: List[Dict[str, Any]] = []
        self._filterAfter: Optional[str] = None
        self._syncing = False

        # --- Top API Sync Bar ---
        syncCard = tk.Frame(self, bg=PALETTE["panel_alt"], highlightbackground=PALETTE["border"], highlightthickness=1)
        syncCard.pack(fill="x", padx=10, pady=(10, 6))
        syncIn = ttk.Frame(syncCard, style="Alt.TFrame", padding=(10, 8))
        syncIn.pack(fill="x")

        ttk.Label(syncIn, text="X-Plane Web API:", style="Title.TLabel").pack(side="left", padx=(0, 8))
        self.apiUrlVar = tk.StringVar(value=f"http://{xpIp}:{xpApiPort}")
        ttk.Entry(syncIn, textvariable=self.apiUrlVar, width=28).pack(side="left", padx=(0, 8))

        self.syncBtn = ttk.Button(syncIn, text="Sync from X-Plane API", style="Accent.TButton", command=self._start_api_sync)
        self.syncBtn.pack(side="left", padx=(0, 6))

        ttk.Button(syncIn, text="Import DataRefs.txt...", command=self._import_txt).pack(side="left")

        self.sourceLbl = ttk.Label(syncCard, text="", style="Muted.TLabel")
        self.sourceLbl.pack(anchor="w", padx=10, pady=(0, 6))

        # --- Notebook: Datarefs | Commands ---
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(0, 6))

        self.tabRefs = ttk.Frame(self.nb, padding=8)
        self.nb.add(self.tabRefs, text="  Datarefs  ")
        self._build_refs_tab(self.tabRefs, initialQuery if self.browserMode == "dataref" else "", writableOnly=writableOnly)

        self.tabCmds = ttk.Frame(self.nb, padding=8)
        self.nb.add(self.tabCmds, text="  Commands  ")
        self._build_cmds_tab(self.tabCmds, initialQuery if self.browserMode == "command" else "")
        self.nb.bind("<<NotebookTabChanged>>", self._on_tab_change)

        # --- Bottom Action & Details Bar ---
        bottom = ttk.Frame(self, padding=(10, 2, 10, 10))
        bottom.pack(fill="x")

        self.detailVar = tk.StringVar(value="Select an entry to view details. Double-click to assign.")
        detailEnt = ttk.Entry(bottom, textvariable=self.detailVar, state="readonly")
        detailEnt.pack(fill="x", pady=(0, 6))

        btnRow = ttk.Frame(bottom)
        btnRow.pack(fill="x")
        self.statusLbl = ttk.Label(btnRow, text="", style="Muted.TLabel")
        self.statusLbl.pack(side="left")

        ttk.Button(btnRow, text="Close", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btnRow, text="Copy Name", command=self._copy_selected_name).pack(side="right", padx=(6, 0))
        self.selectBtn = ttk.Button(btnRow, text="Select Dataref", style="Accent.TButton", command=self._confirm_select)
        self.selectBtn.pack(side="right")

        self._refresh_catalog_views()
        if self.browserMode == "command":
            self.nb.select(self.tabCmds)
            self.cmdSearchEntry.focus_set()
        else:
            self.searchEntry.focus_set()
        self._update_select_button_label()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Destroy>", self._on_destroy)

    def _on_destroy(self, _event=None) -> None:
        """Cancel pending debounced filter timers on dialog close."""
        if self._filterAfter is not None:
            try:
                self.after_cancel(self._filterAfter)
            except tk.TclError:
                pass
            self._filterAfter = None

    def _build_refs_tab(self, parent, initialQuery: str, writableOnly: bool = False) -> None:
        """Build the Datarefs search, filter bar, and results table."""
        filterRow = ttk.Frame(parent)
        filterRow.pack(fill="x", pady=(0, 6))

        ttk.Label(filterRow, text="Search:").pack(side="left")
        self.searchVar = tk.StringVar(value=initialQuery)
        self.searchEntry = ttk.Entry(filterRow, textvariable=self.searchVar)
        self.searchEntry.pack(side="left", fill="x", expand=True, padx=(6, 10))
        self.searchEntry.bind("<KeyRelease>", self._schedule_filter)

        ttk.Label(filterRow, text="Namespace:").pack(side="left")
        self.nsVar = tk.StringVar(value="All")
        self.nsCombo = ttk.Combobox(filterRow, textvariable=self.nsVar, state="readonly", width=18)
        self.nsCombo.pack(side="left", padx=(6, 10))
        self.nsCombo.bind("<<ComboboxSelected>>", lambda _e: self._apply_ref_filter())

        ttk.Label(filterRow, text="Type:").pack(side="left")
        self.typeVar = tk.StringVar(value="All")
        self.typeCombo = ttk.Combobox(
            filterRow,
            textvariable=self.typeVar,
            values=["All", "int", "float", "double", "int_array", "float_array", "data"],
            state="readonly",
            width=11,
        )
        self.typeCombo.pack(side="left", padx=(6, 10))
        self.typeCombo.bind("<<ComboboxSelected>>", lambda _e: self._apply_ref_filter())

        self.writableVar = tk.BooleanVar(value=writableOnly)
        ttk.Checkbutton(filterRow, text="Writable only", variable=self.writableVar, command=self._apply_ref_filter).pack(side="left")

        treeWrap = ttk.Frame(parent)
        treeWrap.pack(fill="both", expand=True)

        cols = ("name", "type", "writable", "desc")
        self.refTree = ttk.Treeview(treeWrap, columns=cols, show="headings", selectmode="browse")
        self.refTree.heading("name", text="Dataref Name")
        self.refTree.heading("type", text="Type")
        self.refTree.heading("writable", text="Writable")
        self.refTree.heading("desc", text="Description / Units")
        self.refTree.column("name", width=370)
        self.refTree.column("type", width=85, anchor="center")
        self.refTree.column("writable", width=68, anchor="center")
        self.refTree.column("desc", width=310)
        vsb = ttk.Scrollbar(treeWrap, orient="vertical", command=self.refTree.yview)
        self.refTree.configure(yscrollcommand=vsb.set)
        self.refTree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.refTree.bind("<<TreeviewSelect>>", self._on_ref_select)
        self.refTree.bind("<Double-1>", lambda _e: self._confirm_select())

    def _build_cmds_tab(self, parent, initialQuery: str = "") -> None:
        """Build the Commands search bar and results table."""
        filterRow = ttk.Frame(parent)
        filterRow.pack(fill="x", pady=(0, 6))
        ttk.Label(filterRow, text="Search Commands:").pack(side="left")
        self.cmdSearchVar = tk.StringVar(value=initialQuery)
        self.cmdSearchEntry = ttk.Entry(filterRow, textvariable=self.cmdSearchVar)
        self.cmdSearchEntry.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.cmdSearchEntry.bind("<KeyRelease>", self._schedule_filter)

        treeWrap = ttk.Frame(parent)
        treeWrap.pack(fill="both", expand=True)
        cols = ("name", "desc")
        self.cmdTree = ttk.Treeview(treeWrap, columns=cols, show="headings", selectmode="browse")
        self.cmdTree.heading("name", text="Command Name")
        self.cmdTree.heading("desc", text="Description")
        self.cmdTree.column("name", width=420)
        self.cmdTree.column("desc", width=420)
        vsb = ttk.Scrollbar(treeWrap, orient="vertical", command=self.cmdTree.yview)
        self.cmdTree.configure(yscrollcommand=vsb.set)
        self.cmdTree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.cmdTree.bind("<<TreeviewSelect>>", self._on_cmd_select)
        self.cmdTree.bind("<Double-1>", lambda _e: self._confirm_select())

    def _on_tab_change(self, _event=None) -> None:
        """Update the primary confirm button label when switching between Datarefs and Commands tabs."""
        self._update_select_button_label()

    def _update_select_button_label(self) -> None:
        """Set the accent button label to reflect the active tab and assignment mode."""
        if not hasattr(self, "selectBtn"):
            return
        if self.nb.index("current") == 1:
            self.selectBtn.configure(text="Select Command" if self.browserMode == "command" else "Copy Command")
        else:
            self.selectBtn.configure(text="Select Dataref" if self.browserMode == "dataref" else "Copy Dataref")

    def _refresh_catalog_views(self) -> None:
        """Update tab counts, namespace choices, source metadata, and filtered tables."""
        refs = self.catalog.get("datarefs", [])
        cmds = self.catalog.get("commands", [])
        self.nb.tab(self.tabRefs, text=f"  Datarefs ({len(refs):,})  ")
        self.nb.tab(self.tabCmds, text=f"  Commands ({len(cmds):,})  ")

        nsValues = extract_dataref_namespaces(refs)
        self.nsCombo["values"] = nsValues
        if self.nsVar.get() not in nsValues:
            self.nsVar.set("All")

        updated = self.catalog.get("updated_at") or "not synced yet"
        source = self.catalog.get("source") or "built-in defaults"
        self.sourceLbl.configure(text=f"Cached: {len(refs):,} datarefs · {len(cmds):,} commands  |  Source: {source}  |  Updated: {updated}")

        self._apply_ref_filter()
        self._apply_cmd_filter()

    def _schedule_filter(self, _event=None) -> None:
        """Debounce search-box edits by 80 ms before re-filtering the catalog tables."""
        if self._filterAfter is not None:
            try:
                self.after_cancel(self._filterAfter)
            except tk.TclError:
                pass
        self._filterAfter = self.after(80, self._run_filters)

    def _run_filters(self) -> None:
        """Execute both dataref and command filters after the debounce timer fires."""
        self._filterAfter = None
        self._apply_ref_filter()
        self._apply_cmd_filter()

    def _apply_ref_filter(self) -> None:
        """Filter dataref entries and populate the dataref Treeview (capped at `MAX_DISPLAY_ROWS`)."""
        for iid in self.refTree.get_children():
            self.refTree.delete(iid)
        refs = self.catalog.get("datarefs", [])
        self._filteredRefs = filter_datarefs(
            refs,
            query=self.searchVar.get(),
            namespace=self.nsVar.get(),
            valueType=self.typeVar.get(),
            writableOnly=self.writableVar.get(),
        )
        shown = self._filteredRefs[: self.MAX_DISPLAY_ROWS]
        for idx, entry in enumerate(shown):
            writableStr = "Yes" if entry.get("writable") is True else ("No" if entry.get("writable") is False else "-")
            desc = entry.get("description", "")
            units = entry.get("units", "")
            if units and desc:
                desc = f"[{units}] {desc}"
            elif units:
                desc = f"[{units}]"
            self.refTree.insert("", "end", iid=str(idx), values=(entry["name"], entry.get("value_type", ""), writableStr, desc))

        totalMatch = len(self._filteredRefs)
        if totalMatch > self.MAX_DISPLAY_ROWS:
            self.statusLbl.configure(text=f"Showing first {self.MAX_DISPLAY_ROWS:,} of {totalMatch:,} matching datarefs — type to narrow search.")
        else:
            self.statusLbl.configure(text=f"{totalMatch:,} matching dataref(s).")

    def _apply_cmd_filter(self) -> None:
        """Filter cached X-Plane commands by multi-token search and populate the Commands Treeview."""
        for iid in self.cmdTree.get_children():
            self.cmdTree.delete(iid)
        tokens = [tok.lower() for tok in self.cmdSearchVar.get().strip().split() if tok.strip()]
        cmds = self.catalog.get("commands", [])
        matched = []
        for cmd in cmds:
            if tokens:
                haystack = f"{cmd['name']} {cmd.get('description', '')}".lower()
                if not all(tok in haystack for tok in tokens):
                    continue
            matched.append(cmd)
        self._filteredCmds = matched
        for idx, entry in enumerate(matched[: self.MAX_DISPLAY_ROWS]):
            self.cmdTree.insert("", "end", iid=str(idx), values=(entry["name"], entry.get("description", "")))

    def _on_ref_select(self, _event=None) -> None:
        """Display full details of the selected dataref in the bottom read-only entry."""
        sel = self.refTree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._filteredRefs):
            entry = self._filteredRefs[idx]
            meta = " · ".join(
                x for x in (entry.get("value_type", ""), f"[{entry['units']}]" if entry.get("units") else "", entry.get("description", "")) if x
            )
            self.detailVar.set(f"{entry['name']}" + (f"   —   {meta}" if meta else ""))

    def _on_cmd_select(self, _event=None) -> None:
        """Display full details of the selected command in the bottom read-only entry."""
        sel = self.cmdTree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._filteredCmds):
            entry = self._filteredCmds[idx]
            desc = entry.get("description", "")
            self.detailVar.set(f"{entry['name']}" + (f"   —   {desc}" if desc else ""))

    def _start_api_sync(self) -> None:
        """Launch a background thread to pull datarefs & commands from the X-Plane 12 Web API."""
        if self._syncing:
            return
        url = self.apiUrlVar.get().strip()
        if not url:
            messagebox.showwarning("Missing URL", "Enter the X-Plane Web API URL (e.g. http://127.0.0.1:8086).", parent=self)
            return
        self._syncing = True
        self.syncBtn.configure(state="disabled", text="Syncing...")
        self.statusLbl.configure(text=f"Connecting to {url} ...")

        def worker() -> None:
            """Fetch the X-Plane API catalog in a background thread and schedule UI update."""
            try:
                catalog, backupPath = sync_xplane_api_catalog(
                    baseUrl=url,
                    cachePath=DEFAULT_DATAREF_CACHE_PATH,
                    backupsDir=self.backupsDir,
                )
                self.after(0, lambda: self._on_sync_done(catalog, backupPath, None))
            except Exception as err:
                self.after(0, lambda e=err: self._on_sync_done(None, None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_sync_done(
        self,
        catalog: Optional[Dict[str, Any]],
        backupPath: Optional[Path],
        error: Optional[Exception],
    ) -> None:
        """Handle completion of the background API sync thread on the Tk main thread."""
        self._syncing = False
        try:
            self.syncBtn.configure(state="normal", text="Sync from X-Plane API")
        except tk.TclError:
            return
        if error is not None or catalog is None:
            self.statusLbl.configure(text="Sync failed — check X-Plane Web API or import DataRefs.txt.")
            if error is not None:
                messagebox.showerror("X-Plane API Sync Failed", str(error), parent=self)
            return
        self.catalog = catalog
        self._refresh_catalog_views()
        if self.onCatalogUpdated:
            self.onCatalogUpdated(catalog)
        backupTxt = f" (backup: {backupPath.name})" if backupPath else ""
        self.statusLbl.configure(
            text=f"Synced {len(catalog['datarefs']):,} datarefs and {len(catalog['commands']):,} commands to datarefs_cache.json{backupTxt}."
        )

    def _import_txt(self) -> None:
        """Prompt for an offline X-Plane `DataRefs.txt` file and import it into the local cache."""
        path = filedialog.askopenfilename(
            parent=self,
            title="Select X-Plane DataRefs.txt (Resources/plugins/DataRefs.txt)",
            filetypes=[("X-Plane DataRefs.txt", "DataRefs.txt *.txt"), ("All Files", "*.*")],
        )
        if not path:
            return
        try:
            catalog, backupPath = import_datarefs_txt(path, cachePath=DEFAULT_DATAREF_CACHE_PATH, backupsDir=self.backupsDir)
        except Exception as exc:
            messagebox.showerror("Import Failed", str(exc), parent=self)
            return
        self.catalog = catalog
        self._refresh_catalog_views()
        if self.onCatalogUpdated:
            self.onCatalogUpdated(catalog)
        backupTxt = f" (backup: {backupPath.name})" if backupPath else ""
        self.statusLbl.configure(
            text=f"Imported {len(catalog['datarefs']):,} datarefs and {len(catalog['commands']):,} commands{backupTxt}."
        )

    def _active_selected_name(self) -> Optional[str]:
        """Return the name of the selected dataref or command in the currently visible tab."""
        if self.nb.index("current") == 1:
            sel = self.cmdTree.selection()
            if sel:
                idx = int(sel[0])
                if 0 <= idx < len(self._filteredCmds):
                    return self._filteredCmds[idx]["name"]
            return None
        sel = self.refTree.selection()
        if sel:
            idx = int(sel[0])
            if 0 <= idx < len(self._filteredRefs):
                return self._filteredRefs[idx]["name"]
        return None

    def _copy_selected_name(self) -> None:
        """Copy the currently selected dataref or command path to the system clipboard."""
        name = self._active_selected_name()
        if not name:
            return
        self.clipboard_clear()
        self.clipboard_append(name)
        self.statusLbl.configure(text=f"Copied: {name}")

    def _confirm_select(self) -> None:
        """Assign the selected dataref or command via `onSelect` when matching `browserMode`, else copy."""
        isCmdTab = self.nb.index("current") == 1
        name = self._active_selected_name()
        if not name:
            kindLabel = "command" if isCmdTab else "dataref"
            messagebox.showinfo(f"No {kindLabel.title()} Selected", f"Select a {kindLabel} from the list first.", parent=self)
            return

        matchesMode = (isCmdTab and self.browserMode == "command") or (not isCmdTab and self.browserMode == "dataref")
        if matchesMode and self.onSelect:
            self.selectedDataref = name
            self.onSelect(name)
            self.destroy()
            return
        self._copy_selected_name()


class AnimationUploaderDialog(tk.Toplevel):
    """Dialog to upload animated GIF/WebP/APNG files or build animated GIFs from static frames,
    with live preview and direct assignment to a Stream Deck key or feedback state.
    """

    def __init__(
        self,
        parent,
        selectedKey: Optional[int],
        availableStates: List[str],
        defaultState: Optional[str] = None,
        onImport: Optional[Callable[[str, str, Optional[str], int], None]] = None,
    ):
        """Initialize the two-tab animation uploader & frame-builder dialog."""
        super().__init__(parent)
        self.title("Animated Image Uploader & Builder")
        self.configure(bg=PALETTE["panel"])
        self.geometry("760x560")
        self.transient(parent)
        self.grab_set()

        self.selectedKey = selectedKey
        self.onImport = onImport
        self._sourceAnimPath: Optional[Path] = None
        self._framePaths: List[Path] = []

        header = ttk.Frame(self, padding=(14, 10))
        header.pack(fill="x")
        ttk.Label(header, text="Animated Image Uploader (Feedback States)", style="Heading.TLabel").pack(side="left")
        if selectedKey is not None:
            ttk.Label(header, text=f"Target Key #{selectedKey}", style="Ok.TLabel").pack(side="right")

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        tabUpload = ttk.Frame(nb, padding=14)
        nb.add(tabUpload, text="  Upload GIF / WebP / APNG  ")
        self._build_upload_tab(tabUpload)

        tabBuild = ttk.Frame(nb, padding=14)
        nb.add(tabBuild, text="  Build Animation from Frames  ")
        self._build_frames_tab(tabBuild)

        # Shared Assignment Target Bar
        assignLf = ttk.LabelFrame(self, text="Assign After Import", padding=10)
        assignLf.pack(fill="x", padx=12, pady=(0, 12))

        initialMode = "state" if (defaultState and selectedKey is not None) else ("key" if selectedKey is not None else "library")
        self.assignModeVar = tk.StringVar(value=initialMode)
        ttk.Radiobutton(assignLf, text="Assets Library Only", variable=self.assignModeVar, value="library").grid(row=0, column=0, sticky="w", padx=(0, 14))

        keyState = "normal" if selectedKey is not None else "disabled"
        ttk.Radiobutton(
            assignLf,
            text=f"Selected Key #{selectedKey if selectedKey is not None else '-'} (Default Image)",
            variable=self.assignModeVar,
            value="key",
            state=keyState,
        ).grid(row=0, column=1, sticky="w", padx=(0, 14))

        ttk.Radiobutton(assignLf, text="Feedback State Value:", variable=self.assignModeVar, value="state", state=keyState).grid(row=0, column=2, sticky="w")

        stateChoices = list(dict.fromkeys([*availableStates, "0.0", "1.0", "2.0", "on", "off", "fallback"]))
        self.targetStateVar = tk.StringVar(value=defaultState or (availableStates[0] if availableStates else "2.0"))
        self.stateCombo = ttk.Combobox(assignLf, textvariable=self.targetStateVar, values=stateChoices, width=12, state=keyState)
        self.stateCombo.grid(row=0, column=3, sticky="w", padx=(6, 0))

        self.bind("<Escape>", lambda _e: self.destroy())

    def _build_upload_tab(self, parent) -> None:
        """Build the single-file animated/static image upload tab."""
        left = ttk.Frame(parent)
        left.pack(side="left", fill="both", expand=True, padx=(0, 16))

        ttk.Label(left, text="Source Animated Image (or static PNG/JPG):", style="Dim.TLabel").pack(anchor="w")
        pickRow = ttk.Frame(left)
        pickRow.pack(fill="x", pady=(4, 10))
        self.uploadSrcVar = tk.StringVar()
        ttk.Entry(pickRow, textvariable=self.uploadSrcVar, state="readonly").pack(side="left", fill="x", expand=True)
        ttk.Button(pickRow, text="Browse...", command=self._choose_source_anim).pack(side="left", padx=(6, 0))

        self.uploadInfoLbl = ttk.Label(
            left,
            text="Choose a GIF, WebP, APNG, or PNG file to inspect frame count and preview.",
            style="Muted.TLabel",
            wraplength=390,
        )
        self.uploadInfoLbl.pack(anchor="w", pady=(0, 12))

        form = ttk.Frame(left)
        form.pack(fill="x")
        ttk.Label(form, text="Asset Filename:").grid(row=0, column=0, sticky="w", pady=5)
        self.uploadNameVar = tk.StringVar()
        ttk.Entry(form, textvariable=self.uploadNameVar, width=28).grid(row=0, column=1, sticky="ew", pady=5, padx=(8, 0))

        ttk.Label(form, text="Resize Preset:").grid(row=1, column=0, sticky="w", pady=5)
        self.uploadResizeVar = tk.StringVar(value="72 x 72 (Stream Deck Original/MK.2)")
        ttk.Combobox(form, textvariable=self.uploadResizeVar, values=list(ANIM_RESIZE_PRESETS.keys()), state="readonly", width=30).grid(
            row=1, column=1, sticky="ew", pady=5, padx=(8, 0)
        )

        ttk.Label(form, text="Fallback FPS:").grid(row=2, column=0, sticky="w", pady=5)
        self.uploadFpsVar = tk.IntVar(value=10)
        ttk.Spinbox(form, from_=1, to=60, textvariable=self.uploadFpsVar, width=8).grid(row=2, column=1, sticky="w", pady=5, padx=(8, 0))
        form.columnconfigure(1, weight=1)

        ttk.Label(
            left,
            text="Files are copied/converted into assets/ so profiles stay portable flat files.\n"
                 "Both xpsd.py (hardware Stream Deck) and this studio play all frames automatically.",
            style="Muted.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(18, 12))

        ttk.Button(left, text="Import Animated Image", style="Accent.TButton", command=self._do_upload_import).pack(anchor="w")

        right = ttk.Frame(parent)
        right.pack(side="right", fill="y")
        ttk.Label(right, text="Live Key Preview", style="Dim.TLabel").pack(pady=(0, 6))
        self.uploadPreview = AnimatedPreviewCanvas(right, size=144)
        self.uploadPreview.pack()
        self.uploadPreview.show_message("Select an\nanimated image")

    def _build_frames_tab(self, parent) -> None:
        """Build the multi-frame PNG/JPG to animated GIF assembler tab."""
        left = ttk.Frame(parent)
        left.pack(side="left", fill="both", expand=True, padx=(0, 16))

        ttk.Label(left, text="Sequence of Static Image Frames (top -> bottom):", style="Dim.TLabel").pack(anchor="w")
        listRow = ttk.Frame(left)
        listRow.pack(fill="both", expand=True, pady=(4, 8))
        self.framesList = tk.Listbox(
            listRow,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            selectbackground=PALETTE["accent_dim"],
            selectforeground=PALETTE["text"],
            relief="flat",
            bd=4,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            height=9,
        )
        self.framesList.pack(side="left", fill="both", expand=True)
        btnCol = ttk.Frame(listRow)
        btnCol.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(btnCol, text="Add Frames...", command=self._add_frames).pack(fill="x", pady=(0, 4))
        ttk.Button(btnCol, text="Move Up", command=lambda: self._move_frame(-1)).pack(fill="x", pady=2)
        ttk.Button(btnCol, text="Move Down", command=lambda: self._move_frame(1)).pack(fill="x", pady=2)
        ttk.Button(btnCol, text="Remove", command=self._remove_frame).pack(fill="x", pady=2)
        ttk.Button(btnCol, text="Clear All", command=self._clear_frames).pack(fill="x", pady=(8, 0))

        form = ttk.Frame(left)
        form.pack(fill="x", pady=(4, 10))
        ttk.Label(form, text="Output GIF Name:").grid(row=0, column=0, sticky="w", pady=4)
        self.buildNameVar = tk.StringVar(value="custom_state.gif")
        ttk.Entry(form, textvariable=self.buildNameVar, width=24).grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))

        ttk.Label(form, text="Speed (FPS):").grid(row=1, column=0, sticky="w", pady=4)
        self.buildFpsVar = tk.IntVar(value=8)
        fpsSp = ttk.Spinbox(form, from_=1, to=30, textvariable=self.buildFpsVar, width=8, command=self._refresh_build_preview)
        fpsSp.grid(row=1, column=1, sticky="w", pady=4, padx=(8, 0))
        fpsSp.bind("<KeyRelease>", lambda _e: self._refresh_build_preview())

        ttk.Label(form, text="Frame Size:").grid(row=2, column=0, sticky="w", pady=4)
        self.buildSizeVar = tk.StringVar(value="72 x 72 (Stream Deck Original/MK.2)")
        ttk.Combobox(
            form,
            textvariable=self.buildSizeVar,
            values=[k for k in ANIM_RESIZE_PRESETS if ANIM_RESIZE_PRESETS[k] is not None],
            state="readonly",
            width=30,
        ).grid(row=2, column=1, sticky="ew", pady=4, padx=(8, 0))
        form.columnconfigure(1, weight=1)

        ttk.Button(left, text="Build & Save Animated GIF", style="Accent.TButton", command=self._do_build_gif).pack(anchor="w")

        right = ttk.Frame(parent)
        right.pack(side="right", fill="y")
        ttk.Label(right, text="Live Animation Preview", style="Dim.TLabel").pack(pady=(0, 6))
        self.buildPreview = AnimatedPreviewCanvas(right, size=144)
        self.buildPreview.pack()
        self.buildPreview.show_message("Add 2+ frames\nto preview")

    def _choose_source_anim(self) -> None:
        """Open a file chooser, inspect the selected image, and start live preview."""
        path = filedialog.askopenfilename(
            parent=self,
            title="Select Animated or Static Image",
            filetypes=[
                ("Animated & Static Images", "*.gif *.webp *.apng *.png *.jpg *.jpeg *.bmp"),
                ("GIF Animations", "*.gif"),
                ("WebP / APNG", "*.webp *.apng *.png"),
                ("All Files", "*.*"),
            ],
        )
        if not path:
            return
        imgPath = Path(path)
        self._sourceAnimPath = imgPath
        self.uploadSrcVar.set(str(imgPath))
        self.uploadNameVar.set(sanitize_filename(imgPath.stem, "anim") + imgPath.suffix.lower())
        try:
            info = inspect_image(imgPath)
            if info["is_animated"]:
                avgMs = sum(info["durations"]) / max(1, len(info["durations"]))
                estFps = max(1, round(1000 / max(1, avgMs)))
                self.uploadFpsVar.set(estFps)
                txt = f"{info['format']} · {info['width']}x{info['height']} · {info['n_frames']} frames · ~{estFps} FPS · {info['size_bytes']/1024:.1f} KB"
            else:
                txt = f"{info['format']} · {info['width']}x{info['height']} · Static (1 frame) · {info['size_bytes']/1024:.1f} KB"
            self.uploadInfoLbl.configure(text=txt)
            self.uploadPreview.load_path(imgPath, fallbackFps=self.uploadFpsVar.get())
        except Exception as exc:
            self.uploadInfoLbl.configure(text=f"Could not inspect image: {exc}")

    def _do_upload_import(self) -> None:
        """Import the chosen image into `assets/` with the selected resize preset."""
        if not self._sourceAnimPath:
            messagebox.showinfo("No File Selected", "Browse for an image file first.", parent=self)
            return
        destName = self.uploadNameVar.get().strip() or self._sourceAnimPath.name
        resizeTo = ANIM_RESIZE_PRESETS.get(self.uploadResizeVar.get())
        try:
            relPath = import_asset(self._sourceAnimPath, destName=destName, assetsDir=DEFAULT_ASSETS_DIR, resizeTo=resizeTo)
        except Exception as exc:
            messagebox.showerror("Import Failed", str(exc), parent=self)
            return
        try:
            fps = max(1, int(self.uploadFpsVar.get() or 10))
        except (ValueError, tk.TclError):
            fps = 10
        self._finish_import(relPath, fps)

    def _add_frames(self) -> None:
        """Append one or more image files to the GIF frame sequence."""
        paths = filedialog.askopenfilenames(
            parent=self,
            title="Select Frame Images",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.webp *.gif"), ("All Files", "*.*")],
        )
        if not paths:
            return
        for rawPath in paths:
            framePath = Path(rawPath)
            self._framePaths.append(framePath)
            self.framesList.insert("end", framePath.name)
        self._refresh_build_preview()

    def _move_frame(self, delta: int) -> None:
        """Reorder the selected frame up (`-1`) or down (`+1`) in the sequence."""
        sel = self.framesList.curselection()
        if not sel:
            return
        idx = sel[0]
        newIdx = idx + delta
        if not (0 <= newIdx < len(self._framePaths)):
            return
        self._framePaths[idx], self._framePaths[newIdx] = self._framePaths[newIdx], self._framePaths[idx]
        self._rebuild_frames_listbox(select=newIdx)
        self._refresh_build_preview()

    def _remove_frame(self) -> None:
        """Remove the currently selected frame from the sequence."""
        sel = self.framesList.curselection()
        if not sel:
            return
        idx = sel[0]
        self._framePaths.pop(idx)
        self._rebuild_frames_listbox(select=min(idx, len(self._framePaths) - 1))
        self._refresh_build_preview()

    def _clear_frames(self) -> None:
        """Remove all frames and reset the builder preview."""
        self._framePaths.clear()
        self.framesList.delete(0, "end")
        self.buildPreview.show_message("Add 2+ frames\nto preview")

    def _rebuild_frames_listbox(self, select: int = -1) -> None:
        """Refresh the frames listbox display and optionally restore selection."""
        self.framesList.delete(0, "end")
        for framePath in self._framePaths:
            self.framesList.insert("end", framePath.name)
        if 0 <= select < len(self._framePaths):
            self.framesList.selection_set(select)

    def _refresh_build_preview(self) -> None:
        """Decode all queued frames and play them in the live preview canvas."""
        if not self._framePaths:
            self.buildPreview.show_message("Add 2+ frames\nto preview")
            return
        try:
            fps = max(1, min(30, int(self.buildFpsVar.get())))
        except (TypeError, ValueError, tk.TclError):
            fps = 8
        delay = max(35, int(1000 / fps))
        pilFrames: List[Image.Image] = []
        for framePath in self._framePaths:
            try:
                with Image.open(framePath) as img:
                    pilFrames.append(img.convert("RGBA").resize((136, 136), Image.Resampling.LANCZOS))
            except Exception:
                continue
        if pilFrames:
            self.buildPreview.load_pil_frames(pilFrames, [delay] * len(pilFrames))

    def _do_build_gif(self) -> None:
        """Assemble the queued frames into an animated GIF in `assets/`."""
        if not self._framePaths:
            messagebox.showinfo("No Frames", "Add at least one image frame first.", parent=self)
            return
        outName = self.buildNameVar.get().strip() or "custom_state.gif"
        try:
            fps = max(1, min(30, int(self.buildFpsVar.get() or 8)))
        except (ValueError, tk.TclError):
            fps = 8
        size = ANIM_RESIZE_PRESETS.get(self.buildSizeVar.get()) or (72, 72)
        try:
            relPath = build_animated_gif(self._framePaths, outputName=outName, assetsDir=DEFAULT_ASSETS_DIR, fps=fps, size=size)
        except Exception as exc:
            messagebox.showerror("Build Failed", str(exc), parent=self)
            return
        self._finish_import(relPath, fps)

    def _finish_import(self, relPath: str, fps: int) -> None:
        """Invoke the caller's assignment callback, confirm success, and close."""
        mode = self.assignModeVar.get()
        stateVal = self.targetStateVar.get().strip() if mode == "state" else None
        if self.onImport:
            self.onImport(relPath, mode, stateVal, fps)
        messagebox.showinfo("Asset Ready", f"Saved to:\n{relPath}", parent=self)
        self.destroy()


# --- Main Application ---
class XPSDStudioApp:
    """Main controller for XPSD Studio: toolbar, sidebar, 5x3 emulator, simulator, and key inspector."""

    def __init__(self, root: tk.Tk, initialProfile: Optional[str] = None):
        """Initialize application state, construct UI panels, load the startup profile, and start animation ticks."""
        self.root = root
        self.root.title("XPSD Studio — Stream Deck Configuration Builder")
        self.root.geometry("1360x840")
        self.root.minsize(1100, 680)
        apply_dark_theme(root)

        self.settings = load_settings()
        self.backupsDir = resolve_project_path(self.settings.get("backups_dir", "backups")) or DEFAULT_BACKUPS_DIR
        self.maxBackups = max(1, int(self.settings.get("max_backups", 25)))
        self.datarefCatalog: Dict[str, Any] = load_dataref_cache(DEFAULT_DATAREF_CACHE_PATH)

        self.profilePath: Optional[Path] = None
        self.profile: Dict[str, Any] = create_template_profile("Untitled", "X-Plane", "blank")
        self.currentPage: str = "MAIN"
        self.selectedKey: int = 0
        self.selectedStateKey: Optional[str] = None
        self.selectedLedStateKey: Optional[str] = None
        self.dirty: bool = False
        self.clipboardButton: Optional[Dict[str, Any]] = None
        self._comboPaths: List[Path] = []

        # Emulator & interaction state
        self.showBindingsVar = tk.BooleanVar(value=bool(self.settings.get("show_bindings_overlay", True)))
        self.playAnimsVar = tk.BooleanVar(value=bool(self.settings.get("play_animations", True)))
        self.simModeVar = tk.BooleanVar(value=False)
        self.simValues: Dict[str, float] = {}
        self.simDatarefVar = tk.StringVar(value="")
        self.simValueVar = tk.StringVar(value="0.0")
        self._deckKeyRects: Dict[int, Tuple[float, float, float, float]] = {}
        self._deckImages: Dict[str, Tuple[List[ImageTk.PhotoImage], List[int]]] = {}
        self._deckKeyAnim: Dict[int, Dict[str, Any]] = {}
        self._animAfterId: Optional[str] = None
        self._dragSourceKey: Optional[int] = None
        self._dragMoved: bool = False
        self._dragStartXy: Tuple[int, int] = (0, 0)
        self._hoverKey: Optional[int] = None
        self._suppressInspector = False
        self._capturingHotkey = False
        self._capturedMods: List[str] = []
        self._captureBindId: Optional[str] = None
        self._bridgeProc: Optional[subprocess.Popen] = None

        self._build_ui()
        self._bind_shortcuts()

        # Load initial profile and begin emulator loop
        self._load_startup_profile(initialProfile)
        self._start_deck_animation_loop()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # --- UI Construction ---
    def _build_ui(self) -> None:
        """Assemble the top toolbar, 3-column workspace, and bottom status bar."""
        self._build_toolbar()

        mainFrame = tk.Frame(self.root, bg=PALETTE["bg"])
        mainFrame.pack(fill="both", expand=True)

        # Left sidebar (Pages & Profile Info)
        self.sidebar = tk.Frame(mainFrame, bg=PALETTE["panel"], width=255, highlightbackground=PALETTE["border"], highlightthickness=1)
        self.sidebar.pack(side="left", fill="y", padx=(8, 4), pady=8)
        self.sidebar.pack_propagate(False)
        self._build_sidebar(self.sidebar)

        # Center (5x3 Stream Deck Emulator + Simulator strip)
        center = tk.Frame(mainFrame, bg=PALETTE["bg"])
        center.pack(side="left", fill="both", expand=True, padx=4, pady=8)
        self._build_center_deck(center)

        # Right (Key Inspector)
        self.inspectorWrap = tk.Frame(mainFrame, bg=PALETTE["panel"], width=410, highlightbackground=PALETTE["border"], highlightthickness=1)
        self.inspectorWrap.pack(side="left", fill="y", padx=(4, 8), pady=8)
        self.inspectorWrap.pack_propagate(False)
        self._build_inspector(self.inspectorWrap)

        # Bottom status bar
        self._build_statusbar()

    def _build_toolbar(self) -> None:
        """Build the top action bar with right-pinned Send to Deck / Bridge controls so they stay visible."""
        bar = tk.Frame(self.root, bg=PALETTE["panel_alt"], highlightbackground=PALETTE["border"], highlightthickness=1)
        bar.pack(fill="x", side="top")

        inner = ttk.Frame(bar, style="Alt.TFrame", padding=(8, 6))
        inner.pack(fill="x")

        # Pack right-side Deck/Bridge controls FIRST so Tkinter always reserves space for them
        rightGroup = ttk.Frame(inner, style="Alt.TFrame")
        rightGroup.pack(side="right", padx=(6, 0))

        self.dirtyLbl = tk.Label(rightGroup, text="", bg=PALETTE["panel_alt"], fg=PALETTE["warning"], font=(FONT_FAMILY, 9, "bold"))
        self.dirtyLbl.pack(side="left", padx=(0, 6))

        self.sendDeckBtn = ttk.Button(
            rightGroup,
            text="Send to Deck",
            style="Success.TButton",
            command=self._send_to_streamdeck,
        )
        self.sendDeckBtn.pack(side="left", padx=(0, 4))

        self.runBtn = ttk.Button(rightGroup, text="Run Bridge", style="Toolbar.TButton", command=self._toggle_bridge)
        self.runBtn.pack(side="left")

        # Left-side profile & tool controls
        leftGroup = ttk.Frame(inner, style="Alt.TFrame")
        leftGroup.pack(side="left", fill="x", expand=True)

        ttk.Label(leftGroup, text="XPSD Studio", style="Title.TLabel").pack(side="left", padx=(0, 8))

        self.profileComboVar = tk.StringVar()
        self.profileCombo = ttk.Combobox(leftGroup, textvariable=self.profileComboVar, state="readonly", width=18)
        self.profileCombo.pack(side="left", padx=(0, 4))
        self.profileCombo.bind("<<ComboboxSelected>>", self._on_profile_combo)

        ttk.Button(leftGroup, text="New", style="Toolbar.TButton", command=self._new_profile).pack(side="left", padx=1)
        ttk.Button(leftGroup, text="Open", style="Toolbar.TButton", command=self._open_profile_dialog).pack(side="left", padx=1)
        ttk.Button(leftGroup, text="Save", style="Accent.TButton", command=self._save_profile).pack(side="left", padx=(3, 1))
        ttk.Button(leftGroup, text="Save As", style="Toolbar.TButton", command=self._save_profile_as).pack(side="left", padx=1)

        sep = tk.Frame(leftGroup, bg=PALETTE["border"], width=1, height=20)
        sep.pack(side="left", padx=6, fill="y")

        ttk.Button(
            leftGroup,
            text="Datarefs",
            style="Toolbar.TButton",
            command=lambda: self._open_dataref_browser(assignToKey=True),
        ).pack(side="left", padx=1)
        ttk.Button(
            leftGroup,
            text="Anims",
            style="Toolbar.TButton",
            command=lambda: self._open_anim_uploader(),
        ).pack(side="left", padx=1)
        ttk.Button(leftGroup, text="Backups", style="Toolbar.TButton", command=self._open_backups_dialog).pack(side="left", padx=1)
        ttk.Button(leftGroup, text="Settings", style="Toolbar.TButton", command=self._open_settings_dialog).pack(side="left", padx=1)

    def _build_sidebar(self, parent) -> None:
        """Build the left sidebar containing profile metadata, screen/page management, and bindings overview."""
        metaLf = ttk.LabelFrame(parent, text="Profile", padding=8)
        metaLf.pack(fill="x", padx=8, pady=(8, 6))

        ttk.Label(metaLf, text="Name:").grid(row=0, column=0, sticky="w", pady=2)
        self.profNameVar = tk.StringVar()
        entName = ttk.Entry(metaLf, textvariable=self.profNameVar)
        entName.grid(row=0, column=1, sticky="ew", pady=2, padx=(6, 0))
        entName.bind("<KeyRelease>", self._on_profile_meta_edit)

        ttk.Label(metaLf, text="Category:").grid(row=1, column=0, sticky="w", pady=2)
        self.profCatVar = tk.StringVar()
        cbCat = ttk.Combobox(metaLf, textvariable=self.profCatVar, values=PROFILE_CATEGORIES, state="readonly")
        cbCat.grid(row=1, column=1, sticky="ew", pady=2, padx=(6, 0))
        cbCat.bind("<<ComboboxSelected>>", self._on_profile_meta_edit)

        self.telEnabledVar = tk.BooleanVar(value=True)
        ttk.Checkbutton(metaLf, text="X-Plane UDP Telemetry", variable=self.telEnabledVar, command=self._on_profile_meta_edit).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 2)
        )

        self.telSummaryLbl = ttk.Label(metaLf, text="127.0.0.1:49000 <- :49005", style="Muted.TLabel")
        self.telSummaryLbl.grid(row=3, column=0, columnspan=2, sticky="w")
        metaLf.columnconfigure(1, weight=1)

        # Screens / Pages List
        pagesLf = ttk.LabelFrame(parent, text="Screens / Pages", padding=8)
        pagesLf.pack(fill="x", padx=8, pady=6)

        self.pagesList = tk.Listbox(
            pagesLf,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            selectbackground=PALETTE["accent_dim"],
            selectforeground=PALETTE["text"],
            relief="flat",
            bd=4,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            height=7,
            exportselection=False,
        )
        self.pagesList.pack(fill="x")
        self.pagesList.bind("<<ListboxSelect>>", self._on_page_select)

        pageBtnRow1 = ttk.Frame(pagesLf)
        pageBtnRow1.pack(fill="x", pady=(6, 2))
        ttk.Button(pageBtnRow1, text="+ Add", command=self._add_page).pack(side="left", fill="x", expand=True, padx=(0, 2))
        ttk.Button(pageBtnRow1, text="Duplicate", command=self._duplicate_page).pack(side="left", fill="x", expand=True, padx=2)

        pageBtnRow2 = ttk.Frame(pagesLf)
        pageBtnRow2.pack(fill="x", pady=2)
        ttk.Button(pageBtnRow2, text="Rename", command=self._rename_page).pack(side="left", fill="x", expand=True, padx=(0, 2))
        ttk.Button(pageBtnRow2, text="Delete", style="Danger.TButton", command=self._delete_page).pack(side="left", fill="x", expand=True, padx=2)

        ttk.Button(pagesLf, text="Set as Startup Page", command=self._set_startup_page).pack(fill="x", pady=(4, 0))

        # Bindings Overview
        bindLf = ttk.LabelFrame(parent, text="Bindings Overview", padding=6)
        bindLf.pack(fill="both", expand=True, padx=8, pady=(6, 8))

        self.bindingsTree = ttk.Treeview(bindLf, columns=("loc", "bind"), show="headings", height=6)
        self.bindingsTree.heading("loc", text="Page / Key")
        self.bindingsTree.heading("bind", text="Binding")
        self.bindingsTree.column("loc", width=112)
        self.bindingsTree.column("bind", width=102)
        bvsb = ttk.Scrollbar(bindLf, orient="vertical", command=self.bindingsTree.yview)
        self.bindingsTree.configure(yscrollcommand=bvsb.set)
        self.bindingsTree.pack(side="left", fill="both", expand=True)
        bvsb.pack(side="right", fill="y")
        self.bindingsTree.bind("<Double-1>", self._jump_to_binding)

    def _build_center_deck(self, parent) -> None:
        """Build the center 5x3 Stream Deck emulator canvas, context menu, and feedback simulator bar."""
        hdr = tk.Frame(parent, bg=PALETTE["panel"], highlightbackground=PALETTE["border"], highlightthickness=1)
        hdr.pack(fill="x", pady=(0, 8))
        hdrIn = ttk.Frame(hdr, padding=(12, 8))
        hdrIn.pack(fill="x")

        self.pageTitleLbl = ttk.Label(hdrIn, text="Screen: MAIN", style="Heading.TLabel")
        self.pageTitleLbl.pack(side="left")

        ttk.Checkbutton(hdrIn, text="Play Animations", variable=self.playAnimsVar, command=self._on_display_toggle).pack(side="right", padx=(10, 0))
        ttk.Checkbutton(hdrIn, text="Show Bindings", variable=self.showBindingsVar, command=self._on_display_toggle).pack(side="right", padx=(10, 0))
        ttk.Checkbutton(hdrIn, text="Simulate Feedback", variable=self.simModeVar, command=self._refresh_deck_canvas).pack(side="right")

        deckWrap = tk.Frame(parent, bg=PALETTE["bg"])
        deckWrap.pack(fill="both", expand=True)

        self.deckCanvas = tk.Canvas(deckWrap, bg=PALETTE["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.deckCanvas.pack(fill="both", expand=True)
        self.deckCanvas.bind("<Configure>", lambda _e: self._refresh_deck_canvas())
        self.deckCanvas.bind("<ButtonPress-1>", self._on_deck_press)
        self.deckCanvas.bind("<B1-Motion>", self._on_deck_drag)
        self.deckCanvas.bind("<ButtonRelease-1>", self._on_deck_release)
        self.deckCanvas.bind("<Motion>", self._on_deck_motion)
        self.deckCanvas.bind("<Leave>", lambda _e: self._set_hover_key(None))
        self.deckCanvas.bind("<Button-3>", self._on_deck_right_click)
        self.deckCanvas.bind("<Double-Button-1>", self._on_deck_double_click)

        self.deckMenu = tk.Menu(self.root, tearoff=0)
        self.deckMenu.add_command(label="Copy Key", command=self._copy_key)
        self.deckMenu.add_command(label="Paste Key", command=self._paste_key)
        self.deckMenu.add_command(label="Upload Animated Image...", command=lambda: self._open_anim_uploader())
        self.deckMenu.add_separator()
        self.deckMenu.add_command(label="Follow Nav Target", command=self._follow_nav_selected)
        self.deckMenu.add_command(label="Simulate Key Press", command=self._simulate_selected_press)
        self.deckMenu.add_separator()
        self.deckMenu.add_command(label="Clear Key", command=self._clear_key)

        simCard = tk.Frame(parent, bg=PALETTE["panel"], highlightbackground=PALETTE["border"], highlightthickness=1)
        simCard.pack(fill="x", pady=(8, 0))
        sim = ttk.Frame(simCard, padding=(12, 8))
        sim.pack(fill="x")

        ttk.Label(sim, text="Feedback State Simulator", style="Heading.TLabel").grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))

        ttk.Label(sim, text="Dataref:").grid(row=1, column=0, sticky="w")
        self.simRefCombo = ttk.Combobox(sim, textvariable=self.simDatarefVar, width=38)
        self.simRefCombo.grid(row=1, column=1, sticky="ew", padx=(6, 8))
        self.simRefCombo.bind("<<ComboboxSelected>>", self._on_sim_ref_change)

        ttk.Label(sim, text="Value:").grid(row=1, column=2, sticky="w")
        valBox = ttk.Frame(sim)
        valBox.grid(row=1, column=3, sticky="w", padx=(6, 0))
        valEnt = ttk.Entry(valBox, textvariable=self.simValueVar, width=8)
        valEnt.pack(side="left")
        valEnt.bind("<Return>", lambda _e: self._apply_sim_value())
        ttk.Button(valBox, text="Apply", command=self._apply_sim_value).pack(side="left", padx=(4, 0))

        presetRow = ttk.Frame(sim)
        presetRow.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        ttk.Label(presetRow, text="Presets:", style="Muted.TLabel").pack(side="left", padx=(0, 6))
        for pv in ("0.0", "1.0", "2.0", "-0.5", "0.5"):
            ttk.Button(presetRow, text=pv, width=5, command=lambda v=pv: self._set_sim_preset(v)).pack(side="left", padx=2)
        ttk.Button(presetRow, text="Simulate Key Press", style="Accent.TButton", command=self._simulate_selected_press).pack(side="right")
        ttk.Button(presetRow, text="Reset Values", command=self._reset_sim_values).pack(side="right", padx=(0, 6))

        sim.columnconfigure(1, weight=1)

        hintRow = ttk.Frame(simCard, padding=(12, 0, 12, 6))
        hintRow.pack(fill="x")
        ttk.Label(
            hintRow,
            text="Tip: Drag keys on the 5x3 grid to swap them  ·  Right-click for Copy/Paste/Nav  ·  Double-click a nav key to jump screens",
            style="Muted.TLabel",
        ).pack(anchor="w")

    def _build_inspector(self, parent) -> None:
        """Build the right-hand tabbed key inspector (General, Feedback & States, Raw JSON)."""
        hdr = ttk.Frame(parent, padding=(12, 10, 12, 6))
        hdr.pack(fill="x")
        self.keyHeaderLbl = ttk.Label(hdr, text="Key #0 (Row 1, Col 1)", style="Heading.TLabel")
        self.keyHeaderLbl.pack(side="left")
        ttk.Button(hdr, text="Clear Key", style="Danger.TButton", command=self._clear_key).pack(side="right")

        self.inspectorNb = ttk.Notebook(parent)
        self.inspectorNb.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        tab1Sf = ScrollableFrame(self.inspectorNb)
        self.inspectorNb.add(tab1Sf, text=" General & Binding ")
        self._build_inspector_general(tab1Sf.inner)

        tab2Sf = ScrollableFrame(self.inspectorNb)
        self.inspectorNb.add(tab2Sf, text=" Feedback & States ")
        self._build_inspector_states(tab2Sf.inner)

        tab3 = ttk.Frame(self.inspectorNb, padding=10)
        self.inspectorNb.add(tab3, text=" Raw JSON ")
        self._build_inspector_json(tab3)

    def _build_inspector_general(self, parent) -> None:
        """Build the General & Binding inspector tab (mode, label, colors, image, action, notes)."""
        pad = {"padx": 10, "pady": 4}

        appLf = ttk.LabelFrame(parent, text="Appearance", padding=8)
        appLf.pack(fill="x", **pad)

        ttk.Label(appLf, text="Mode:").grid(row=0, column=0, sticky="w", pady=3)
        self.modeVar = tk.StringVar()
        self.modeCombo = ttk.Combobox(appLf, textvariable=self.modeVar, values=[MODE_LABELS[m] for m in BUTTON_MODES], state="readonly")
        self.modeCombo.grid(row=0, column=1, sticky="ew", pady=3, padx=(6, 0))
        self.modeCombo.bind("<<ComboboxSelected>>", self._on_inspector_change)

        ttk.Label(appLf, text="Label:").grid(row=1, column=0, sticky="nw", pady=3)
        self.labelText = tk.Text(
            appLf,
            height=2,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            relief="flat",
            bd=4,
            font=(FONT_FAMILY, 9),
        )
        self.labelText.grid(row=1, column=1, sticky="ew", pady=3, padx=(6, 0))
        self.labelText.bind("<KeyRelease>", self._on_inspector_change)

        self.fmtRowLbl = ttk.Label(appLf, text="Read Fmt:")
        self.fmtRowLbl.grid(row=2, column=0, sticky="w", pady=3)
        self.fmtVar = tk.StringVar()
        self.fmtEnt = ttk.Entry(appLf, textvariable=self.fmtVar)
        self.fmtEnt.grid(row=2, column=1, sticky="ew", pady=3, padx=(6, 0))
        self.fmtEnt.bind("<KeyRelease>", self._on_inspector_change)

        self.bgPicker = ColorPickerControl(appLf, "BG Color:", [42, 46, 56], lambda _rgb: self._on_inspector_change())
        self.bgPicker.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 2))
        self.fgPicker = ColorPickerControl(appLf, "Text:", [240, 244, 250], lambda _rgb: self._on_inspector_change())
        self.fgPicker.grid(row=4, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Label(appLf, text="Font:").grid(row=5, column=0, sticky="w", pady=(4, 2))
        fontRow = ttk.Frame(appLf)
        fontRow.grid(row=5, column=1, sticky="ew", padx=(6, 0), pady=(4, 2))
        self.fontSizeVar = tk.IntVar(value=10)
        fontSizeSp = ttk.Spinbox(
            fontRow,
            from_=6,
            to=48,
            textvariable=self.fontSizeVar,
            width=4,
            command=self._on_inspector_change,
        )
        fontSizeSp.pack(side="left", padx=(0, 8))
        fontSizeSp.bind("<KeyRelease>", self._on_inspector_change)

        self.fontBoldVar = tk.BooleanVar(value=True)
        ttk.Checkbutton(fontRow, text="Bold", variable=self.fontBoldVar, command=self._on_inspector_change).pack(side="left", padx=(0, 6))
        self.fontItalicVar = tk.BooleanVar(value=False)
        ttk.Checkbutton(fontRow, text="Italic", variable=self.fontItalicVar, command=self._on_inspector_change).pack(side="left", padx=(0, 6))
        self.fontUnderlineVar = tk.BooleanVar(value=False)
        ttk.Checkbutton(fontRow, text="Underline", variable=self.fontUnderlineVar, command=self._on_inspector_change).pack(side="left")

        appLf.columnconfigure(1, weight=1)

        imgLf = ttk.LabelFrame(parent, text="Default Image (Static / Animated)", padding=8)
        imgLf.pack(fill="x", **pad)

        topRow = ttk.Frame(imgLf)
        topRow.pack(fill="x")
        self.keyImgPreview = AnimatedPreviewCanvas(topRow, size=68)
        self.keyImgPreview.pack(side="left", padx=(0, 8))

        rightCol = ttk.Frame(topRow)
        rightCol.pack(side="left", fill="both", expand=True)
        self.imgPathVar = tk.StringVar()
        imgEnt = ttk.Entry(rightCol, textvariable=self.imgPathVar)
        imgEnt.pack(fill="x", pady=(0, 4))
        imgEnt.bind("<Return>", self._on_inspector_change)
        imgEnt.bind("<FocusOut>", self._on_inspector_change)

        btnRow1 = ttk.Frame(rightCol)
        btnRow1.pack(fill="x")
        ttk.Button(btnRow1, text="Assets...", command=self._pick_key_asset).pack(side="left", padx=(0, 3))
        ttk.Button(btnRow1, text="Browse...", command=self._browse_key_image).pack(side="left", padx=3)
        ttk.Button(btnRow1, text="Clear", command=self._clear_key_image).pack(side="left", padx=3)

        btnRow2 = ttk.Frame(rightCol)
        btnRow2.pack(fill="x", pady=(4, 0))
        ttk.Button(btnRow2, text="Upload Animated...", command=lambda: self._open_anim_uploader(defaultState=None)).pack(side="left")
        ttk.Label(btnRow2, text="FPS:", style="Muted.TLabel").pack(side="left", padx=(8, 2))
        self.keyFpsVar = tk.IntVar(value=10)
        fpsSp = ttk.Spinbox(btnRow2, from_=1, to=60, textvariable=self.keyFpsVar, width=4, command=self._on_inspector_change)
        fpsSp.pack(side="left")
        fpsSp.bind("<KeyRelease>", self._on_inspector_change)

        self.imgMetaLbl = ttk.Label(imgLf, text="", style="Muted.TLabel")
        self.imgMetaLbl.pack(anchor="w", pady=(4, 0))

        actLf = ttk.LabelFrame(parent, text="Binding / Action", padding=8)
        actLf.pack(fill="x", **pad)

        ttk.Label(actLf, text="Action:").grid(row=0, column=0, sticky="w", pady=3)
        self.actionTypeVar = tk.StringVar()
        self.actionTypeCombo = ttk.Combobox(
            actLf, textvariable=self.actionTypeVar, values=[ACTION_LABELS[a] for a in ACTION_TYPES], state="readonly"
        )
        self.actionTypeCombo.grid(row=0, column=1, sticky="ew", pady=3, padx=(6, 0))
        self.actionTypeCombo.bind("<<ComboboxSelected>>", self._on_action_type_change)

        # vJoy row
        self.vjoyFrame = ttk.Frame(actLf)
        ttk.Label(self.vjoyFrame, text="Button:").pack(side="left")
        self.vjoyVar = tk.StringVar()
        self.vjoyCombo = ttk.Combobox(self.vjoyFrame, textvariable=self.vjoyVar, values=VJOY_NAMES, width=12)
        self.vjoyCombo.pack(side="left", padx=6)
        self.vjoyCombo.bind("<<ComboboxSelected>>", self._on_inspector_change)
        self.vjoyCombo.bind("<FocusOut>", self._on_inspector_change)
        ttk.Button(self.vjoyFrame, text="Next Unused", command=self._assign_next_unused_vjoy).pack(side="left")

        # Hotkey row
        self.hotkeyFrame = ttk.Frame(actLf)
        hkTop = ttk.Frame(self.hotkeyFrame)
        hkTop.pack(fill="x")
        ttk.Label(hkTop, text="Hotkey:").pack(side="left")
        self.hotkeyVar = tk.StringVar()
        hkEnt = ttk.Entry(hkTop, textvariable=self.hotkeyVar)
        hkEnt.pack(side="left", fill="x", expand=True, padx=6)
        hkEnt.bind("<KeyRelease>", self._on_inspector_change)
        self.captureBtn = ttk.Button(hkTop, text="Capture", command=self._start_hotkey_capture)
        self.captureBtn.pack(side="left")

        hkAdd = ttk.Frame(self.hotkeyFrame)
        hkAdd.pack(fill="x", pady=(4, 0))
        self.hkPickVar = tk.StringVar(value="KEY_F1")
        ttk.Combobox(hkAdd, textvariable=self.hkPickVar, values=COMMON_HOTKEYS, width=18).pack(side="left")
        ttk.Button(hkAdd, text="+ Append", command=self._append_hotkey_token).pack(side="left", padx=(6, 0))
        ttk.Button(hkAdd, text="Clear", command=lambda: (self.hotkeyVar.set(""), self._on_inspector_change())).pack(side="left", padx=(4, 0))

        # X-Plane Command (UDP CMND) row
        self.xpCmdFrame = ttk.Frame(actLf)
        xpCmdTop = ttk.Frame(self.xpCmdFrame)
        xpCmdTop.pack(fill="x")
        ttk.Label(xpCmdTop, text="Command:").pack(side="left")
        self.xpCmdVar = tk.StringVar()
        xpCmdEnt = ttk.Entry(xpCmdTop, textvariable=self.xpCmdVar)
        xpCmdEnt.pack(side="left", fill="x", expand=True, padx=6)
        xpCmdEnt.bind("<KeyRelease>", self._on_inspector_change)
        ttk.Button(xpCmdTop, text="Browse...", command=self._browse_xp_command).pack(side="left")

        xpCmdPresetRow = ttk.Frame(self.xpCmdFrame)
        xpCmdPresetRow.pack(fill="x", pady=(4, 0))
        self.xpCmdPresetVar = tk.StringVar(value="Quick-pick X-Plane Command...")
        xpCmdPresetCb = ttk.Combobox(
            xpCmdPresetRow,
            textvariable=self.xpCmdPresetVar,
            values=[c[0] for c in COMMON_XPLANE_COMMANDS],
            state="readonly",
        )
        xpCmdPresetCb.pack(fill="x", expand=True)
        xpCmdPresetCb.bind("<<ComboboxSelected>>", self._apply_xp_command_preset)

        # Write X-Plane Dataref (UDP DREF) row
        self.xpDrefFrame = ttk.Frame(actLf)
        xpDrTop = ttk.Frame(self.xpDrefFrame)
        xpDrTop.pack(fill="x")
        ttk.Label(xpDrTop, text="Dataref:").pack(side="left")
        self.xpDrefVar = tk.StringVar()
        xpDrEnt = ttk.Entry(xpDrTop, textvariable=self.xpDrefVar)
        xpDrEnt.pack(side="left", fill="x", expand=True, padx=6)
        xpDrEnt.bind("<KeyRelease>", self._on_inspector_change)
        ttk.Button(xpDrTop, text="Browse...", command=self._browse_writable_dataref).pack(side="left")

        xpDrModeRow = ttk.Frame(self.xpDrefFrame)
        xpDrModeRow.pack(fill="x", pady=(4, 0))
        ttk.Label(xpDrModeRow, text="Write:").pack(side="left")
        self.drefModeVar = tk.StringVar(value=DREF_WRITE_MODE_LABELS["set"])
        drefModeCb = ttk.Combobox(
            xpDrModeRow,
            textvariable=self.drefModeVar,
            values=[DREF_WRITE_MODE_LABELS[m] for m in DREF_WRITE_MODES],
            state="readonly",
            width=24,
        )
        drefModeCb.pack(side="left", fill="x", expand=True, padx=(6, 0))
        drefModeCb.bind("<<ComboboxSelected>>", self._on_inspector_change)

        xpDrValRow = ttk.Frame(self.xpDrefFrame)
        xpDrValRow.pack(fill="x", pady=(4, 0))
        ttk.Label(xpDrValRow, text="Value:").pack(side="left")
        self.drefValueVar = tk.StringVar(value="1.0")
        drefValEnt = ttk.Entry(xpDrValRow, textvariable=self.drefValueVar, width=8)
        drefValEnt.pack(side="left", padx=(4, 10))
        drefValEnt.bind("<KeyRelease>", self._on_inspector_change)

        self.drefOffLbl = ttk.Label(xpDrValRow, text="Off/Rel:")
        self.drefOffLbl.pack(side="left")
        self.drefOffValueVar = tk.StringVar(value="0.0")
        self.drefOffEnt = ttk.Entry(xpDrValRow, textvariable=self.drefOffValueVar, width=8)
        self.drefOffEnt.pack(side="left", padx=(4, 0))
        self.drefOffEnt.bind("<KeyRelease>", self._on_inspector_change)

        ttk.Label(
            self.xpDrefFrame,
            text="Leave Dataref blank to write to this key's Feedback Dataref.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(3, 0))

        # Shell command row
        self.cmdFrame = ttk.Frame(actLf)
        ttk.Label(self.cmdFrame, text="Command:").pack(side="left")
        self.cmdVar = tk.StringVar()
        cmdEnt = ttk.Entry(self.cmdFrame, textvariable=self.cmdVar)
        cmdEnt.pack(side="left", fill="x", expand=True, padx=6)
        cmdEnt.bind("<KeyRelease>", self._on_inspector_change)
        ttk.Button(self.cmdFrame, text="Script...", command=self._browse_command_script).pack(side="left")

        # Nav target row
        self.navFrame = ttk.Frame(actLf)
        ttk.Label(self.navFrame, text="Target Page:").pack(side="left")
        self.navTargetVar = tk.StringVar()
        self.navCombo = ttk.Combobox(self.navFrame, textvariable=self.navTargetVar, state="readonly", width=18)
        self.navCombo.pack(side="left", padx=6)
        self.navCombo.bind("<<ComboboxSelected>>", self._on_inspector_change)
        ttk.Button(self.navFrame, text="Go", width=4, command=self._follow_nav_selected).pack(side="left")

        # Repeat while held controls (shown for repeatable actions)
        self.repeatFrame = ttk.Frame(actLf)
        self.repeatVar = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            self.repeatFrame,
            text="Repeat while held",
            variable=self.repeatVar,
            command=self._on_inspector_change,
        ).pack(anchor="w")

        repTiming = ttk.Frame(self.repeatFrame)
        repTiming.pack(fill="x", pady=(3, 0))
        ttk.Label(repTiming, text="Delay (ms):", style="Muted.TLabel").pack(side="left")
        self.repeatDelayVar = tk.IntVar(value=300)
        self.repeatDelaySp = ttk.Spinbox(
            repTiming,
            from_=0,
            to=5000,
            increment=50,
            textvariable=self.repeatDelayVar,
            width=6,
            command=self._on_inspector_change,
        )
        self.repeatDelaySp.pack(side="left", padx=(4, 10))
        self.repeatDelaySp.bind("<KeyRelease>", self._on_inspector_change)

        ttk.Label(repTiming, text="Every (ms):", style="Muted.TLabel").pack(side="left")
        self.repeatIntervalVar = tk.IntVar(value=100)
        self.repeatIntervalSp = ttk.Spinbox(
            repTiming,
            from_=20,
            to=5000,
            increment=10,
            textvariable=self.repeatIntervalVar,
            width=6,
            command=self._on_inspector_change,
        )
        self.repeatIntervalSp.pack(side="left", padx=(4, 0))
        self.repeatIntervalSp.bind("<KeyRelease>", self._on_inspector_change)

        self.conflictLbl = ttk.Label(actLf, text="", style="Warn.TLabel", wraplength=340)
        self.conflictLbl.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        actLf.columnconfigure(1, weight=1)

        noteLf = ttk.LabelFrame(parent, text="Notes (Game / Action Memo)", padding=8)
        noteLf.pack(fill="x", **pad)
        self.notesVar = tk.StringVar()
        noteEnt = ttk.Entry(noteLf, textvariable=self.notesVar)
        noteEnt.pack(fill="x")
        noteEnt.bind("<KeyRelease>", self._on_inspector_change)

    def _build_inspector_states(self, parent) -> None:
        """Build the Feedback & States inspector tab (dataref picker, LED bar, multi-state editor)."""
        pad = {"padx": 10, "pady": 4}

        drLf = ttk.LabelFrame(parent, text="Feedback Dataref (X-Plane / Telemetry)", padding=8)
        drLf.pack(fill="x", **pad)

        drRow = ttk.Frame(drLf)
        drRow.pack(fill="x")
        self.datarefVar = tk.StringVar()
        drEnt = ttk.Entry(drRow, textvariable=self.datarefVar)
        drEnt.pack(side="left", fill="x", expand=True)
        drEnt.bind("<KeyRelease>", self._on_inspector_change)
        ttk.Button(drRow, text="Browse API...", command=lambda: self._open_dataref_browser(assignToKey=True)).pack(side="left", padx=(6, 0))

        presetRow = ttk.Frame(drLf)
        presetRow.pack(fill="x", pady=(6, 0))
        self.drPresetVar = tk.StringVar(value="Quick-pick X-Plane Dataref...")
        self.drPresetCombo = ttk.Combobox(
            presetRow,
            textvariable=self.drPresetVar,
            values=[d[0] for d in COMMON_XPLANE_DATAREFS],
            state="readonly",
        )
        self.drPresetCombo.pack(side="left", fill="x", expand=True)
        self.drPresetCombo.bind("<<ComboboxSelected>>", self._apply_dataref_preset)

        scaleRow = ttk.Frame(drLf)
        scaleRow.pack(fill="x", pady=(6, 0))
        ttk.Label(scaleRow, text="Scale (×):").pack(side="left")
        self.drScaleVar = tk.StringVar(value="1")
        drScaleEnt = ttk.Entry(scaleRow, textvariable=self.drScaleVar, width=9)
        drScaleEnt.pack(side="left", padx=(4, 8))
        drScaleEnt.bind("<KeyRelease>", self._on_inspector_change)

        ttk.Label(scaleRow, text="Offset (+):").pack(side="left")
        self.drOffsetVar = tk.StringVar(value="0")
        drOffEnt = ttk.Entry(scaleRow, textvariable=self.drOffsetVar, width=7)
        drOffEnt.pack(side="left", padx=(4, 0))
        drOffEnt.bind("<KeyRelease>", self._on_inspector_change)

        scalePresetRow = ttk.Frame(drLf)
        scalePresetRow.pack(fill="x", pady=(4, 0))
        self.drScalePresetVar = tk.StringVar(value="Scale Preset (e.g. ÷1000 for COM1 127000 → 127.000)...")
        drScalePresetCb = ttk.Combobox(
            scalePresetRow,
            textvariable=self.drScalePresetVar,
            values=[p[0] for p in DATAREF_SCALE_PRESETS],
            state="readonly",
        )
        drScalePresetCb.pack(fill="x", expand=True)
        drScalePresetCb.bind("<<ComboboxSelected>>", self._apply_scale_preset)

        ttk.Label(
            drLf,
            text="Accepts decimals or fractions (e.g. 0.001, /1000, 1/1000). Applied before formatting & state matching.",
            style="Muted.TLabel",
            wraplength=340,
        ).pack(anchor="w", pady=(3, 0))

        self.drCacheLbl = ttk.Label(drLf, text="", style="Muted.TLabel")
        self.drCacheLbl.pack(anchor="w", pady=(4, 0))
        self._update_dataref_cache_label()

        ledLf = ttk.LabelFrame(parent, text="LED Indicator Bar", padding=8)
        ledLf.pack(fill="x", **pad)

        self.ledEnabledVar = tk.BooleanVar(value=False)
        ttk.Checkbutton(ledLf, text="Enable LED Indicator Bar", variable=self.ledEnabledVar, command=self._on_inspector_change).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4)
        )

        ttk.Label(ledLf, text="Position:").grid(row=1, column=0, sticky="w", pady=2)
        posRow = ttk.Frame(ledLf)
        posRow.grid(row=1, column=1, sticky="w", padx=(6, 0), pady=2)
        self.ledPosVar = tk.StringVar(value="bottom")
        cbPos = ttk.Combobox(posRow, textvariable=self.ledPosVar, values=["top", "bottom"], state="readonly", width=9)
        cbPos.pack(side="left")
        cbPos.bind("<<ComboboxSelected>>", self._on_inspector_change)
        ttk.Label(posRow, text="Offset (px):").pack(side="left", padx=(8, 4))
        self.ledOffsetVar = tk.IntVar(value=4)
        spOff = ttk.Spinbox(posRow, from_=0, to=64, textvariable=self.ledOffsetVar, width=5, command=self._on_inspector_change)
        spOff.pack(side="left")
        spOff.bind("<KeyRelease>", self._on_inspector_change)

        ttk.Label(ledLf, text="Size (px):").grid(row=2, column=0, sticky="w", pady=2)
        sizeRow = ttk.Frame(ledLf)
        sizeRow.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=2)
        ttk.Label(sizeRow, text="W:").pack(side="left")
        self.ledWidthVar = tk.IntVar(value=60)
        spW = ttk.Spinbox(sizeRow, from_=4, to=144, textvariable=self.ledWidthVar, width=5, command=self._on_inspector_change)
        spW.pack(side="left", padx=(3, 10))
        spW.bind("<KeyRelease>", self._on_inspector_change)
        ttk.Label(sizeRow, text="H:").pack(side="left")
        self.ledHeightVar = tk.IntVar(value=8)
        spH = ttk.Spinbox(sizeRow, from_=2, to=24, textvariable=self.ledHeightVar, width=5, command=self._on_inspector_change)
        spH.pack(side="left", padx=(3, 0))
        spH.bind("<KeyRelease>", self._on_inspector_change)

        ttk.Label(ledLf, text="On Value(s):").grid(row=3, column=0, sticky="w", pady=2)
        onRow = ttk.Frame(ledLf)
        onRow.grid(row=3, column=1, sticky="ew", padx=(6, 0), pady=2)
        self.ledOnVar = tk.StringVar(value="1.0")
        entOn = ttk.Entry(onRow, textvariable=self.ledOnVar, width=14)
        entOn.pack(side="left")
        entOn.bind("<KeyRelease>", self._on_inspector_change)
        ttk.Label(onRow, text="(e.g. 1.0, 2.0)", style="Muted.TLabel").pack(side="left", padx=(6, 0))

        self.ledOnColor = ColorPickerControl(ledLf, "ON Color:", [46, 204, 113], lambda _rgb: self._on_inspector_change())
        self.ledOnColor.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 2))
        self.ledOffColor = ColorPickerControl(ledLf, "OFF Color:", [60, 60, 68], lambda _rgb: self._on_inspector_change())
        self.ledOffColor.grid(row=5, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Label(ledLf, text="Per-State LED Colors (optional):", style="Dim.TLabel").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(8, 2)
        )
        ledStatesWrap = ttk.Frame(ledLf)
        ledStatesWrap.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self.ledStatesList = tk.Listbox(
            ledStatesWrap,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            selectbackground=PALETTE["accent_dim"],
            selectforeground=PALETTE["text"],
            relief="flat",
            bd=4,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            height=4,
            exportselection=False,
        )
        self.ledStatesList.pack(side="left", fill="both", expand=True)
        self.ledStatesList.bind("<<ListboxSelect>>", self._on_led_state_select)

        ledStBtns = ttk.Frame(ledStatesWrap)
        ledStBtns.pack(side="left", fill="y", padx=(6, 0))
        ttk.Button(ledStBtns, text="+ Add", width=8, command=self._add_led_state).pack(pady=(0, 2))
        ttk.Button(ledStBtns, text="Delete", width=8, style="Danger.TButton", command=self._del_led_state).pack(pady=2)
        ttk.Button(ledStBtns, text="Preview", width=8, command=self._preview_selected_led_state).pack(pady=(2, 0))

        ledEditRow = ttk.Frame(ledLf)
        ledEditRow.grid(row=8, column=0, columnspan=2, sticky="ew", pady=2)
        ttk.Label(ledEditRow, text="Match Val:", width=9).pack(side="left")
        self.ledStKeyVar = tk.StringVar()
        ttk.Entry(ledEditRow, textvariable=self.ledStKeyVar, width=12).pack(side="left", padx=(2, 6))
        ttk.Button(ledEditRow, text="Rename", width=7, command=self._rename_led_state).pack(side="left")

        self.ledStColorPicker = ColorPickerControl(ledLf, "LED Color:", [243, 156, 18], lambda _rgb: self._on_led_state_color_change())
        self.ledStColorPicker.grid(row=9, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ledLf.columnconfigure(1, weight=1)

        stLf = ttk.LabelFrame(parent, text="Feedback States & Animated Images", padding=8)
        stLf.pack(fill="x", **pad)

        topSt = ttk.Frame(stLf)
        topSt.pack(fill="x")
        self.statesList = tk.Listbox(
            topSt,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            selectbackground=PALETTE["accent_dim"],
            selectforeground=PALETTE["text"],
            relief="flat",
            bd=4,
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            height=5,
            exportselection=False,
        )
        self.statesList.pack(side="left", fill="both", expand=True)
        self.statesList.bind("<<ListboxSelect>>", self._on_state_select)

        stBtns = ttk.Frame(topSt)
        stBtns.pack(side="left", fill="y", padx=(6, 0))
        ttk.Button(stBtns, text="+ Add", width=9, command=self._add_state).pack(pady=(0, 2))
        ttk.Button(stBtns, text="Duplicate", width=9, command=self._dup_state).pack(pady=2)
        ttk.Button(stBtns, text="Delete", width=9, style="Danger.TButton", command=self._del_state).pack(pady=2)
        ttk.Button(stBtns, text="Preview", width=9, command=self._preview_selected_state).pack(pady=(4, 0))

        self.stateEditor = ttk.Frame(stLf)
        self.stateEditor.pack(fill="x", pady=(8, 0))

        row0 = ttk.Frame(self.stateEditor)
        row0.pack(fill="x", pady=2)
        ttk.Label(row0, text="Match Val:", width=9).pack(side="left")
        self.stKeyVar = tk.StringVar()
        ttk.Entry(row0, textvariable=self.stKeyVar, width=12).pack(side="left", padx=(2, 6))
        ttk.Button(row0, text="Rename", width=7, command=self._rename_state).pack(side="left")
        ttk.Label(row0, text="(e.g. 0.0, 2.0, on, fallback)", style="Muted.TLabel").pack(side="left", padx=(6, 0))

        row1 = ttk.Frame(self.stateEditor)
        row1.pack(fill="x", pady=3)
        ttk.Label(row1, text="Label:", width=9).pack(side="left", anchor="n")
        self.stLabelText = tk.Text(
            row1,
            height=2,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            relief="flat",
            bd=4,
            font=(FONT_FAMILY, 9),
        )
        self.stLabelText.pack(side="left", fill="x", expand=True, padx=(2, 0))
        self.stLabelText.bind("<KeyRelease>", self._on_state_field_change)

        self.stBgPicker = ColorPickerControl(self.stateEditor, "BG Color:", [42, 46, 56], lambda _rgb: self._on_state_field_change())
        self.stBgPicker.pack(anchor="w", pady=2)
        self.stFgPicker = ColorPickerControl(self.stateEditor, "Text:", [240, 244, 250], lambda _rgb: self._on_state_field_change())
        self.stFgPicker.pack(anchor="w", pady=2)

        imgRow = ttk.Frame(self.stateEditor)
        imgRow.pack(fill="x", pady=(6, 0))
        self.stImgPreview = AnimatedPreviewCanvas(imgRow, size=64)
        self.stImgPreview.pack(side="left", padx=(0, 8))

        stRight = ttk.Frame(imgRow)
        stRight.pack(side="left", fill="both", expand=True)
        self.stImgVar = tk.StringVar()
        stEnt = ttk.Entry(stRight, textvariable=self.stImgVar)
        stEnt.pack(fill="x", pady=(0, 4))
        stEnt.bind("<Return>", self._on_state_field_change)
        stEnt.bind("<FocusOut>", self._on_state_field_change)

        sb1 = ttk.Frame(stRight)
        sb1.pack(fill="x")
        ttk.Button(sb1, text="Assets...", command=self._pick_state_asset).pack(side="left", padx=(0, 3))
        ttk.Button(sb1, text="Browse...", command=self._browse_state_image).pack(side="left", padx=3)
        ttk.Button(sb1, text="Clear", command=self._clear_state_image).pack(side="left", padx=3)

        sb2 = ttk.Frame(stRight)
        sb2.pack(fill="x", pady=(4, 0))
        ttk.Button(sb2, text="Upload Animated for State...", style="Accent.TButton", command=self._upload_anim_for_state).pack(side="left")
        ttk.Label(sb2, text="FPS:", style="Muted.TLabel").pack(side="left", padx=(8, 2))
        self.stFpsVar = tk.IntVar(value=10)
        sfps = ttk.Spinbox(sb2, from_=1, to=60, textvariable=self.stFpsVar, width=4, command=self._on_state_field_change)
        sfps.pack(side="left")
        sfps.bind("<KeyRelease>", self._on_state_field_change)

        self.stImgMetaLbl = ttk.Label(self.stateEditor, text="", style="Muted.TLabel")
        self.stImgMetaLbl.pack(anchor="w", pady=(4, 0))

    def _build_inspector_json(self, parent) -> None:
        """Build the Raw JSON editor tab for inspecting or directly editing a key's JSON object."""
        ttk.Label(parent, text="Selected Key JSON (direct flat-file representation):", style="Dim.TLabel").pack(anchor="w", pady=(0, 4))
        self.rawJsonText = tk.Text(
            parent,
            bg=PALETTE["input"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            relief="flat",
            bd=6,
            font=(FONT_MONO, 8),
            wrap="none",
        )
        self.rawJsonText.pack(fill="both", expand=True)
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="Reload", command=self._refresh_raw_json).pack(side="left")
        ttk.Button(row, text="Apply JSON", style="Accent.TButton", command=self._apply_raw_json).pack(side="right")

    def _build_statusbar(self) -> None:
        """Build the bottom status bar displaying messages, page/key totals, and conflict counts."""
        bar = tk.Frame(self.root, bg=PALETTE["panel_alt"], highlightbackground=PALETTE["border"], highlightthickness=1)
        bar.pack(fill="x", side="bottom")
        inner = ttk.Frame(bar, style="Alt.TFrame", padding=(10, 4))
        inner.pack(fill="x")
        self.statusLbl = ttk.Label(inner, text="Ready", style="Muted.TLabel")
        self.statusLbl.pack(side="left")
        self.statusRightLbl = ttk.Label(inner, text="", style="Muted.TLabel")
        self.statusRightLbl.pack(side="right")

    def _bind_shortcuts(self) -> None:
        """Register global keyboard shortcuts (Save, New, Open, Send to Deck, Copy/Paste/Delete)."""
        self.root.bind("<Control-s>", lambda _e: self._save_profile())
        self.root.bind("<Control-n>", lambda _e: self._new_profile())
        self.root.bind("<Control-o>", lambda _e: self._open_profile_dialog())
        self.root.bind("<F5>", lambda _e: self._send_to_streamdeck())
        self.root.bind("<Control-Return>", lambda _e: self._send_to_streamdeck())
        self.root.bind("<Control-c>", self._shortcut_copy)
        self.root.bind("<Control-v>", self._shortcut_paste)
        self.root.bind("<Delete>", self._shortcut_delete)

    def _focus_in_text_input(self) -> bool:
        """Return True when keyboard focus is currently inside a text-editable widget."""
        widget = self.root.focus_get()
        return isinstance(widget, (tk.Entry, ttk.Entry, tk.Text, ttk.Combobox, ttk.Spinbox))

    def _shortcut_copy(self, _event=None) -> None:
        """Copy the selected key when focus is not inside a text input widget."""
        if not self._focus_in_text_input():
            self._copy_key()

    def _shortcut_paste(self, _event=None) -> None:
        """Paste the clipboard key when focus is not inside a text input widget."""
        if not self._focus_in_text_input():
            self._paste_key()

    def _shortcut_delete(self, _event=None) -> None:
        """Clear the selected key when Delete is pressed with focus on the deck canvas."""
        if not self._focus_in_text_input() and self.root.focus_get() == self.deckCanvas:
            self._clear_key()

    # --- Profile Lifecycle ---
    def _load_startup_profile(self, initialProfile: Optional[str]) -> None:
        """Load the CLI-specified, last-opened, or first discovered profile, handling corrupted files safely."""
        candidates: List[Path] = []
        if initialProfile:
            p = resolve_project_path(initialProfile)
            if p:
                candidates.append(p)
        if self.settings.get("last_profile"):
            p = resolve_project_path(self.settings["last_profile"])
            if p:
                candidates.append(p)
        candidates.extend(discover_profiles(PROJECT_ROOT))

        seenPaths = set()
        for path in candidates:
            resolved = path.resolve()
            if resolved in seenPaths or not path.exists():
                continue
            seenPaths.add(resolved)
            if self._load_profile_from_path(path, interactiveRecovery=True):
                return

        self.profile = create_template_profile("Default Aircraft", "X-Plane", "xplane")
        self.profilePath = DEFAULT_PROFILES_DIR / "default.json"
        self.currentPage = self.profile["current_page"]
        self._refresh_all()

    def _refresh_profile_combo(self) -> None:
        """Repopulate the toolbar profile switcher dropdown from discovered profile files."""
        paths = discover_profiles(PROJECT_ROOT)
        labels = []
        self._comboPaths = paths
        selectedLabel = ""
        for p in paths:
            try:
                rel = p.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
            except ValueError:
                rel = p.name
            labels.append(rel)
            if self.profilePath and p.resolve() == self.profilePath.resolve():
                selectedLabel = rel
        self.profileCombo["values"] = labels
        if selectedLabel:
            self.profileComboVar.set(selectedLabel)
        elif self.profilePath:
            self.profileComboVar.set(self.profilePath.name)

    def _on_profile_combo(self, _event=None) -> None:
        """Switch to the profile selected in the toolbar dropdown."""
        idx = self.profileCombo.current()
        if idx < 0 or idx >= len(self._comboPaths):
            return
        if self._confirm_discard():
            if not self._load_profile_from_path(self._comboPaths[idx], interactiveRecovery=True):
                self._refresh_profile_combo()
        else:
            self._refresh_profile_combo()

    def _load_profile_from_path(self, path: Path, interactiveRecovery: bool = True) -> bool:
        """Load a profile from `path`, offering one-click backup recovery if the JSON is corrupted.

        Args:
            path: Profile file path to load.
            interactiveRecovery: When True, show dialogs on corruption and offer recovery from backup.

        Returns:
            True if a valid (or recovered) profile was loaded, False otherwise.
        """
        try:
            loadedProfile, _ = load_profile_with_recovery(
                path,
                backupsDir=self.backupsDir,
                maxBackups=self.maxBackups,
                autoRecover=False,
            )
            recoveredFrom: Optional[Path] = None
        except ConfigCorruptedError as err:
            if not interactiveRecovery:
                return False
            if err.latestBackup is not None:
                shouldRestore = messagebox.askyesno(
                    "Corrupted Profile Detected",
                    f"'{path.name}' appears to be corrupted:\n{err.reason}\n\n"
                    f"A valid backup was found:\n{err.latestBackup.name}\n\n"
                    "Quarantine the broken file and restore from this backup now?",
                    parent=self.root,
                )
                if shouldRestore:
                    try:
                        quarantine_corrupted_file(path, backupsDir=self.backupsDir, maxBackups=self.maxBackups)
                        loadedProfile, _ = restore_backup(
                            err.latestBackup,
                            path,
                            backupsDir=self.backupsDir,
                            maxBackups=self.maxBackups,
                        )
                        recoveredFrom = err.latestBackup
                    except Exception as restoreExc:
                        messagebox.showerror("Recovery Failed", str(restoreExc), parent=self.root)
                        return False
                else:
                    return False
            else:
                messagebox.showerror(
                    "Corrupted Profile",
                    f"Could not open '{path.name}':\n{err.reason}\n\nNo valid backup was found in {self.backupsDir}.",
                    parent=self.root,
                )
                return False
        except Exception as exc:
            if interactiveRecovery:
                messagebox.showerror("Open Failed", str(exc), parent=self.root)
            return False

        self.profile = loadedProfile
        self.profilePath = path.resolve()
        self.currentPage = self.profile.get("current_page", next(iter(self.profile["pages"].keys())))
        self.selectedKey = 0
        self.selectedStateKey = None
        self.simValues.clear()
        self._deckImages.clear()
        self._deckKeyAnim.clear()
        self._set_dirty(False)
        self._save_last_profile_setting()
        self._refresh_all()
        if recoveredFrom is not None:
            self._set_status(f"Recovered {path.name} from backup {recoveredFrom.name}")
        else:
            self._set_status(f"Loaded {path.name} ({len(self.profile['pages'])} pages)")
        return True

    def _save_last_profile_setting(self) -> None:
        """Persist the active profile path and display toggles into `settings.json`."""
        if not self.profilePath:
            return
        try:
            rel = self.profilePath.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
        except ValueError:
            rel = str(self.profilePath)
        self.settings["last_profile"] = rel
        self.settings["show_bindings_overlay"] = bool(self.showBindingsVar.get())
        self.settings["play_animations"] = bool(self.playAnimsVar.get())
        try:
            save_settings(self.settings, backupsDir=self.backupsDir)
        except Exception:
            pass

    def _confirm_discard(self) -> bool:
        """Prompt to save unsaved modifications before switching or closing. Returns True if safe to proceed."""
        if not self.dirty:
            return True
        ans = messagebox.askyesnocancel("Unsaved Changes", "Save changes to the current profile before continuing?", parent=self.root)
        if ans is None:
            return False
        if ans:
            return self._save_profile()
        return True

    def _new_profile(self) -> None:
        """Open `NewProfileDialog` and create a fresh in-memory profile from the chosen template."""
        if not self._confirm_discard():
            return
        dlg = NewProfileDialog(self.root)
        if not dlg.result:
            return
        res = dlg.result
        self.profile = create_template_profile(res["name"], category=res["category"], template=res["template"])
        self.profile["telemetry"]["xp_ip"] = self.settings.get("xp_ip", "127.0.0.1")
        self.profile["telemetry"]["xp_port"] = int(self.settings.get("xp_port", 49000))
        self.profile["telemetry"]["listen_port"] = int(self.settings.get("listen_port", 49005))
        self.profile["telemetry"]["xp_api_port"] = int(self.settings.get("xp_api_port", 8086))
        self.profile["telemetry"]["freq"] = int(self.settings.get("telemetry_freq", 10))
        self.profilePath = (DEFAULT_PROFILES_DIR / res["filename"]).resolve()
        self.currentPage = self.profile["current_page"]
        self.selectedKey = 0
        self.selectedStateKey = None
        self._deckImages.clear()
        self._set_dirty(True)
        self._refresh_all()
        self._set_status(f"Created new profile '{res['name']}' (unsaved)")

    def _open_profile_dialog(self) -> None:
        """Show a file-open dialog and load the selected profile JSON (with corruption recovery)."""
        if not self._confirm_discard():
            return
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Open Profile JSON",
            initialdir=str(DEFAULT_PROFILES_DIR if DEFAULT_PROFILES_DIR.exists() else PROJECT_ROOT),
            filetypes=[("JSON Profiles", "*.json"), ("All Files", "*.*")],
        )
        if path:
            self._load_profile_from_path(Path(path), interactiveRecovery=True)

    def _save_profile(self) -> bool:
        """Atomically save the current profile to disk with a timestamped backup."""
        if not self.profilePath:
            return self._save_profile_as()
        try:
            savedPath, backupPath = save_profile(
                self.profilePath,
                self.profile,
                backupsDir=self.backupsDir,
                maxBackups=self.maxBackups,
                reason="save",
            )
            self.profilePath = savedPath.resolve()
            self._set_dirty(False)
            self._save_last_profile_setting()
            self._refresh_profile_combo()
            backupMsg = f"backup: {backupPath.name}" if backupPath else "first save"
            self._set_status(f"Saved {savedPath.name} ({backupMsg})")
            return True
        except Exception as exc:
            messagebox.showerror("Save Failed", str(exc), parent=self.root)
            return False

    def _save_profile_as(self) -> bool:
        """Prompt for a new destination path and save the active profile there."""
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Save Profile As",
            initialdir=str(DEFAULT_PROFILES_DIR if DEFAULT_PROFILES_DIR.exists() else PROJECT_ROOT),
            initialfile=self.profilePath.name if self.profilePath else "profile.json",
            defaultextension=".json",
            filetypes=[("JSON Profiles", "*.json"), ("All Files", "*.*")],
        )
        if not path:
            return False
        self.profilePath = Path(path).resolve()
        return self._save_profile()

    def _set_dirty(self, dirty: bool) -> None:
        """Update the unsaved-changes indicator in the toolbar and window title."""
        self.dirty = dirty
        self.dirtyLbl.configure(text="• Modified" if dirty else "")
        titleName = self.profile.get("name", "Untitled")
        star = "*" if dirty else ""
        self.root.title(f"XPSD Studio — {star}{titleName}")

    def _set_status(self, msg: str) -> None:
        """Update the bottom status bar text along with page, key, and conflict summary counts."""
        self.statusLbl.configure(text=msg)
        conflicts = find_binding_conflicts(self.profile)
        totalKeys = sum(len(v) for v in self.profile.get("pages", {}).values())
        conflictTxt = f"  ·  {len(conflicts)} conflict(s)" if conflicts else ""
        self.statusRightLbl.configure(text=f"{len(self.profile.get('pages', {}))} pages  ·  {totalKeys} keys bound{conflictTxt}")

    # --- Pages & Metadata ---
    def _on_profile_meta_edit(self, _event=None) -> None:
        """Write sidebar profile name, category, and telemetry toggle back into `self.profile`."""
        if self._suppressInspector:
            return
        name = self.profNameVar.get().strip() or "Untitled"
        self.profile["name"] = name
        self.profile["aircraft"] = name
        self.profile["category"] = self.profCatVar.get()
        self.profile.setdefault("telemetry", {})["enabled"] = bool(self.telEnabledVar.get())
        self._set_dirty(True)
        self._update_tel_summary()

    def _update_tel_summary(self) -> None:
        """Refresh the compact UDP telemetry address label in the sidebar."""
        tel = self.profile.get("telemetry", {})
        if tel.get("enabled", True):
            self.telSummaryLbl.configure(text=f"{tel.get('xp_ip', '127.0.0.1')}:{tel.get('xp_port', 49000)}  <-  :{tel.get('listen_port', 49005)}")
        else:
            self.telSummaryLbl.configure(text="Telemetry off (local / hotkey mode)")

    def _refresh_pages_list(self) -> None:
        """Rebuild the sidebar pages listbox, nav-target dropdown, and active screen heading."""
        self.pagesList.delete(0, "end")
        startup = self.profile.get("current_page", "")
        names = list(self.profile.get("pages", {}).keys())
        for idx, pageName in enumerate(names):
            count = len(self.profile["pages"][pageName])
            star = "★ " if pageName == startup else "   "
            self.pagesList.insert("end", f"{star}{pageName}  ({count})")
            if pageName == self.currentPage:
                self.pagesList.selection_set(idx)
        self.navCombo["values"] = names
        self.pageTitleLbl.configure(
            text=f"Screen: {self.currentPage}  ({len(self.profile['pages'].get(self.currentPage, {}))}/{KEY_COUNT} keys)"
        )

    def _on_page_select(self, _event=None) -> None:
        """Switch the active screen when the user selects a different page in the sidebar."""
        sel = self.pagesList.curselection()
        if not sel:
            return
        names = list(self.profile["pages"].keys())
        idx = sel[0]
        if 0 <= idx < len(names) and names[idx] != self.currentPage:
            self.currentPage = names[idx]
            self.selectedStateKey = None
            self._deckKeyAnim.clear()
            self._refresh_pages_list()
            self._refresh_deck_canvas()
            self._refresh_inspector()
            self._refresh_sim_datarefs()

    def _add_page(self) -> None:
        """Prompt for a page name and add a new blank screen to the profile."""
        name = simpledialog.askstring("Add Screen / Page", "New page name (e.g. COMMS, LIGHTS, MEDIA):", parent=self.root)
        if not name:
            return
        pageName = name.strip().upper()
        if not pageName:
            return
        if pageName in self.profile["pages"]:
            messagebox.showwarning("Duplicate Name", f"Page '{pageName}' already exists.", parent=self.root)
            return
        self.profile["pages"][pageName] = {}
        self.currentPage = pageName
        self._set_dirty(True)
        self._refresh_all()

    def _duplicate_page(self) -> None:
        """Deep-copy the current screen under a new user-specified page name."""
        src = self.profile["pages"].get(self.currentPage, {})
        name = simpledialog.askstring("Duplicate Page", "Name for the copied page:", initialvalue=f"{self.currentPage}_COPY", parent=self.root)
        if not name:
            return
        pageName = name.strip().upper()
        if not pageName:
            return
        if pageName in self.profile["pages"]:
            messagebox.showwarning("Duplicate Name", f"Page '{pageName}' already exists.", parent=self.root)
            return
        self.profile["pages"][pageName] = copy.deepcopy(src)
        self.currentPage = pageName
        self._set_dirty(True)
        self._refresh_all()

    def _rename_page(self) -> None:
        """Rename the active screen and update all `nav` references pointing to its old name."""
        oldName = self.currentPage
        newRaw = simpledialog.askstring("Rename Page", f"Rename '{oldName}' to:", initialvalue=oldName, parent=self.root)
        if not newRaw:
            return
        newName = newRaw.strip().upper()
        if not newName or newName == oldName:
            return
        if newName in self.profile["pages"]:
            messagebox.showwarning("Duplicate Name", f"Page '{newName}' already exists.", parent=self.root)
            return
        self.profile["pages"] = {(newName if k == oldName else k): v for k, v in self.profile["pages"].items()}
        if self.profile.get("current_page") == oldName:
            self.profile["current_page"] = newName
        for layout in self.profile["pages"].values():
            for btn in layout.values():
                if btn.get("action", {}).get("target") == oldName:
                    btn["action"]["target"] = newName
                if btn.get("target") == oldName:
                    btn["target"] = newName
        self.currentPage = newName
        self._set_dirty(True)
        self._refresh_all()

    def _delete_page(self) -> None:
        """Delete the active screen after confirmation (requires at least one remaining page)."""
        if len(self.profile["pages"]) <= 1:
            messagebox.showinfo("Cannot Delete", "A profile must have at least one screen/page.", parent=self.root)
            return
        oldName = self.currentPage
        if not messagebox.askyesno("Delete Page", f"Delete screen '{oldName}' and all its key bindings?", parent=self.root):
            return
        del self.profile["pages"][oldName]
        self.currentPage = next(iter(self.profile["pages"].keys()))
        if self.profile.get("current_page") == oldName:
            self.profile["current_page"] = self.currentPage
        self._set_dirty(True)
        self._refresh_all()

    def _set_startup_page(self) -> None:
        """Mark the currently viewed page as the profile's startup page (`current_page`)."""
        self.profile["current_page"] = self.currentPage
        self._set_dirty(True)
        self._refresh_pages_list()
        self._set_status(f"Startup page set to '{self.currentPage}'")

    def _refresh_bindings_overview(self) -> None:
        """Populate the sidebar bindings overview Treeview across all pages."""
        for iid in self.bindingsTree.get_children():
            self.bindingsTree.delete(iid)
        for pageName, layout in self.profile.get("pages", {}).items():
            for keyIdx in sorted(layout.keys(), key=lambda x: int(x)):
                btn = layout[keyIdx]
                badge = format_binding_badge(btn) or btn.get("dataref", "").split("/")[-1] or btn.get("mode", "")
                self.bindingsTree.insert("", "end", iid=f"{pageName}::{keyIdx}", values=(f"{pageName} #{keyIdx}", badge))

    def _jump_to_binding(self, _event=None) -> None:
        """Jump to the page and key double-clicked in the Bindings Overview tree."""
        sel = self.bindingsTree.selection()
        if not sel:
            return
        pageName, keyIdx = sel[0].split("::", 1)
        if pageName in self.profile["pages"]:
            self.currentPage = pageName
            self.selectedKey = int(keyIdx)
            self.selectedStateKey = None
            self._refresh_pages_list()
            self._refresh_deck_canvas()
            self._refresh_inspector()

    # --- Active Key Helpers ---
    def _current_page_layout(self) -> Dict[str, Dict[str, Any]]:
        """Return the mutable key dictionary for the currently viewed screen."""
        return self.profile.setdefault("pages", {}).setdefault(self.currentPage, {})

    def _get_button(self, keyIdx: int) -> Optional[Dict[str, Any]]:
        """Return the button config dict for `keyIdx` on the active page, or `None` if unassigned."""
        return self._current_page_layout().get(str(keyIdx))

    def _ensure_button(self, keyIdx: int) -> Dict[str, Any]:
        """Return the button config dict for `keyIdx`, creating a default button if unassigned."""
        layout = self._current_page_layout()
        strKey = str(keyIdx)
        if strKey not in layout:
            layout[strKey] = default_button("write_only", "")
        return layout[strKey]

    def _copy_key(self) -> None:
        """Copy the currently selected key's configuration into the in-app clipboard."""
        btn = self._get_button(self.selectedKey)
        if btn:
            self.clipboardButton = copy.deepcopy(btn)
            self._set_status(f"Copied Key #{self.selectedKey}")

    def _paste_key(self) -> None:
        """Paste the copied key configuration onto the currently selected key slot."""
        if self.clipboardButton is None:
            return
        self._current_page_layout()[str(self.selectedKey)] = copy.deepcopy(self.clipboardButton)
        self._set_dirty(True)
        self._refresh_after_key_edit()
        self._set_status(f"Pasted to Key #{self.selectedKey}")

    def _clear_key(self) -> None:
        """Remove all configuration from the currently selected key slot."""
        layout = self._current_page_layout()
        strKey = str(self.selectedKey)
        if strKey in layout:
            del layout[strKey]
            self.selectedStateKey = None
            self._deckKeyAnim.pop(self.selectedKey, None)
            self._set_dirty(True)
            self._refresh_after_key_edit()
            self._set_status(f"Cleared Key #{self.selectedKey}")

    def _follow_nav_selected(self) -> None:
        """Switch to the target page configured on the currently selected `nav` key."""
        btn = self._get_button(self.selectedKey)
        if not btn:
            return
        target = btn.get("action", {}).get("target") or btn.get("target")
        if target and target in self.profile["pages"]:
            self.currentPage = target
            self.selectedStateKey = None
            self._refresh_pages_list()
            self._refresh_deck_canvas()
            self._refresh_inspector()
            self._refresh_sim_datarefs()

    # --- 5x3 Stream Deck Canvas Emulator ---
    def _on_display_toggle(self) -> None:
        """Reset cached key frames and redraw when display overlay or animation toggles change."""
        self._deckImages.clear()
        self._deckKeyAnim.clear()
        self._refresh_deck_canvas()

    def _get_deck_image_frames(
        self,
        relPath: str,
        size: int,
        bgRgb: Tuple[int, int, int],
    ) -> Optional[Tuple[List[ImageTk.PhotoImage], List[int]]]:
        """Load, round-mask, and cache Tkinter `PhotoImage` frames for a key asset."""
        resolved = resolve_project_path(relPath)
        if not resolved or not resolved.exists():
            return None
        cacheKey = f"{resolved}|{size}|{bgRgb}"
        if cacheKey in self._deckImages:
            return self._deckImages[cacheKey]
        try:
            rgbaFrames, durs = load_image_frames(resolved, size=(size, size))
        except Exception:
            return None
        mask = make_rounded_mask((size, size), radius=max(8, size // 8))
        photos: List[ImageTk.PhotoImage] = []
        for frame in rgbaFrames:
            base = Image.new("RGBA", (size, size), (*bgRgb, 255))
            comp = Image.alpha_composite(base, frame.convert("RGBA"))
            comp.putalpha(mask)
            photos.append(ImageTk.PhotoImage(comp))
        if len(self._deckImages) > 120:
            self._deckImages.clear()
        self._deckImages[cacheKey] = (photos, durs)
        return photos, durs

    def _refresh_deck_canvas(self) -> None:
        """Re-render the entire 5x3 Stream Deck hardware bezel, keys, images, LEDs, and badges."""
        canvas = self.deckCanvas
        canvas.delete("all")
        self._deckKeyRects.clear()

        canvasW = max(420, canvas.winfo_width())
        canvasH = max(280, canvas.winfo_height())

        padX, padY = 26, 22
        availW = canvasW - padX * 2
        availH = canvasH - padY * 2
        gap = max(10, min(18, int(min(availW, availH) * 0.032)))
        keySize = int(min((availW - gap * (DECK_COLS + 1)) / DECK_COLS, (availH - gap * (DECK_ROWS + 1)) / DECK_ROWS))
        keySize = max(58, min(132, keySize))

        bezelW = keySize * DECK_COLS + gap * (DECK_COLS + 1) + 20
        bezelH = keySize * DECK_ROWS + gap * (DECK_ROWS + 1) + 26
        bx1 = (canvasW - bezelW) / 2
        by1 = (canvasH - bezelH) / 2
        bx2 = bx1 + bezelW
        by2 = by1 + bezelH

        draw_rounded_rect(canvas, bx1 + 4, by1 + 6, bx2 + 4, by2 + 6, radius=24, fill="#080a0e", outline="")
        draw_rounded_rect(canvas, bx1, by1, bx2, by2, radius=22, fill=PALETTE["bezel"], outline=PALETTE["bezel_edge"], width=2)
        canvas.create_text(bx1 + bezelW / 2, by2 - 11, text="STREAM DECK  ·  5 × 3  EMULATOR", fill=PALETTE["text_muted"], font=(FONT_FAMILY, 7, "bold"))

        gridX0 = bx1 + 10 + gap
        gridY0 = by1 + 8 + gap
        layout = self._current_page_layout()
        showBind = self.showBindingsVar.get()
        simMode = self.simModeVar.get()
        playAnim = self.playAnimsVar.get()

        for row in range(DECK_ROWS):
            for col in range(DECK_COLS):
                keyIdx = row * DECK_COLS + col
                x1 = gridX0 + col * (keySize + gap)
                y1 = gridY0 + row * (keySize + gap)
                x2 = x1 + keySize
                y2 = y1 + keySize
                cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
                self._deckKeyRects[keyIdx] = (x1, y1, x2, y2)

                isSel = keyIdx == self.selectedKey
                isHov = keyIdx == self._hoverKey
                radius = max(10, keySize // 7)

                btn = layout.get(str(keyIdx))
                if not btn:
                    outline = PALETTE["accent"] if isSel else (PALETTE["text_muted"] if isHov else PALETTE["key_empty_border"])
                    outlineW = 2 if (isSel or isHov) else 1
                    draw_rounded_rect(canvas, x1, y1, x2, y2, radius=radius, fill=PALETTE["key_empty"], outline=outline, width=outlineW)
                    canvas.create_text(x1 + 9, y1 + 9, text=str(keyIdx), fill="#414858", font=(FONT_MONO, 7), anchor="nw")
                    canvas.create_text(cx, cy, text="+", fill="#353b48", font=(FONT_FAMILY, 16))
                    self._deckKeyAnim.pop(keyIdx, None)
                    continue

                dataref = btn.get("dataref") or ""
                rawVal = self.simValues.get(dataref) if (simMode and dataref) else None
                vis = resolve_button_visual(btn, rawVal)
                bgHex = rgb_to_hex(vis["bg"])
                fgHex = rgb_to_hex(vis["fg"])

                draw_rounded_rect(canvas, x1, y1, x2, y2, radius=radius, fill=bgHex, outline="", width=0)

                imgPath = vis["image"]
                missingImg = False
                hasAnim = False
                if imgPath:
                    loaded = self._get_deck_image_frames(imgPath, max(32, keySize - 4), tuple(vis["bg"]))
                    if loaded is not None:
                        photos, durs = loaded
                        if len(photos) > 1 and playAnim:
                            hasAnim = True
                            prev = self._deckKeyAnim.get(keyIdx)
                            cacheKey = f"{imgPath}|{keySize}|{vis['bg']}"
                            if prev and prev["cacheKey"] == cacheKey:
                                frameIdx = prev["idx"] % len(photos)
                            else:
                                frameIdx = 0
                                self._deckKeyAnim[keyIdx] = {
                                    "cacheKey": cacheKey,
                                    "idx": 0,
                                    "delay": max(40, durs[0] or 100),
                                    "elapsed": 0,
                                    "photos": photos,
                                    "durs": durs,
                                    "imgItem": None,
                                }
                            itemId = canvas.create_image(cx, cy, image=photos[frameIdx])
                            self._deckKeyAnim[keyIdx]["imgItem"] = itemId
                        else:
                            self._deckKeyAnim.pop(keyIdx, None)
                            canvas.create_image(cx, cy, image=photos[0])
                    else:
                        missingImg = True
                        self._deckKeyAnim.pop(keyIdx, None)
                else:
                    self._deckKeyAnim.pop(keyIdx, None)

                label = vis["label"]
                if label:
                    textY = cy - 4 if vis["led_enabled"] and vis["led_config"].get("position") == "bottom" else cy
                    tkPtSize = max(6, round(vis["font_size"] * (keySize / 72.0) * 0.75))
                    fontStyles = []
                    if vis["font_bold"]:
                        fontStyles.append("bold")
                    if vis["font_italic"]:
                        fontStyles.append("italic")
                    if vis["font_underline"]:
                        fontStyles.append("underline")
                    tkFontSpec = (FONT_FAMILY, tkPtSize, " ".join(fontStyles)) if fontStyles else (FONT_FAMILY, tkPtSize)
                    if imgPath and not missingImg:
                        canvas.create_text(cx + 1, textY + 1, text=label, fill="#000000", font=tkFontSpec, justify="center")
                    canvas.create_text(cx, textY, text=label, fill=fgHex, font=tkFontSpec, justify="center")

                if vis["led_enabled"]:
                    ledCfg = vis["led_config"]
                    scale = keySize / 72.0
                    ledH = max(2, min(keySize - 4, round(ledCfg.get("height", 8) * scale)))
                    ledW = max(6, min(keySize - 4, round(ledCfg.get("width", 60) * scale)))
                    ledOff = max(0, min(keySize - ledH, round(ledCfg.get("offset", 4) * scale)))
                    ledColorHex = rgb_to_hex(vis["led_color"])
                    lx1 = cx - ledW / 2
                    lx2 = cx + ledW / 2
                    if ledCfg.get("position") == "bottom":
                        ly1, ly2 = y2 - ledOff - ledH, y2 - ledOff
                    else:
                        ly1, ly2 = y1 + ledOff, y1 + ledOff + ledH
                    canvas.create_rectangle(lx1, ly1, lx2, ly2, fill=ledColorHex, outline="#0d0f14", width=1)

                if isSel:
                    outline, outlineW = PALETTE["accent"], 3
                elif isHov:
                    outline, outlineW = "#7b879c", 2
                else:
                    outline, outlineW = "#3a4252", 1
                draw_rounded_rect(canvas, x1, y1, x2, y2, radius=radius, fill="", outline=outline, width=outlineW)

                canvas.create_text(
                    x1 + 8,
                    y1 + 7,
                    text=str(keyIdx),
                    fill="#c7d0e0" if imgPath else PALETTE["text_muted"],
                    font=(FONT_MONO, 7, "bold"),
                    anchor="nw",
                )

                if hasAnim:
                    canvas.create_rectangle(x2 - 30, y1 + 5, x2 - 6, y1 + 17, fill="#1b3c60", outline=PALETTE["accent"], width=1)
                    canvas.create_text(x2 - 18, y1 + 11, text="GIF", fill="#cfe4ff", font=(FONT_MONO, 6, "bold"))
                elif missingImg:
                    canvas.create_rectangle(x2 - 20, y1 + 5, x2 - 6, y1 + 17, fill="#5a1e24", outline=PALETTE["danger"], width=1)
                    canvas.create_text(x2 - 13, y1 + 11, text="!", fill="#ffccd0", font=(FONT_MONO, 7, "bold"))

                if showBind:
                    badge = format_binding_badge(btn)
                    if badge:
                        badgeW = min(keySize - 12, max(32, len(badge) * 6 + 10))
                        badgeY = y2 - 10 if not (vis["led_enabled"] and vis["led_config"].get("position") == "bottom") else y2 - 22
                        canvas.create_rectangle(cx - badgeW / 2, badgeY - 7, cx + badgeW / 2, badgeY + 6, fill="#11141a", outline="#384050", width=1)
                        canvas.create_text(cx, badgeY - 1, text=badge[:12], fill="#cbd5e1", font=(FONT_MONO, 6))

    def _start_deck_animation_loop(self) -> None:
        """Advance animated key frames on the 5x3 canvas and monitor child bridge process exit."""
        tickMs = 50
        if self.playAnimsVar.get():
            for keyIdx, animState in list(self._deckKeyAnim.items()):
                itemId = animState.get("imgItem")
                photos = animState.get("photos")
                durs = animState.get("durs")
                if not itemId or not photos or len(photos) <= 1:
                    continue
                animState["elapsed"] += tickMs
                if animState["elapsed"] >= animState["delay"]:
                    animState["elapsed"] = 0
                    animState["idx"] = (animState["idx"] + 1) % len(photos)
                    animState["delay"] = max(40, durs[animState["idx"]] or 100)
                    try:
                        self.deckCanvas.itemconfigure(itemId, image=photos[animState["idx"]])
                    except tk.TclError:
                        self._deckKeyAnim.pop(keyIdx, None)

        # Reset Run Bridge button automatically if the child bridge process terminated
        if self._bridgeProc is not None:
            exitCode = self._bridgeProc.poll()
            if exitCode is not None:
                self._bridgeProc = None
                self.runBtn.configure(text="Run Bridge")
                self._set_status(f"xpsd.py bridge exited (code {exitCode}).")

        self._animAfterId = self.root.after(tickMs, self._start_deck_animation_loop)

    def _hit_test_key(self, x: int, y: int) -> Optional[int]:
        """Return the key index (`0..14`) containing canvas coordinates `(x, y)`, or `None`."""
        for keyIdx, (x1, y1, x2, y2) in self._deckKeyRects.items():
            if x1 <= x <= x2 and y1 <= y <= y2:
                return keyIdx
        return None

    def _set_hover_key(self, keyIdx: Optional[int]) -> None:
        """Update the hovered key highlight and redraw if changed."""
        if keyIdx != self._hoverKey:
            self._hoverKey = keyIdx
            self._refresh_deck_canvas()

    def _on_deck_motion(self, event) -> None:
        """Track mouse hover over the 5x3 key grid."""
        self._set_hover_key(self._hit_test_key(event.x, event.y))

    def _on_deck_press(self, event) -> None:
        """Select a clicked key and record drag-start coordinates."""
        self.deckCanvas.focus_set()
        hit = self._hit_test_key(event.x, event.y)
        if hit is None:
            return
        self._dragSourceKey = hit
        self._dragMoved = False
        self._dragStartXy = (event.x, event.y)
        if hit != self.selectedKey:
            self.selectedKey = hit
            self.selectedStateKey = None
            self._refresh_deck_canvas()
            self._refresh_inspector()

    def _on_deck_drag(self, event) -> None:
        """Mark drag active once the pointer moves past the 8-pixel threshold."""
        if self._dragSourceKey is None:
            return
        if abs(event.x - self._dragStartXy[0]) > 8 or abs(event.y - self._dragStartXy[1]) > 8:
            self._dragMoved = True
            self.deckCanvas.configure(cursor="fleur")

    def _on_deck_release(self, event) -> None:
        """Swap source and destination keys when a drag ends over a different key slot."""
        self.deckCanvas.configure(cursor="hand2")
        src = self._dragSourceKey
        moved = self._dragMoved
        self._dragSourceKey = None
        self._dragMoved = False
        if src is None or not moved:
            return
        dst = self._hit_test_key(event.x, event.y)
        if dst is None or dst == src:
            return
        layout = self._current_page_layout()
        srcBtn = layout.pop(str(src), None)
        dstBtn = layout.pop(str(dst), None)
        if srcBtn is not None:
            layout[str(dst)] = srcBtn
        if dstBtn is not None:
            layout[str(src)] = dstBtn
        self.selectedKey = dst
        self._set_dirty(True)
        self._refresh_after_key_edit()
        self._set_status(f"Swapped Key #{src} <-> Key #{dst}")

    def _on_deck_right_click(self, event) -> None:
        """Select the right-clicked key and display the key context menu."""
        hit = self._hit_test_key(event.x, event.y)
        if hit is not None and hit != self.selectedKey:
            self.selectedKey = hit
            self.selectedStateKey = None
            self._refresh_deck_canvas()
            self._refresh_inspector()
        try:
            self.deckMenu.tk_popup(event.x_root, event.y_root)
        finally:
            self.deckMenu.grab_release()

    def _on_deck_double_click(self, event) -> None:
        """Follow a navigation key's target screen when double-clicked on the emulator."""
        hit = self._hit_test_key(event.x, event.y)
        if hit is None:
            return
        btn = self._get_button(hit)
        if btn and (btn.get("mode") == "nav" or btn.get("action", {}).get("type") == "nav"):
            self._follow_nav_selected()

    # --- Feedback Simulator ---
    def _refresh_sim_datarefs(self) -> None:
        """Populate the simulator dataref dropdown with all datarefs referenced by the profile."""
        refs = sorted({
            btn.get("dataref", "").strip()
            for layout in self.profile.get("pages", {}).values()
            for btn in layout.values()
            if btn.get("dataref", "").strip()
        })
        self.simRefCombo["values"] = refs
        if refs and self.simDatarefVar.get() not in refs:
            self.simDatarefVar.set(refs[0])
            self.simValueVar.set(str(self.simValues.get(refs[0], 0.0)))

    def _on_sim_ref_change(self, _event=None) -> None:
        """Load the currently simulated numeric value for the newly chosen dataref."""
        ref = self.simDatarefVar.get().strip()
        self.simValueVar.set(str(self.simValues.get(ref, 0.0)))

    def _set_sim_preset(self, valStr: str) -> None:
        """Apply one of the quick preset values (`0.0`, `1.0`, `2.0`, etc.) to the simulator."""
        self.simValueVar.set(valStr)
        self._apply_sim_value()

    def _apply_sim_value(self) -> None:
        """Parse and apply the simulator's numeric telemetry value and redraw the emulator."""
        ref = self.simDatarefVar.get().strip()
        if not ref:
            return
        try:
            val = float(self.simValueVar.get())
        except ValueError:
            messagebox.showwarning("Invalid Value", "Enter a numeric telemetry value (e.g. 0.0, 1.0, 2.0).", parent=self.root)
            return
        self.simValues[ref] = val
        self.simModeVar.set(True)
        self._refresh_deck_canvas()
        self._set_status(f"Simulated {ref} = {val}")

    def _reset_sim_values(self) -> None:
        """Clear all simulated dataref values and exit simulation preview mode."""
        self.simValues.clear()
        self.simModeVar.set(False)
        self._refresh_deck_canvas()
        self._set_status("Feedback simulator reset")

    def _simulate_selected_press(self) -> None:
        """Simulate pressing the selected key: follow nav, cycle states, or toggle LED on-value."""
        btn = self._get_button(self.selectedKey)
        if not btn:
            return
        if btn.get("mode") == "nav" or btn.get("action", {}).get("type") == "nav":
            self._follow_nav_selected()
            return
        act = btn.get("action", {})
        actionType = act.get("type", "vjoy")
        if actionType == "xp_dataref":
            targetDref = (act.get("xp_dataref") or btn.get("dataref") or "").strip()
            if targetDref:
                drefMode = act.get("dref_mode", "set")
                onVal = float(act.get("dref_value", 1.0))
                offVal = float(act.get("dref_off_value", 0.0))
                cur = self.simValues.get(targetDref, offVal)
                nextVal = (offVal if abs(cur - onVal) < 1e-4 else onVal) if drefMode == "toggle" else onVal
                self.simValues[targetDref] = nextVal
                self.simModeVar.set(True)
                self.simDatarefVar.set(targetDref)
                self.simValueVar.set(str(nextVal))
                self._refresh_deck_canvas()
                self._set_status(f"Simulated UDP DREF write: {targetDref} = {nextVal}")
                return
        dataref = btn.get("dataref", "").strip()
        if dataref:
            self.simModeVar.set(True)
            self.simDatarefVar.set(dataref)
            ledCfg = btn.get("led") or {}
            ledStateKeys = [k for k in (ledCfg.get("state_colors") or {}) if k != "fallback"]
            btnStateKeys = [k for k in (btn.get("states") or {}) if k != "fallback"]
            onTokens = parse_led_match_values(str(ledCfg.get("on_value", "1.0")))

            candidateTokens: List[str] = []
            for rawKey in [*btnStateKeys, *ledStateKeys]:
                for tok in parse_led_match_values(rawKey):
                    candidateTokens.append(tok)
            if not candidateTokens and len(onTokens) > 1:
                candidateTokens = ["0.0", *onTokens]

            if candidateTokens:
                vals: List[float] = []
                if ledStateKeys and not any(tok in ("0", "0.0", "off", "false") for tok in candidateTokens):
                    vals.append(0.0)
                for keyName in candidateTokens:
                    try:
                        parsed = float(keyName)
                    except ValueError:
                        if keyName.lower() in ("on", "true"):
                            parsed = 1.0
                        elif keyName.lower() in ("off", "false"):
                            parsed = 0.0
                        else:
                            continue
                    if not any(abs(existing - parsed) < 1e-4 for existing in vals):
                        vals.append(parsed)
                if vals:
                    cur = self.simValues.get(dataref, vals[0])
                    try:
                        idx = min(range(len(vals)), key=lambda i: abs(vals[i] - cur))
                        nxt = vals[(idx + 1) % len(vals)]
                    except Exception:
                        nxt = vals[0]
                    self.simValues[dataref] = nxt
                    self.simValueVar.set(str(nxt))
                    self._refresh_deck_canvas()
                    self._set_status(f"Simulated press: {dataref} -> {nxt}")
                    return
            try:
                onVal = float(onTokens[0])
            except ValueError:
                onVal = 1.0
            cur = self.simValues.get(dataref, 0.0)
            nxt = 0.0 if abs(cur - onVal) < 1e-4 else onVal
            self.simValues[dataref] = nxt
            self.simValueVar.set(str(nxt))
            self._refresh_deck_canvas()
            self._set_status(f"Simulated press: {dataref} -> {nxt}")
        else:
            if actionType == "xp_command":
                xpCmd = act.get("xp_command", "").strip() or "(unset)"
                self._set_status(f"Simulated UDP CMND: {xpCmd}")
            else:
                self._set_status(f"Pressed Key #{self.selectedKey} -> {format_binding_badge(btn) or 'no binding'}")

    # --- Inspector Sync ---
    def _refresh_all(self) -> None:
        """Synchronize every panel (metadata, profiles, pages, bindings, simulator, deck, inspector)."""
        self._suppressInspector = True
        self.profNameVar.set(self.profile.get("name", ""))
        self.profCatVar.set(self.profile.get("category", "Game"))
        self.telEnabledVar.set(bool(self.profile.get("telemetry", {}).get("enabled", True)))
        self._update_tel_summary()
        self._suppressInspector = False

        self._refresh_profile_combo()
        self._refresh_pages_list()
        self._refresh_bindings_overview()
        self._refresh_sim_datarefs()
        self._refresh_deck_canvas()
        self._refresh_inspector()
        self._set_status(f"Ready — {self.profilePath.name if self.profilePath else 'Unsaved'}")

    def _refresh_after_key_edit(self) -> None:
        """Refresh panels impacted by a key edit without reloading profile metadata."""
        self._refresh_pages_list()
        self._refresh_bindings_overview()
        self._refresh_sim_datarefs()
        self._refresh_deck_canvas()
        self._refresh_inspector()

    def _refresh_inspector(self) -> None:
        """Populate all inspector widgets from the currently selected key's normalized configuration."""
        self._suppressInspector = True
        try:
            row, col = divmod(self.selectedKey, DECK_COLS)
            self.keyHeaderLbl.configure(text=f"Key #{self.selectedKey}  (Row {row + 1}, Col {col + 1})")
            rawBtn = self._get_button(self.selectedKey)
            btn = normalize_button(rawBtn) if rawBtn else default_button("write_only", "")

            self.modeVar.set(MODE_LABELS.get(btn["mode"], MODE_LABELS["write_only"]))
            self.labelText.delete("1.0", "end")
            self.labelText.insert("1.0", btn["label"])
            self.fmtVar.set(btn.get("label_format", "{val:.2f}"))
            self.bgPicker.set_rgb(btn["bg"])
            self.fgPicker.set_rgb(btn["fg"])
            self.fontSizeVar.set(int(btn.get("font_size", 10)))
            self.fontBoldVar.set(bool(btn.get("font_bold", True)))
            self.fontItalicVar.set(bool(btn.get("font_italic", False)))
            self.fontUnderlineVar.set(bool(btn.get("font_underline", False)))

            imgPath = btn.get("image") or ""
            self.imgPathVar.set(imgPath)
            self.keyFpsVar.set(btn.get("animation_fps", 10))
            self._update_img_preview(self.keyImgPreview, self.imgMetaLbl, imgPath, btn.get("animation_fps", 10), tuple(btn["bg"]))

            act = btn["action"]
            actionType = act.get("type", "vjoy")
            self.actionTypeVar.set(ACTION_LABELS.get(actionType, ACTION_LABELS["vjoy"]))
            self.vjoyVar.set(act.get("vjoy", ""))
            self.hotkeyVar.set(act.get("hotkey", ""))
            self.xpCmdVar.set(act.get("xp_command", ""))
            self.xpDrefVar.set(act.get("xp_dataref", ""))
            drefMode = act.get("dref_mode", "set")
            self.drefModeVar.set(DREF_WRITE_MODE_LABELS.get(drefMode, DREF_WRITE_MODE_LABELS["set"]))
            self.drefValueVar.set(f"{act.get('dref_value', 1.0):g}")
            self.drefOffValueVar.set(f"{act.get('dref_off_value', 0.0):g}")
            self.drefOffEnt.configure(state="normal" if drefMode in ("toggle", "momentary") else "disabled")
            self.cmdVar.set(act.get("command", ""))
            self.navTargetVar.set(act.get("target", ""))
            repeatOn = bool(act.get("repeat", False))
            self.repeatVar.set(repeatOn)
            self.repeatDelayVar.set(int(act.get("repeat_delay_ms", 300)))
            self.repeatIntervalVar.set(int(act.get("repeat_interval_ms", 100)))
            repState = "normal" if repeatOn else "disabled"
            self.repeatDelaySp.configure(state=repState)
            self.repeatIntervalSp.configure(state=repState)
            self._show_action_fields(actionType)

            self.notesVar.set(btn.get("notes", ""))
            self.datarefVar.set(btn.get("dataref", ""))
            self.drScaleVar.set(f"{btn.get('dataref_scale', 1.0):g}")
            self.drOffsetVar.set(f"{btn.get('dataref_offset', 0.0):g}")

            led = btn["led"]
            self.ledEnabledVar.set(bool(led.get("enabled", False)))
            self.ledPosVar.set(led.get("position", "bottom"))
            self.ledHeightVar.set(int(led.get("height", 8)))
            self.ledWidthVar.set(int(led.get("width", 60)))
            self.ledOffsetVar.set(int(led.get("offset", 4)))
            self.ledOnVar.set(str(led.get("on_value", "1.0")))
            self.ledOnColor.set_rgb(led.get("color_on", [46, 204, 113]))
            self.ledOffColor.set_rgb(led.get("color_off", [60, 60, 68]))
            self._refresh_led_states_list(led)

            conflicts = find_binding_conflicts(self.profile)
            myWarns = [
                f"{sig}: {', '.join(ks)}"
                for sig, ks in conflicts.items()
                if f"Key {self.selectedKey}" in ks and sig.startswith(f"{self.currentPage} · ")
            ]
            self.conflictLbl.configure(text=("Duplicate binding: " + " | ".join(myWarns)) if myWarns else "")

            fmtState = "normal" if btn["mode"] == "read_only" else "disabled"
            self.fmtEnt.configure(state=fmtState)

            self._refresh_states_list(btn)
            self._refresh_raw_json()
        finally:
            self._suppressInspector = False

    def _show_action_fields(self, actionType: str) -> None:
        """Display only the binding sub-form corresponding to `actionType` and toggle repeat options."""
        for frame in (self.vjoyFrame, self.hotkeyFrame, self.xpCmdFrame, self.xpDrefFrame, self.cmdFrame, self.navFrame):
            frame.grid_forget()
        target = {
            "vjoy": self.vjoyFrame,
            "hotkey": self.hotkeyFrame,
            "xp_command": self.xpCmdFrame,
            "xp_dataref": self.xpDrefFrame,
            "command": self.cmdFrame,
            "nav": self.navFrame,
        }.get(actionType)
        if target is not None:
            target.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        if actionType in ("vjoy", "hotkey", "xp_command", "xp_dataref", "command"):
            self.repeatFrame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        else:
            self.repeatFrame.grid_forget()

    def _update_img_preview(
        self,
        canvas: AnimatedPreviewCanvas,
        metaLbl: ttk.Label,
        relPath: str,
        fps: int,
        bgRgb: Tuple[int, int, int],
    ) -> None:
        """Load an asset into `canvas` and update its resolution/frame-count metadata label."""
        if not relPath:
            canvas.show_message("No\nImage")
            metaLbl.configure(text="No image assigned.")
            return
        resolved = resolve_project_path(relPath)
        if not resolved or not resolved.exists():
            canvas.show_message("Missing\nAsset", bgHex="#3a1e22", fgHex="#ff9aa2")
            metaLbl.configure(text=f"File not found: {relPath}")
            return
        canvas.load_path(resolved, fallbackFps=fps, bgRgb=bgRgb)
        try:
            info = inspect_image(resolved)
            if info["is_animated"]:
                metaLbl.configure(text=f"Animated {info['format']} · {info['n_frames']} frames · {info['width']}x{info['height']}")
            else:
                metaLbl.configure(text=f"Static {info['format']} · {info['width']}x{info['height']}")
        except Exception:
            metaLbl.configure(text="Corrupted or unsupported image")

    def _on_action_type_change(self, _event=None) -> None:
        """Switch visible action inputs when the user selects a new action type."""
        if self._suppressInspector:
            return
        actionType = next((k for k, v in ACTION_LABELS.items() if v == self.actionTypeVar.get()), "none")
        self._show_action_fields(actionType)
        self._on_inspector_change()

    def _on_inspector_change(self, _event=None) -> None:
        """Persist inspector form edits to the active key and refresh emulator, JSON, and conflict hints."""
        if self._suppressInspector:
            return
        btn = self._ensure_button(self.selectedKey)
        prevMode = btn.get("mode")
        mode = next((k for k, v in MODE_LABELS.items() if v == self.modeVar.get()), "write_only")
        actionType = next((k for k, v in ACTION_LABELS.items() if v == self.actionTypeVar.get()), "none")

        if mode == "nav":
            actionType = "nav"
            self._suppressInspector = True
            self.actionTypeVar.set(ACTION_LABELS["nav"])
            self._show_action_fields("nav")
            self._suppressInspector = False
        elif mode == "toggle_led" and prevMode != "toggle_led":
            self._suppressInspector = True
            self.ledEnabledVar.set(True)
            self._suppressInspector = False

        btn["mode"] = mode
        btn["label"] = self.labelText.get("1.0", "end-1c")
        btn["label_format"] = self.fmtVar.get() or "{val:.2f}"
        btn["bg"] = self.bgPicker.get_rgb()
        btn["fg"] = self.fgPicker.get_rgb()
        try:
            btn["font_size"] = max(6, min(48, int(self.fontSizeVar.get())))
        except (ValueError, tk.TclError):
            btn["font_size"] = 10
        btn["font_bold"] = bool(self.fontBoldVar.get())
        btn["font_italic"] = bool(self.fontItalicVar.get())
        btn["font_underline"] = bool(self.fontUnderlineVar.get())
        imgStr = self.imgPathVar.get().strip()
        btn["image"] = imgStr or None
        try:
            btn["animation_fps"] = max(1, min(60, int(self.keyFpsVar.get())))
        except (ValueError, tk.TclError):
            btn["animation_fps"] = 10

        vjoyVal = self.vjoyVar.get().strip()
        hkVal = self.hotkeyVar.get().strip()
        xpCmdVal = self.xpCmdVar.get().strip()
        xpDrefVal = self.xpDrefVar.get().strip()
        drefModeVal = next((k for k, v in DREF_WRITE_MODE_LABELS.items() if v == self.drefModeVar.get()), "set")
        try:
            drefVal = float(self.drefValueVar.get().strip())
        except ValueError:
            drefVal = btn.get("action", {}).get("dref_value", 1.0)
        try:
            drefOffVal = float(self.drefOffValueVar.get().strip())
        except ValueError:
            drefOffVal = btn.get("action", {}).get("dref_off_value", 0.0)
        self.drefOffEnt.configure(state="normal" if drefModeVal in ("toggle", "momentary") else "disabled")

        cmdVal = self.cmdVar.get().strip()
        navVal = self.navTargetVar.get().strip()
        repeatOn = bool(self.repeatVar.get())
        try:
            repeatDelay = max(0, min(5000, int(self.repeatDelayVar.get())))
        except (ValueError, tk.TclError):
            repeatDelay = 300
        try:
            repeatInterval = max(20, min(5000, int(self.repeatIntervalVar.get())))
        except (ValueError, tk.TclError):
            repeatInterval = 100
        repState = "normal" if repeatOn else "disabled"
        self.repeatDelaySp.configure(state=repState)
        self.repeatIntervalSp.configure(state=repState)

        btn["action"] = {
            "type": actionType,
            "vjoy": vjoyVal,
            "hotkey": hkVal,
            "command": cmdVal,
            "target": navVal,
            "xp_command": xpCmdVal,
            "xp_dataref": xpDrefVal,
            "dref_mode": drefModeVal,
            "dref_value": drefVal,
            "dref_off_value": drefOffVal,
            "repeat": repeatOn,
            "repeat_delay_ms": repeatDelay,
            "repeat_interval_ms": repeatInterval,
        }
        btn["vjoy"] = vjoyVal if actionType == "vjoy" else ""
        btn["target"] = navVal if actionType == "nav" else ""
        btn["notes"] = self.notesVar.get()
        btn["dataref"] = self.datarefVar.get().strip()
        btn["dataref_scale"] = parse_scale_expression(self.drScaleVar.get(), btn.get("dataref_scale", 1.0))
        try:
            btn["dataref_offset"] = float(self.drOffsetVar.get().strip())
        except ValueError:
            btn["dataref_offset"] = btn.get("dataref_offset", 0.0)

        try:
            ledH = max(2, min(24, int(self.ledHeightVar.get())))
        except (ValueError, tk.TclError):
            ledH = 8
        try:
            ledW = max(4, min(144, int(self.ledWidthVar.get())))
        except (ValueError, tk.TclError):
            ledW = 60
        try:
            ledOff = max(0, min(64, int(self.ledOffsetVar.get())))
        except (ValueError, tk.TclError):
            ledOff = 4
        existingLedStates = btn.get("led", {}).get("state_colors")
        ledStateColors = dict(existingLedStates) if isinstance(existingLedStates, dict) else {}
        btn["led"] = {
            "enabled": bool(self.ledEnabledVar.get()),
            "position": self.ledPosVar.get() or "bottom",
            "height": ledH,
            "width": ledW,
            "offset": ledOff,
            "on_value": self.ledOnVar.get().strip() or "1.0",
            "color_on": self.ledOnColor.get_rgb(),
            "color_off": self.ledOffColor.get_rgb(),
            "state_colors": ledStateColors,
        }

        self.fmtEnt.configure(state="normal" if mode == "read_only" else "disabled")
        self._update_img_preview(self.keyImgPreview, self.imgMetaLbl, imgStr, btn["animation_fps"], tuple(btn["bg"]))
        self._set_dirty(True)
        self._refresh_pages_list()
        self._refresh_bindings_overview()
        self._refresh_sim_datarefs()
        self._refresh_deck_canvas()
        self._refresh_raw_json()

        conflicts = find_binding_conflicts(self.profile)
        myWarns = [
            f"{sig}: {', '.join(ks)}"
            for sig, ks in conflicts.items()
            if f"Key {self.selectedKey}" in ks and sig.startswith(f"{self.currentPage} · ")
        ]
        self.conflictLbl.configure(text=("Duplicate binding: " + " | ".join(myWarns)) if myWarns else "")

    def _assign_next_unused_vjoy(self) -> None:
        """Fill the vJoy dropdown with the lowest unassigned `BTN_*` in the profile."""
        self.vjoyVar.set(find_next_unused_vjoy(self.profile))
        self._on_inspector_change()

    def _append_hotkey_token(self) -> None:
        """Append the chosen `KEY_*` token from the helper combobox to the hotkey string."""
        tok = self.hkPickVar.get().strip()
        if not tok:
            return
        cur = self.hotkeyVar.get().strip()
        self.hotkeyVar.set(f"{cur}+{tok}" if cur else tok)
        self._on_inspector_change()

    def _stop_hotkey_capture(self) -> None:
        """Tear down live hotkey capture mode and remove only our temporary keypress binding."""
        self._capturingHotkey = False
        self._capturedMods = []
        self.captureBtn.configure(text="Capture")
        if self._captureBindId is not None:
            try:
                self.root.unbind("<KeyPress>", self._captureBindId)
            except tk.TclError:
                pass
            self._captureBindId = None

    def _start_hotkey_capture(self) -> None:
        """Begin capturing the next keyboard combination (press Escape to cancel)."""
        if self._capturingHotkey:
            self._stop_hotkey_capture()
            return
        self._capturingHotkey = True
        self._capturedMods = []
        self.captureBtn.configure(text="Press key...")
        self._captureBindId = self.root.bind("<KeyPress>", self._on_capture_keypress, add="+")

    def _on_capture_keypress(self, event) -> Optional[str]:
        """Record modifier keys and finalize the captured hotkey on the first non-modifier key."""
        if not self._capturingHotkey:
            return None
        sym = event.keysym
        if sym == "Escape" and not self._capturedMods:
            self._stop_hotkey_capture()
            return "break"
        uinputKey = TK_KEYSYM_TO_UINPUT.get(sym)
        if not uinputKey:
            return "break"
        mods = (
            "KEY_LEFTCTRL", "KEY_RIGHTCTRL", "KEY_LEFTSHIFT", "KEY_RIGHTSHIFT",
            "KEY_LEFTALT", "KEY_RIGHTALT", "KEY_LEFTMETA", "KEY_RIGHTMETA",
        )
        if uinputKey in mods:
            if uinputKey not in self._capturedMods:
                self._capturedMods.append(uinputKey)
            return "break"
        combo = [*self._capturedMods, uinputKey]
        self.hotkeyVar.set("+".join(combo))
        self._stop_hotkey_capture()
        self._on_inspector_change()
        return "break"

    def _browse_command_script(self) -> None:
        """Choose an executable or shell script file for a `command` key."""
        path = filedialog.askopenfilename(parent=self.root, title="Select Script or Executable")
        if path:
            self.cmdVar.set(path)
            self._on_inspector_change()

    def _apply_xp_command_preset(self, _event=None) -> None:
        """Assign the selected quick-pick X-Plane command to the current key."""
        chosen = self.xpCmdPresetVar.get()
        for label, cmdPath in COMMON_XPLANE_COMMANDS:
            if label == chosen:
                self.xpCmdVar.set(cmdPath)
                self._on_inspector_change()
                break

    def _browse_xp_command(self) -> None:
        """Open the X-Plane browser on the Commands tab to assign a UDP `CMND` path."""
        tel = self.profile.get("telemetry", {})
        xpIp = tel.get("xp_ip") or self.settings.get("xp_ip", "127.0.0.1")
        xpApiPort = int(tel.get("xp_api_port") or self.settings.get("xp_api_port", 8086))

        def onPickCommand(cmdName: str) -> None:
            """Assign the selected X-Plane command to the active key's `xp_command` action."""
            self.xpCmdVar.set(cmdName)
            self.actionTypeVar.set(ACTION_LABELS["xp_command"])
            self._show_action_fields("xp_command")
            self._on_inspector_change()
            self._set_status(f"Assigned X-Plane command '{cmdName}' to Key #{self.selectedKey}")

        def onUpdated(newCatalog: Dict[str, Any]) -> None:
            """Refresh cached catalog metadata after a live API sync or offline import."""
            self.datarefCatalog = newCatalog
            self._update_dataref_cache_label()
            self._refresh_sim_datarefs()

        DatarefBrowserDialog(
            self.root,
            catalog=self.datarefCatalog,
            xpIp=xpIp,
            xpApiPort=xpApiPort,
            backupsDir=self.backupsDir,
            browserMode="command",
            onSelect=onPickCommand,
            onCatalogUpdated=onUpdated,
        )

    def _browse_writable_dataref(self) -> None:
        """Open the X-Plane browser filtered to writable datarefs for a UDP `DREF` write action."""
        tel = self.profile.get("telemetry", {})
        xpIp = tel.get("xp_ip") or self.settings.get("xp_ip", "127.0.0.1")
        xpApiPort = int(tel.get("xp_api_port") or self.settings.get("xp_api_port", 8086))

        def onPickWritable(datarefName: str) -> None:
            """Assign the selected writable dataref to the active key's `xp_dataref` action."""
            self.xpDrefVar.set(datarefName)
            self.actionTypeVar.set(ACTION_LABELS["xp_dataref"])
            self._show_action_fields("xp_dataref")
            self._on_inspector_change()
            self._set_status(f"Assigned writable dataref '{datarefName}' to Key #{self.selectedKey}")

        def onUpdated(newCatalog: Dict[str, Any]) -> None:
            """Refresh cached catalog metadata after a live API sync or offline import."""
            self.datarefCatalog = newCatalog
            self._update_dataref_cache_label()
            self._refresh_sim_datarefs()

        DatarefBrowserDialog(
            self.root,
            catalog=self.datarefCatalog,
            xpIp=xpIp,
            xpApiPort=xpApiPort,
            backupsDir=self.backupsDir,
            browserMode="dataref",
            writableOnly=True,
            onSelect=onPickWritable,
            onCatalogUpdated=onUpdated,
        )

    def _pick_key_asset(self) -> None:
        """Select a default key image from the `assets/` thumbnail picker."""
        dlg = AssetPickerDialog(self.root)
        if dlg.selectedPath:
            self.imgPathVar.set(dlg.selectedPath)
            self._on_inspector_change()

    def _browse_key_image(self) -> None:
        """Import a static or animated image from disk into `assets/` and assign it to the key."""
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Select Button Image (Static or Animated)",
            filetypes=[("Images", "*.png *.gif *.webp *.apng *.jpg *.jpeg *.bmp"), ("All Files", "*.*")],
        )
        if not path:
            return
        try:
            rel = import_asset(path, assetsDir=DEFAULT_ASSETS_DIR)
        except Exception as exc:
            messagebox.showerror("Image Import Error", str(exc), parent=self.root)
            return
        self.imgPathVar.set(rel)
        self._on_inspector_change()

    def _clear_key_image(self) -> None:
        """Clear the default image assigned to the selected key."""
        self.imgPathVar.set("")
        self._on_inspector_change()

    # --- States Editor ---
    def _update_dataref_cache_label(self) -> None:
        """Update the cached dataref count and source indicator under the dataref entry."""
        if not hasattr(self, "drCacheLbl"):
            return
        count = len(self.datarefCatalog.get("datarefs", []))
        src = self.datarefCatalog.get("source") or "built-in defaults"
        self.drCacheLbl.configure(text=f"Catalog: {count:,} datarefs ({src})")

    def _open_dataref_browser(self, assignToKey: bool = True) -> None:
        """Open the searchable X-Plane Datarefs & Commands browser dialog."""
        tel = self.profile.get("telemetry", {})
        xpIp = tel.get("xp_ip") or self.settings.get("xp_ip", "127.0.0.1")
        xpApiPort = int(tel.get("xp_api_port") or self.settings.get("xp_api_port", 8086))

        def onPick(datarefName: str) -> None:
            """Assign the chosen dataref to the currently selected key."""
            if assignToKey:
                self.datarefVar.set(datarefName)
                btn = self._ensure_button(self.selectedKey)
                if btn["mode"] == "write_only":
                    btn["mode"] = "stateful"
                    self.modeVar.set(MODE_LABELS["stateful"])
                self._on_inspector_change()
                self.inspectorNb.select(1)
                self._set_status(f"Assigned dataref '{datarefName}' to Key #{self.selectedKey}")

        def onUpdated(newCatalog: Dict[str, Any]) -> None:
            """Refresh studio state when the cached dataref catalog is updated."""
            self.datarefCatalog = newCatalog
            self._update_dataref_cache_label()
            self._refresh_sim_datarefs()
            self._set_status(f"Updated X-Plane catalog: {len(newCatalog.get('datarefs', [])):,} datarefs cached")

        DatarefBrowserDialog(
            self.root,
            catalog=self.datarefCatalog,
            xpIp=xpIp,
            xpApiPort=xpApiPort,
            backupsDir=self.backupsDir,
            onSelect=onPick if assignToKey else None,
            onCatalogUpdated=onUpdated,
        )

    def _apply_dataref_preset(self, _event=None) -> None:
        """Assign the selected quick-pick X-Plane dataref to the current key."""
        chosen = self.drPresetVar.get()
        for label, ref in COMMON_XPLANE_DATAREFS:
            if label == chosen:
                self.datarefVar.set(ref)
                self._on_inspector_change()
                break

    def _apply_scale_preset(self, _event=None) -> None:
        """Apply a selected dataref value scaling preset (e.g. ÷100 for COM/NAV frequencies)."""
        chosen = self.drScalePresetVar.get()
        for label, scaleVal in DATAREF_SCALE_PRESETS:
            if label == chosen:
                self.drScaleVar.set(f"{scaleVal:g}")
                self._on_inspector_change()
                break

    # --- Per-State LED Colors Editor ---
    def _refresh_led_states_list(self, ledCfg: Dict[str, Any]) -> None:
        """Repopulate the LED per-state colors listbox and load the active entry into its editor."""
        self.ledStatesList.delete(0, "end")
        stateColors = ledCfg.get("state_colors") or {}
        keys = list(stateColors.keys())
        for stateKey in keys:
            hexColor = rgb_to_hex(stateColors[stateKey])
            self.ledStatesList.insert("end", f"{stateKey}  ->  {hexColor}")

        if keys:
            if self.selectedLedStateKey not in stateColors:
                self.selectedLedStateKey = keys[0]
            selIdx = keys.index(self.selectedLedStateKey)
            self.ledStatesList.selection_set(selIdx)
            self.ledStKeyVar.set(self.selectedLedStateKey)
            self.ledStColorPicker.set_rgb(stateColors[self.selectedLedStateKey])
        else:
            self.selectedLedStateKey = None
            self.ledStKeyVar.set("")

    def _on_led_state_select(self, _event=None) -> None:
        """Load the clicked LED state color entry into the match-value and color picker controls."""
        sel = self.ledStatesList.curselection()
        if not sel:
            return
        btn = self._get_button(self.selectedKey)
        if not btn:
            return
        stateColors = btn.get("led", {}).get("state_colors") or {}
        keys = list(stateColors.keys())
        idx = sel[0]
        if 0 <= idx < len(keys):
            self.selectedLedStateKey = keys[idx]
            prevSup = self._suppressInspector
            self._suppressInspector = True
            try:
                self.ledStKeyVar.set(self.selectedLedStateKey)
                self.ledStColorPicker.set_rgb(stateColors[self.selectedLedStateKey])
            finally:
                self._suppressInspector = prevSup

    def _on_led_state_color_change(self) -> None:
        """Update the selected LED state's color when changed in the color picker."""
        if self._suppressInspector or not self.selectedLedStateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        ledCfg = btn.setdefault("led", {})
        stateColors = ledCfg.setdefault("state_colors", {})
        if self.selectedLedStateKey not in stateColors:
            return
        stateColors[self.selectedLedStateKey] = self.ledStColorPicker.get_rgb()
        self._set_dirty(True)
        self._refresh_led_states_list(ledCfg)
        self._refresh_deck_canvas()
        self._refresh_raw_json()

    def _add_led_state(self) -> None:
        """Prompt for a dataref match value (or comma-separated values) and add an LED color rule."""
        val = simpledialog.askstring(
            "Add LED State Color",
            "Dataref value(s) to match (e.g. 1.0, 2.0, 1.0, 2.0, on, fallback):",
            parent=self.root,
        )
        if not val:
            return
        stateKey = val.strip()
        if not stateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        ledCfg = btn.setdefault("led", {})
        ledCfg["enabled"] = True
        stateColors = ledCfg.setdefault("state_colors", {})
        picked = colorchooser.askcolor(color=rgb_to_hex(self.ledStColorPicker.get_rgb()), title=f"LED Color for '{stateKey}'", parent=self.root)
        rgb = list(hex_to_rgb(picked[1])) if (picked and picked[1]) else self.ledStColorPicker.get_rgb()
        stateColors[stateKey] = rgb
        self.selectedLedStateKey = stateKey
        self._set_dirty(True)
        self._refresh_inspector()
        self._refresh_deck_canvas()

    def _rename_led_state(self) -> None:
        """Rename the selected LED state's match value while preserving entry order."""
        if not self.selectedLedStateKey:
            return
        newKey = self.ledStKeyVar.get().strip()
        if not newKey or newKey == self.selectedLedStateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        ledCfg = btn.setdefault("led", {})
        stateColors = ledCfg.setdefault("state_colors", {})
        if newKey in stateColors:
            messagebox.showwarning("Exists", f"LED state '{newKey}' already exists.", parent=self.root)
            return
        ledCfg["state_colors"] = {(newKey if k == self.selectedLedStateKey else k): v for k, v in stateColors.items()}
        self.selectedLedStateKey = newKey
        self._set_dirty(True)
        self._refresh_inspector()
        self._refresh_deck_canvas()

    def _del_led_state(self) -> None:
        """Remove the selected LED state color rule from the active key."""
        if not self.selectedLedStateKey:
            return
        btn = self._get_button(self.selectedKey)
        stateColors = (btn.get("led") or {}).get("state_colors") if btn else None
        if not stateColors or self.selectedLedStateKey not in stateColors:
            return
        del stateColors[self.selectedLedStateKey]
        self.selectedLedStateKey = None
        self._set_dirty(True)
        self._refresh_inspector()
        self._refresh_deck_canvas()

    def _preview_selected_led_state(self) -> None:
        """Apply the selected LED state's value to the feedback simulator to preview its LED color."""
        if not self.selectedLedStateKey:
            return
        btn = self._get_button(self.selectedKey)
        if not btn:
            return
        dataref = btn.get("dataref", "").strip()
        if not dataref:
            messagebox.showinfo("No Dataref", "Assign a dataref to this key first to simulate live LED colors.", parent=self.root)
            return
        stateKey = self.selectedLedStateKey
        if stateKey == "fallback":
            self.simValues[dataref] = -9999.0
        else:
            firstTok = parse_led_match_values(stateKey)[0]
            try:
                self.simValues[dataref] = float(firstTok)
            except ValueError:
                self.simValues[dataref] = 1.0 if firstTok.lower() in ("on", "true") else 0.0
        self.simModeVar.set(True)
        self.simDatarefVar.set(dataref)
        self.simValueVar.set(str(self.simValues[dataref]))
        self._refresh_deck_canvas()

    def _refresh_states_list(self, btn: Dict[str, Any]) -> None:
        """Repopulate the feedback states listbox and load the active state into the sub-editor."""
        self.statesList.delete(0, "end")
        states = btn.get("states") or {}
        keys = list(states.keys())
        for stateKey in keys:
            st = states[stateKey]
            animTag = ""
            if st.get("image"):
                resolvedPath = resolve_project_path(st["image"])
                if resolvedPath and resolvedPath.exists():
                    try:
                        info = inspect_image(resolvedPath)
                        animTag = f" [GIF {info['n_frames']}f]" if info["is_animated"] else " [img]"
                    except Exception:
                        animTag = " [err]"
                else:
                    animTag = " [missing!]"
            lblShort = st.get("label", "").replace("\n", " ")[:16]
            self.statesList.insert("end", f"{stateKey}  —  {lblShort}{animTag}")

        if keys:
            if self.selectedStateKey not in states:
                self.selectedStateKey = keys[0]
            selIdx = keys.index(self.selectedStateKey)
            self.statesList.selection_set(selIdx)
            self._load_state_into_editor(self.selectedStateKey, states[self.selectedStateKey])
        else:
            self.selectedStateKey = None
            self.stKeyVar.set("")
            self.stLabelText.delete("1.0", "end")
            self.stImgVar.set("")
            self.stImgPreview.show_message("No\nStates")
            self.stImgMetaLbl.configure(text="Click '+ Add' to define feedback states.")

    def _load_state_into_editor(self, stateKey: str, stateDict: Dict[str, Any]) -> None:
        """Load a single state's label, colors, image path, and preview into the state editor."""
        prevSup = self._suppressInspector
        self._suppressInspector = True
        try:
            self.stKeyVar.set(stateKey)
            self.stLabelText.delete("1.0", "end")
            self.stLabelText.insert("1.0", stateDict.get("label", ""))
            self.stBgPicker.set_rgb(stateDict.get("bg", [42, 46, 56]))
            self.stFgPicker.set_rgb(stateDict.get("fg", [240, 244, 250]))
            imgPath = stateDict.get("image") or ""
            self.stImgVar.set(imgPath)
            self.stFpsVar.set(stateDict.get("animation_fps", 10))
            self._update_img_preview(
                self.stImgPreview,
                self.stImgMetaLbl,
                imgPath,
                stateDict.get("animation_fps", 10),
                tuple(stateDict.get("bg", [42, 46, 56])),
            )
        finally:
            self._suppressInspector = prevSup

    def _on_state_select(self, _event=None) -> None:
        """Load whichever feedback state row was clicked in the states listbox."""
        sel = self.statesList.curselection()
        if not sel:
            return
        btn = self._get_button(self.selectedKey)
        if not btn:
            return
        keys = list((btn.get("states") or {}).keys())
        idx = sel[0]
        if 0 <= idx < len(keys):
            self.selectedStateKey = keys[idx]
            self._load_state_into_editor(self.selectedStateKey, btn["states"][self.selectedStateKey])

    def _on_state_field_change(self, _event=None) -> None:
        """Commit edits made in the selected feedback state's sub-editor."""
        if self._suppressInspector or not self.selectedStateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        states = btn.setdefault("states", {})
        if self.selectedStateKey not in states:
            return
        try:
            fps = max(1, min(60, int(self.stFpsVar.get())))
        except (ValueError, tk.TclError):
            fps = 10
        imgStr = self.stImgVar.get().strip() or None
        states[self.selectedStateKey] = {
            "label": self.stLabelText.get("1.0", "end-1c"),
            "image": imgStr,
            "bg": self.stBgPicker.get_rgb(),
            "fg": self.stFgPicker.get_rgb(),
            "animation_fps": fps,
        }
        self._update_img_preview(
            self.stImgPreview,
            self.stImgMetaLbl,
            imgStr or "",
            fps,
            tuple(states[self.selectedStateKey]["bg"]),
        )
        self._set_dirty(True)
        self._refresh_deck_canvas()
        self._refresh_raw_json()

    def _add_state(self) -> None:
        """Prompt for a dataref match value and add a new feedback state to the selected key."""
        val = simpledialog.askstring("Add Feedback State", "Dataref value to match (e.g. 0.0, 1.0, 2.0, on, off, fallback):", parent=self.root)
        if not val:
            return
        stateKey = val.strip()
        if not stateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        if btn["mode"] == "write_only":
            btn["mode"] = "stateful"
        btn.setdefault("states", {})[stateKey] = normalize_state_entry(
            {"label": btn["label"] or stateKey, "bg": btn["bg"], "fg": btn["fg"], "image": None}
        )
        self.selectedStateKey = stateKey
        self._set_dirty(True)
        self._refresh_inspector()
        self._refresh_deck_canvas()

    def _dup_state(self) -> None:
        """Duplicate the selected feedback state under a new match key."""
        if not self.selectedStateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        val = simpledialog.askstring("Duplicate State", "New match value:", initialvalue=f"{self.selectedStateKey}_copy", parent=self.root)
        if not val:
            return
        stateKey = val.strip()
        if not stateKey:
            return
        btn["states"][stateKey] = copy.deepcopy(btn["states"][self.selectedStateKey])
        self.selectedStateKey = stateKey
        self._set_dirty(True)
        self._refresh_inspector()

    def _del_state(self) -> None:
        """Delete the currently selected feedback state from the active key."""
        if not self.selectedStateKey:
            return
        btn = self._get_button(self.selectedKey)
        if not btn or self.selectedStateKey not in btn.get("states", {}):
            return
        del btn["states"][self.selectedStateKey]
        self.selectedStateKey = None
        self._set_dirty(True)
        self._refresh_inspector()
        self._refresh_deck_canvas()

    def _rename_state(self) -> None:
        """Rename the selected feedback state's match key while preserving state order."""
        if not self.selectedStateKey:
            return
        newKey = self.stKeyVar.get().strip()
        if not newKey or newKey == self.selectedStateKey:
            return
        btn = self._ensure_button(self.selectedKey)
        states = btn["states"]
        if newKey in states:
            messagebox.showwarning("Exists", f"State '{newKey}' already exists.", parent=self.root)
            return
        btn["states"] = {(newKey if k == self.selectedStateKey else k): v for k, v in states.items()}
        self.selectedStateKey = newKey
        self._set_dirty(True)
        self._refresh_inspector()
        self._refresh_deck_canvas()

    def _preview_selected_state(self) -> None:
        """Inject the selected state's match value into the feedback simulator to preview it live."""
        if not self.selectedStateKey:
            return
        btn = self._get_button(self.selectedKey)
        if not btn:
            return
        dataref = btn.get("dataref", "").strip()
        if not dataref:
            messagebox.showinfo("No Dataref", "Assign a dataref to this key first to simulate live state matching.", parent=self.root)
            return
        stateKey = self.selectedStateKey
        if stateKey == "fallback":
            self.simValues[dataref] = -9999.0
        else:
            try:
                self.simValues[dataref] = float(stateKey)
            except ValueError:
                self.simValues[dataref] = 1.0 if stateKey.lower() in ("on", "true") else 0.0
        self.simModeVar.set(True)
        self.simDatarefVar.set(dataref)
        self.simValueVar.set(str(self.simValues[dataref]))
        self._refresh_deck_canvas()

    def _pick_state_asset(self) -> None:
        """Pick an image from `assets/` for the currently selected feedback state."""
        if not self.selectedStateKey:
            return
        dlg = AssetPickerDialog(self.root)
        if dlg.selectedPath:
            self.stImgVar.set(dlg.selectedPath)
            self._on_state_field_change()
            self._refresh_inspector()

    def _browse_state_image(self) -> None:
        """Import an image from disk into `assets/` and assign it to the selected feedback state."""
        if not self.selectedStateKey:
            return
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Select State Image (Static or Animated)",
            filetypes=[("Images", "*.png *.gif *.webp *.apng *.jpg *.jpeg *.bmp"), ("All Files", "*.*")],
        )
        if not path:
            return
        try:
            rel = import_asset(path, assetsDir=DEFAULT_ASSETS_DIR)
        except Exception as exc:
            messagebox.showerror("Image Import Error", str(exc), parent=self.root)
            return
        self.stImgVar.set(rel)
        self._on_state_field_change()
        self._refresh_inspector()

    def _clear_state_image(self) -> None:
        """Remove the image assigned to the currently selected feedback state."""
        if not self.selectedStateKey:
            return
        self.stImgVar.set("")
        self._on_state_field_change()
        self._refresh_inspector()

    def _upload_anim_for_state(self) -> None:
        """Launch the Animation Uploader pre-targeted to the currently selected feedback state."""
        self._open_anim_uploader(defaultState=self.selectedStateKey or "2.0")

    def _open_anim_uploader(self, defaultState: Optional[str] = None) -> None:
        """Open `AnimationUploaderDialog` and wire up key/state assignment on import."""
        btn = self._get_button(self.selectedKey)
        states = list((btn.get("states") or {}).keys()) if btn else []

        def onImported(relPath: str, mode: str, stateVal: Optional[str], fps: int) -> None:
            """Assign an imported or newly built animation asset to the chosen target."""
            if mode == "key":
                targetBtn = self._ensure_button(self.selectedKey)
                targetBtn["image"] = relPath
                targetBtn["animation_fps"] = fps
                self._set_dirty(True)
                self._deckImages.clear()
                self._refresh_after_key_edit()
                self._set_status(f"Assigned animated image '{relPath}' to Key #{self.selectedKey}")
            elif mode == "state" and stateVal:
                targetBtn = self._ensure_button(self.selectedKey)
                if targetBtn["mode"] == "write_only":
                    targetBtn["mode"] = "stateful"
                st = targetBtn.setdefault("states", {}).get(stateVal)
                if st:
                    st["image"] = relPath
                    st["animation_fps"] = fps
                else:
                    targetBtn["states"][stateVal] = normalize_state_entry(
                        {"label": targetBtn["label"] or stateVal, "image": relPath, "bg": targetBtn["bg"], "fg": targetBtn["fg"], "animation_fps": fps}
                    )
                self.selectedStateKey = stateVal
                self._set_dirty(True)
                self._deckImages.clear()
                self._refresh_after_key_edit()
                self.inspectorNb.select(1)
                self._set_status(f"Assigned '{relPath}' to Key #{self.selectedKey} state '{stateVal}'")
            else:
                self._set_status(f"Added animated asset to library: {relPath}")

        AnimationUploaderDialog(
            self.root,
            selectedKey=self.selectedKey,
            availableStates=states,
            defaultState=defaultState,
            onImport=onImported,
        )

    # --- Raw JSON Tab ---
    def _refresh_raw_json(self) -> None:
        """Render the selected key's dictionary into the Raw JSON text box."""
        btn = self._get_button(self.selectedKey)
        self.rawJsonText.delete("1.0", "end")
        if btn is not None:
            self.rawJsonText.insert("1.0", json.dumps(btn, indent=2))
        else:
            self.rawJsonText.insert("1.0", "{}")

    def _apply_raw_json(self) -> None:
        """Parse, validate, normalize, and apply the JSON typed in the Raw JSON tab."""
        raw = self.rawJsonText.get("1.0", "end-1c").strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            messagebox.showerror("Invalid JSON", f"Line {exc.lineno}, col {exc.colno}: {exc.msg}", parent=self.root)
            return
        if not isinstance(data, dict):
            messagebox.showerror("Invalid Key JSON", "Key JSON must be a JSON object (e.g. {\"label\": \"AP\"}).", parent=self.root)
            return
        if not data:
            self._clear_key()
            return
        self._current_page_layout()[str(self.selectedKey)] = normalize_button(data)
        self._set_dirty(True)
        self._refresh_after_key_edit()
        self._set_status(f"Applied JSON to Key #{self.selectedKey}")

    # --- Backups & Settings Dialogs ---
    def _open_backups_dialog(self) -> None:
        """Open the Flat-File Backup Manager dialog for inspecting and restoring snapshots."""
        def onRestored(destPath: Path, profile: Dict[str, Any]) -> None:
            """Reload the restored profile into the studio UI."""
            self.profilePath = destPath.resolve()
            self.profile = profile
            self.currentPage = profile.get("current_page", next(iter(profile["pages"].keys())))
            self.selectedStateKey = None
            self._deckImages.clear()
            self._set_dirty(False)
            self._refresh_all()
            self._set_status(f"Restored backup to {destPath.name}")

        def onNonProfileRestored(kind: str, destPath: Path) -> None:
            """Reload restored `settings.json` or `datarefs_cache.json` data into studio state."""
            if kind == "settings":
                self.settings = load_settings(DEFAULT_SETTINGS_PATH, backupsDir=self.backupsDir)
                self.backupsDir = resolve_project_path(self.settings["backups_dir"]) or DEFAULT_BACKUPS_DIR
                self.maxBackups = int(self.settings["max_backups"])
            elif kind == "datarefs":
                self.datarefCatalog = load_dataref_cache(DEFAULT_DATAREF_CACHE_PATH)
                self._update_dataref_cache_label()
            self._set_status(f"Restored {kind} backup to {destPath.name}")

        BackupManagerDialog(
            self.root,
            currentPath=self.profilePath,
            backupsDir=self.backupsDir,
            maxBackups=self.maxBackups,
            onRestore=onRestored,
            onNonProfileRestore=onNonProfileRestored,
        )

    def _open_settings_dialog(self) -> None:
        """Open `SettingsDialog`, save updated studio defaults, and sync changed network values."""
        dlg = SettingsDialog(self.root, self.settings)
        if not dlg.result:
            return
        self.settings.update(dlg.result)
        self.backupsDir = resolve_project_path(self.settings["backups_dir"]) or DEFAULT_BACKUPS_DIR
        self.maxBackups = int(self.settings["max_backups"])
        save_settings(self.settings, backupsDir=self.backupsDir)

        tel = self.profile.setdefault("telemetry", {})
        newTelValues = {
            "xp_ip": self.settings["xp_ip"],
            "xp_port": self.settings["xp_port"],
            "listen_port": self.settings["listen_port"],
            "xp_api_port": self.settings["xp_api_port"],
            "freq": self.settings["telemetry_freq"],
        }
        telChanged = any(tel.get(k) != v for k, v in newTelValues.items())
        if telChanged:
            tel.update(newTelValues)
            self._update_tel_summary()
            self._set_dirty(True)
        self._set_status("Settings saved to settings.json (backup created)")

    # --- Live Stream Deck Bridge & Hot-Reload ---
    def _start_bridge_process(self, profilePath: Path) -> bool:
        """Spawn `xpsd.py` with `profilePath` as a child process and update the toolbar button."""
        script = PROJECT_ROOT / "xpsd.py"
        try:
            self._bridgeProc = subprocess.Popen(
                [sys.executable, str(script), "--config", str(profilePath), "--debug"],
                cwd=str(PROJECT_ROOT),
            )
            self.runBtn.configure(text="Stop Bridge")
            return True
        except Exception as exc:
            messagebox.showerror("Launch Failed", str(exc), parent=self.root)
            return False

    def _send_to_streamdeck(self) -> None:
        """Save any pending edits and push the active profile live to the Stream Deck hardware.

        If `xpsd.py` is already running (launched by Studio or externally), writes a reload
        request and sends `SIGHUP` to hot-reload the config immediately without restarting.
        Otherwise, launches `xpsd.py` automatically with the active profile.
        """
        if self.dirty or not self.profilePath or not self.profilePath.exists():
            if not self._save_profile():
                return
        if not self.profilePath or not self.profilePath.exists():
            messagebox.showinfo("Save Profile", "Save the profile first before sending to the Stream Deck.", parent=self.root)
            return

        profileLabel = self.profile.get("name") or self.profilePath.name

        # 1. Hot-reload child bridge started by Studio
        if self._bridgeProc is not None and self._bridgeProc.poll() is None:
            if signal_bridge_reload(self.profilePath, pid=self._bridgeProc.pid):
                self._set_status(f"Sent '{profileLabel}' to Stream Deck (live reload)")
                return

        # 2. Hot-reload an externally started xpsd.py bridge if present
        externalBridge = find_running_bridge()
        if externalBridge is not None:
            if signal_bridge_reload(self.profilePath, pid=externalBridge["pid"]):
                self._set_status(f"Sent '{profileLabel}' to Stream Deck (reloaded PID {externalBridge['pid']})")
                return

        # 3. No bridge running yet -> start one immediately with the active profile
        if self._start_bridge_process(self.profilePath):
            self._set_status(f"Sent '{profileLabel}' to Stream Deck (started bridge)")

    def _toggle_bridge(self) -> None:
        """Start or stop the companion `xpsd.py` CLI hardware bridge subprocess."""
        if self._bridgeProc and self._bridgeProc.poll() is None:
            self._bridgeProc.terminate()
            self._bridgeProc = None
            self.runBtn.configure(text="Run Bridge")
            self._set_status("Stopped xpsd.py bridge.")
            return
        if self.dirty:
            if not messagebox.askyesno("Save First?", "Save current changes before launching xpsd.py?", parent=self.root):
                return
            if not self._save_profile():
                return
        if not self.profilePath or not self.profilePath.exists():
            messagebox.showinfo("Save Profile", "Save the profile first.", parent=self.root)
            return

        # Avoid spawning a duplicate bridge if an external xpsd.py is already holding the Stream Deck
        externalBridge = find_running_bridge()
        if externalBridge is not None:
            if signal_bridge_reload(self.profilePath, pid=externalBridge["pid"]):
                self._set_status(f"Reloaded existing xpsd.py bridge (PID {externalBridge['pid']}) with {self.profilePath.name}")
                return

        if self._start_bridge_process(self.profilePath):
            self._set_status(f"Started xpsd.py with {self.profilePath.name}")

    def _on_close(self) -> None:
        """Confirm unsaved changes, stop timers and any running bridge subprocess, and exit."""
        if not self._confirm_discard():
            return
        self._stop_hotkey_capture()
        if self._animAfterId is not None:
            try:
                self.root.after_cancel(self._animAfterId)
            except tk.TclError:
                pass
        if self._bridgeProc and self._bridgeProc.poll() is None:
            self._bridgeProc.terminate()
        self.root.destroy()


def main() -> None:
    """Parse CLI arguments and launch the XPSD Studio Tkinter main loop."""
    import argparse

    parser = argparse.ArgumentParser(description="XPSD Studio — Dark Tkinter Stream Deck Configurator")
    parser.add_argument("--config", type=str, default=None, help="Initial profile JSON to open")
    args = parser.parse_args()

    root = tk.Tk()
    XPSDStudioApp(root, initialProfile=args.config)
    root.mainloop()


if __name__ == "__main__":
    main()
