# XPSD — Stream Deck Controller & Studio for Linux

`xpsd` connects an **Elgato Stream Deck (5 × 3)** to **X-Plane 12**, other Linux games, and desktop tools. It translates physical key presses into direct X-Plane UDP commands (`CMND`) or writable datarefs (`DREF`), virtual joystick buttons or keyboard hotkeys (`uinput`), shell commands, or multi-page screen switches — with optional **repeat-while-held** — while receiving live UDP telemetry (`RREF`) from X-Plane to update scaled readouts, styled labels, multi-state LED indicator bars, and **static or animated images** (`GIF` / `WebP` / `APNG` / `PNG`).

The project includes **XPSD Studio** (`xpsd_gui.py`), a dark-themed Tkinter configuration builder with an interactive 5 × 3 Stream Deck emulator, one-click **Send to Deck** live hot-reload, screen/page manager, feedback state simulator, X-Plane 12 Web API dataref & command browser, animated image uploader/builder, and flat-file backup & corruption-recovery manager.

---

## Programs & Architecture

| File | Role |
| :--- | :--- |
| **`xpsd.py`** | CLI hardware bridge connecting the physical Stream Deck to X-Plane 12 UDP (`RREF` telemetry, `CMND` commands, `DREF` dataref writes), Linux `uinput` virtual inputs, repeat-while-held execution, TrueType font & animated key rendering, and `SIGHUP` live hot-reload. Also supports `--sync-datarefs` and `--recover`. |
| **`xpsd_gui.py`** | **XPSD Studio** — Dark Tkinter configurator with a 5 × 3 emulator, right-pinned **Send to Deck** live reload, per-key font & multi-state LED editors, dataref scaling, drag-and-drop key swapping, live feedback simulator, X-Plane API dataref/command browser, animated GIF builder/uploader, and backup manager. |
| **`xpsd_core.py`** | Shared library providing v1/v2 profile schema normalization, corruption detection and recovery, atomic JSON writes (`tempfile` + `fsync` + `os.replace`), timestamped backup rotation, bridge reload IPC helpers, button visual/LED/scale resolution, animated image utilities, and X-Plane Web API / `DataRefs.txt` catalog management. |
| **`xpsd.sh`** | Linux launcher script that auto-detects local virtualenvs (`python/`, `.venv/`, `venv/`) and starts the Studio GUI by default, the CLI bridge (`--cli`), or dataref sync (`--sync-datarefs`). |
| **`tests/test_xpsd_core.py`** | `unittest` suite covering schema normalization, backup/restore lifecycle, corrupted-config recovery, UDP `RREF`/`CMND`/`DREF` packets, repeat-while-held, live reload IPC, multi-state LEDs, dataref scaling, font styling, animated GIF handling, and X-Plane API v2/v1 sync. |

---

## Features

* **XPSD Studio (Dark Tkinter GUI)**:
  * Interactive **5 × 3 Stream Deck emulator** displaying keys `0–14`, active screen/page, styled text, scaled LED indicator bars, live animation previews, and binding badges (`BTN_*`, hotkeys, `XP CMD`, `DREF=*`/`TGL`/`HLD`, `CMD`, `-> PAGE`, `READ`, plus `↻` for repeat-while-held).
  * **Key Typography & Styling**: per-key **Font Size** (`6–48 px`, default `10`), **Bold**, **Italic**, and **Underline** controls rendered with system TrueType fonts (`DejaVuSans` / `LiberationSans` / `FreeSans`) on the hardware Stream Deck and previewed live on the emulator.
  * **Multi-State LED Indicator Bars**: configurable **Top / Bottom** placement, **Width (px)** (default `60`), **Height (px)** (default `8`), **Edge Offset (px)** (default `4`), comma-separated **On Value(s)** (`1.0, 2.0`), and **Per-State LED Colors** (including `fallback`) for multi-stage annunciators like Autopilot (`Off` / `FD` / `ENG`), flaps, or landing gear.
  * **Dataref Value Scaling & Offsets**: transform raw telemetry values via `raw × scale + offset` before label formatting and state/LED matching — accepts decimals (`0.001`) or fractions (`/1000`, `1/100`) with quick presets (`÷ 1000` for COM1 8.33 kHz `127000 → 127.000`, `÷ 100` for NAV / 25 kHz `11250 → 112.50`, `× 100` for ratios).
  * **Drag-and-Drop & Shortcuts**: drag keys to swap, right-click for Copy/Paste/Clear/Nav, keyboard shortcuts (`Ctrl+S/N/O/C/V`, `F5` / `Ctrl+Enter` to send to Stream Deck, `Delete`), and double-click page navigation.
  * **Feedback State Simulator**: preview X-Plane dataref states (`0.0`, `1.0`, `2.0`, custom floats), scaled readouts, and multi-state LED colors, and cycle key presses before launching the sim.
  * **X-Plane Datarefs & Commands Browser**: pull all loaded datarefs and commands from the **X-Plane 12 Local Web API** (`http://<ip>:8086/api/v2/...` with `/api/v1/` fallback and pagination) or import `Resources/plugins/DataRefs.txt` (plus sibling `Commands.txt`) offline. Cached in `datarefs_cache.json` with instant multi-token search and namespace/type/writable filters, and directly wired into **X-Plane Command** and **Write X-Plane Dataref** action pickers.
  * **Animated Image Uploader & Builder**: import animated `GIF`, `WebP`, or `APNG` assets into `assets/` with Stream Deck resize presets (`72×72`, `96×96`, `144×144`), or assemble multiple static frames into a new animated `.gif`.
  * **Send to Deck & Live Hot-Reload**: always-visible right-pinned **Send to Deck** button (or `F5` / `Ctrl+Enter`) saves pending edits and pushes the active profile live to `xpsd.py` via `SIGHUP` hot-reload (works with both Studio-launched and externally running bridges, or auto-starts the bridge if not yet running).
* **Built for X-Plane, Other Games & Desktop Tools**:
  * **Actions**: Virtual Joystick (`BTN_0`–`BTN_255`), Keyboard Hotkeys (`KEY_LEFTCTRL+KEY_M`, etc., with live key capture and `Escape` cancel), **X-Plane Command (`UDP CMND`)**, **Write X-Plane Dataref (`UDP DREF` — Set, Toggle, or Momentary)**, Shell Commands / Scripts, and Page Navigation (`nav`).
  * **Repeat While Held**: optional per-key **Repeat while held** checkbox with configurable **Delay (ms)** (default `300`) and **Every (ms)** interval (default `100`) so holding keys like Heading `+/-`, Course `+/-`, Altitude, or Pitch Trim repeats smoothly until released.
  * **Modes**: `write_only`, `toggle_led`, `stateful`, `read_only`, and `nav`.
  * **Starter Templates**: X-Plane Aircraft, Generic Game (vJoy/hotkeys), Desktop / Media Tools, and Blank.
  * **Telemetry Optional**: disable X-Plane UDP per profile for games and desktop tools, or point `xp_ip` at a remote X-Plane host on your LAN. Profiles using only X-Plane UDP actions do not require `/dev/uinput`.
* **Full Legacy Compatibility**: automatically reads and normalizes legacy v1 `layout.json`, `profiles/c172.json`, and `profiles/c208.json` formats.

---

## Directory Structure

```text
xpsd/
├── xpsd.py                 # CLI Stream Deck runtime bridge (UDP RREF/CMND/DREF, repeat, hot-reload)
├── xpsd_gui.py             # Dark Tkinter configuration studio (5x3 emulator, Send to Deck, uploader)
├── xpsd_core.py            # Shared schema normalization, recovery, backups, IPC, scaling & API utils
├── xpsd.sh                 # Linux launcher (Studio GUI by default, --cli for bridge, --sync-datarefs)
├── LICENSE                 # GNU General Public License v3.0
├── layout.json             # Default layout configuration
├── settings.json           # Saved studio defaults (auto-created with backups)
├── datarefs_cache.json     # Cached X-Plane datarefs & commands catalog (auto-created, gitignored)
├── profiles/               # Flat-file JSON profiles (c172.json tracked; custom profiles gitignored)
│   └── c172.json
├── assets/                 # Static & animated key icons (GIF / WebP / APNG / PNG)
├── backups/                # Automatic timestamped backups & quarantined corrupted files (gitignored)
└── tests/
    └── test_xpsd_core.py   # Unit & robustness test suite (27 tests)
```

---

## Prerequisites

### 1. Linux Kernel Permissions (`uinput`)

`xpsd` uses Linux `uinput` to emulate a virtual game controller and keyboard. Grant your user write access to `/dev/uinput`:

```bash
sudo usermod -aG input $USER
echo 'KERNEL=="uinput", MODE="0660", GROUP="input", OPTIONS+="static_node=uinput"' | sudo tee /etc/udev/rules.d/99-uinput.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

*Log out and back in for group changes to take effect.*

### 2. Python Dependencies

```bash
pip install streamdeck pillow python-uinput
```

Tkinter is included with standard Python 3 installations (on Debian/Ubuntu: `sudo apt install python3-tk`).

---

## How to Run

### Launch XPSD Studio (GUI — Default)

```bash
# Via launcher script (opens Studio GUI by default)
./xpsd.sh
./xpsd.sh profiles/c172.json

# Or directly
python3 xpsd_gui.py
python3 xpsd_gui.py --config profiles/c172.json
```

### Launch the CLI Bridge

```bash
# Launch with default C172 profile
./xpsd.sh --cli
./xpsd.sh --cli profiles/c172.json

# Launch with diagnostic trace logging enabled (implies --cli)
./xpsd.sh profiles/c172.json --debug

# Auto-recover from the newest valid backup if the profile JSON is corrupted (implies --cli)
./xpsd.sh profiles/c172.json --recover

# Or directly via Python
python3 xpsd.py --config profiles/c208.json --debug --recover

# Show launcher options
./xpsd.sh --help
```

### Sync X-Plane 12 Datarefs & Commands

```bash
# Pull all datarefs & commands from X-Plane 12 Local Web API into datarefs_cache.json
./xpsd.sh --sync-datarefs
./xpsd.sh --sync-datarefs --api-url http://127.0.0.1:8086

# Or directly
python3 xpsd.py --sync-datarefs --api-url http://127.0.0.1:8086
```

---

## X-Plane 12 Network Configuration

1. Launch **X-Plane 12** and load into a flight deck.
2. Navigate to **Settings > Network**.
3. **Inbound Port**: Ensure **Port 49000** is set to accept incoming connections.
4. **Datarefs Output**: Add destination `127.0.0.1` (or your Linux machine's LAN IP), port `49005`, enabled.

`xpsd.py` binds its UDP listener on `0.0.0.0:<listen_port>`, sends 413-byte `RREF\0` subscriptions, transmits `CMND\0` commands and 509-byte `DREF\0` writable dataref packets directly to X-Plane's inbound UDP port (`xp_port`, default `49000`), automatically retries initial subscriptions every 15 seconds if started before X-Plane finishes loading, and sends `freq=0` unsubscriptions on clean shutdown.

*(Default IPs, ports, and backup retention can be edited in Studio under **Settings** and are stored in `settings.json` with automatic backups.)*

---

## Robustness, Backups & Corruption Recovery

XPSD is designed to never silently lose user configurations or crash on malformed files:

* **Atomic Flat-File Writes**: every profile, settings, and cache save writes to a temporary file, calls `os.fsync()`, and atomically replaces the target with `os.replace()`.
* **Automatic Timestamped Backups**: before saving, restoring, or deleting, the existing file is copied to `backups/<name>__<YYYYMMDD_HHMMSS_fff>__<reason>.json`, keeping up to `max_backups` copies per file (default `25`).
* **Corrupted Profile Detection & Recovery**:
  * Truncated JSON, syntax errors, empty files, invalid UTF-8 bytes, and non-object JSON roots raise a descriptive `ConfigCorruptedError` (with line/column details) and automatically locate the newest valid backup (skipping any broken snapshots).
  * In **XPSD Studio**, opening a corrupted profile offers one-click recovery from the newest valid backup after quarantining the broken file as `<name>__<timestamp>__corrupted.json`.
  * In **CLI (`xpsd.py`)**, passing `--recover` performs the same quarantine-and-restore automatically; without `--recover`, `xpsd.py` exits cleanly with recovery instructions.
* **Resilient Settings & Dataref Cache**:
  * If `settings.json` is corrupted, XPSD quarantines it to `backups/`, logs a warning, and falls back to validated defaults. Invalid types or out-of-range ports (`1–65535`), frequencies (`1–60`), or counts are safely clamped/coerced.
  * If `datarefs_cache.json` is corrupted or has malformed fields, XPSD falls back to the built-in curated X-Plane 12 dataref list.
  * Restoring any backup validates its JSON structure first so a corrupted snapshot can never overwrite a working file.
* **Backup Manager**: click **Backups** in XPSD Studio to preview snapshots, create manual backups, or safely restore profiles, `settings.json`, or `datarefs_cache.json` (a `pre_restore` safety copy is always created first).

---

## Development & Testing

### Coding Conventions
* **Variables & Attributes**: `camelCase` across Python modules and tests (`currentPage`, `backupsDir`, `datarefCache`, `xpIp`, etc.).
* **Constants**: `UPPER_SNAKE_CASE` (`PROJECT_ROOT`, `SCHEMA_VERSION`, `DECK_COLS`, `PALETTE`).
* **JSON Schema Keys**: preserved in backward-compatible `snake_case` (`schema_version`, `current_page`, `label_format`, `xp_ip`, etc.) so all existing flat-file profiles and backups remain portable.

### Running the Test Suite

```bash
python3 -m unittest discover -s tests -v
```

---

## Disclaimer

This codebase is **AI-assisted** — portions of the implementation, refactoring, documentation, and test suite were generated or refined with the assistance of AI tools. While reviewed and tested, please inspect configurations, scripts, and system permissions (such as `/dev/uinput` udev rules and shell command actions) before use in your environment. This software is provided as-is without warranty of any kind.

---

## License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see the [LICENSE](LICENSE) file for the full license text.
