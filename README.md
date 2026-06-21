X-Plane 12 Stream Deck Bridge for Linux

This project creates a bidirectional bridge between an Elgato Stream Deck and X-Plane 12 on Linux. It emulates a virtual USB joystick device using the Linux kernel uinput subsystem for input mappings while handling native, raw X-Plane UDP network packets (RREF) to dynamically update button backgrounds and status text using Pillow.
Hardware & OS Prerequisites

This guide is designed for Linux distributions (e.g., Arch Linux, Ubuntu) utilizing a Python virtual environment (venv).
1. Kernel Module Loading (Fixes "No such device")

The Linux kernel needs to have the uinput module loaded into memory to create virtual controllers.

To load the module immediately:
Bash

sudo modprobe uinput

To force the module to load automatically every time your system boots up:
Bash

sudo tee /etc/modules-load.d/uinput.conf << 'EOF'
uinput
EOF

2. Linux System Permissions (Fixes "Permission denied")

By default, the raw USB hardware nodes and virtual input streams are root-only. Run these commands to grant your local user profile access without using sudo:
Bash

# Create unified udev rules for Elgato hardware and uinput
sudo tee /etc/udev/rules.d/99-streamdeck-uinput.rules << 'EOF'
KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
SUBSYSTEMS=="usb", ATTRS{idVendor}=0fd9, MODE="0666", GROUP="input"
EOF

# Add your user to the input system group
sudo usermod -aG input $USER

    ⚠️ CRITICAL: You must log out of your Linux desktop session and log back in (or reboot) for these group assignment modifications to actively apply.

Installation & Environment Setup

Navigate to your target directory, initialize your isolated virtual environment, and install the required hardware wrappers and rendering dependencies:
Bash

# Clone or create your project workspace
mkdir -p ~/XPlane-StreamDeck && cd ~/XPlane-StreamDeck

# Set up and activate python venv
python3 -m venv xpsd
source xpsd/bin/activate

# Install essential dependencies
pip install python-uinput streamdeck Pillow


How to Bind Controls in X-Plane 12

Once your environment configurations match and your script executes successfully, wire the outputs straight into X-Plane's settings:

    Launch your bridge backend via: python xpsd.py. Your Stream Deck keys will instantly illuminate.

    Fire up X-Plane 12 and cross-navigate into Settings > Joystick.

    Under the devices tab array, select StreamDeck-Virtual-Joystick.

    Press a target physical key on your deck (e.g., the AP key).

    X-Plane will immediately highlight a new unmapped hardware signal. Allocate that input code string straight to your required operational command path:

        Button 0 (AP) → Map to command: sim/autopilot/servos_toggle

        Button 1 (FD) → Map to command: sim/autopilot/fdir_toggle

    Click Done and step back into the flight deck. Flipping aircraft panel buttons manually with your hardware or your mouse will now instantly synchronize status imagery back and forth.
