# XPSD - X-Plane Stream Deck Bridge for Linux

`xpsd` is a lightweight, asynchronous Python bridge that connects an **Elgato Stream Deck** directly to **X-Plane 12** on Linux. It translates hardware button presses into Linux virtual joystick inputs (`uinput`) while receiving live UDP telemetry (`RREF`) from X-Plane to update key displays and LED indicators dynamically.

---

## Features

* **3 Dynamic Button Modes**:
* `write_only`: Direct command execution (e.g., pitch trim up/down) without telemetry tracking.
* `toggle_led`: State-monitored toggle buttons with configurable top/bottom LED indicator bars.
* `read_only`: Real-time telemetry display (e.g., elevator trim values, flap angles).


* **Aircraft Profile System**: Easily load distinct JSON button layouts per aircraft using `--config`.
* **Dynamic uinput Driver**: Maps physical Stream Deck keys directly to Linux kernel virtual joystick devices.
* **Port Conflict Isolated**: Listens on UDP port `49005` to bypass native X-Plane loopback locks.

---

## Directory Structure
```text
xpsd/
├── xpsd.py            # Main Python bridge runtime
├── xpsd.sh            # Automated Linux launch script
├── layout.json        # Default layout configuration
├── python/            # Python virtual environment (venv)
├── profiles/          # Aircraft configuration profiles
│   ├── c172.json
│   └── b737.json
└── assets/            # Key icons and custom graphics
```
---

## System Requirements & Prerequisites

### 1. Linux Kernel Permissions (`uinput`)

`xpsd` uses `uinput` to act as a virtual game controller. Ensure your user has permissions to write to `/dev/uinput`:

```bash
# Add your user to the input group
sudo usermod -aG input $USER

# Configure udev rule for uinput permissions
echo 'KERNEL=="uinput", MODE="0660", GROUP="input", OPTIONS+="static_node=uinput"' | sudo tee /etc/udev/rules.d/99-uinput.rules

# Reload udev rules
sudo udevadm control --reload-rules && sudo udevadm trigger

```

*Note: You may need to log out and log back in for group changes to take effect.*

---

## Virtual Environment Setup

Set up the project virtual environment inside the `python/` subfolder:

```bash
# Navigate to project directory
cd ~/Projects/xpsd

# Create virtual environment in the 'python' folder
python3 -m venv python

# Activate virtual environment
source python/bin/activate

# Upgrade pip and install required dependencies
pip install --upgrade pip
pip install streamdeck pillow python-uinput

```

---

## X-Plane 12 Network Configuration

To allow `xpsd` and X-Plane 12 to talk over UDP local loopback, configure the following inside X-Plane:

1. Launch **X-Plane 12** and load into a flight deck.
2. Navigate to **Settings > Network**.
3. **Inbound Port**: Ensure **Port 49000** is set to accept incoming connections.
4. **Datarefs Output**: Open the **Datarefs Network Settings** window and add a client destination:
* **IP Address:** `127.0.0.1`
* **Port:** `49005`
* **Enabled:** Checked



---

## Configuration Profiles (`layout.json`)

Profiles define page layouts and button behavior. Button modes are structured as follows:

```json
{
  "aircraft": "Cessna 172",
  "current_page": "MAIN",
  "pages": {
    "MAIN": {
      "0": {
        "mode": "write_only",
        "label": "TRIM\nUP",
        "vjoy": "BTN_0",
        "bg": [40, 40, 40]
      },
      "1": {
        "mode": "toggle_led",
        "dataref": "sim/cockpit/autopilot/autopilot_mode",
        "vjoy": "BTN_1",
        "label": "AP ENG",
        "led": {
          "position": "bottom",
          "height": 10,
          "on_value": "2.0",
          "color_on": [0, 255, 0],
          "color_off": [60, 60, 60]
        }
      },
      "2": {
        "mode": "read_only",
        "dataref": "sim/cockpit2/controls/elevator_trim",
        "label_format": "TRIM\n{val:.2f}",
        "bg": [20, 20, 30]
      }
    }
  }
}

```

---

## How to Run

Make the bash launcher executable:

```bash
chmod +x xpsd.sh

```

### Launch Sequence

1. Start **X-Plane 12** and load into the cockpit.
2. Run `xpsd.sh` using your desired profile:

```bash
# Launch with default C172 profile
./xpsd.sh profiles/c172.json

# Launch with diagnostic trace logging enabled
./xpsd.sh profiles/c172.json --debug

```
