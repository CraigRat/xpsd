import os
import time
import json
import threading
import socket
import struct
import argparse
from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
import uinput

# --- Global State Framework Containers ---
CONFIG_PATH = "layout.json"
current_page = "MAIN"
dataref_cache = {}  
deck_device = None
PAGES = {}
vjoy = None
DEBUG_MODE = False  

# Linux Kernel input event type for keys/buttons is 1 (EV_KEY)
EV_KEY = 1

# Generate 256 virtual button event tuples starting at code 256 (BTN_0) up to 511 (BTN_255)
ALL_VIRTUAL_BUTTONS = tuple((EV_KEY, 256 + i) for i in range(256))

# Map string names "BTN_0" through "BTN_255" to their uinput event tuples
VJOY_MAP = {f"BTN_{i}": (EV_KEY, 256 + i) for i in range(256)}

# Initialize the virtual device with all 256 buttons available
vjoy = uinput.Device(ALL_VIRTUAL_BUTTONS, name="StreamDeck-Virtual-Joystick")

# --- X-Plane UDP Network Driver ---
class XPlaneUDP:
    def __init__(self, xp_ip="127.0.0.1", xp_port=49000, listen_port=49005):
        self.xp_address = (xp_ip, xp_port)
        self.listen_port = listen_port
        self.datarefs = {}
        
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", self.listen_port)) 
        self.sock.settimeout(0.5)

    def request_dataref(self, dataref_string, index, freq=10):
        self.datarefs[index] = dataref_string
        cmd = b"RREF\x00"
        encoded_string = dataref_string.encode('utf-8') + b"\x00"
        msg = struct.pack("<4sii400s", cmd, freq, index, encoded_string)
        if DEBUG_MODE:
            print(f"[DEBUG] Subscribed Dataref [{index}]: {dataref_string}")
        self.sock.sendto(msg, self.xp_address)

    def read_incoming_data(self):
        results = {}
        try:
            data, _ = self.sock.recvfrom(4096)
            if data.startswith(b"RREF"):
                payload = data[5:]
                num_values = len(payload) // 8
                for i in range(num_values):
                    chunk = payload[i*8 : (i+1)*8]
                    if len(chunk) == 8:
                        idx, val = struct.unpack("<if", chunk)
                        if idx in self.datarefs:
                            results[self.datarefs[idx]] = val
        except socket.timeout:
            pass  
        except Exception as e:
            print(f"Network processing error: {e}")
        return results

xp_net = XPlaneUDP()

def load_external_configuration(config_file):
    global PAGES, current_page, vjoy, CONFIG_PATH
    CONFIG_PATH = config_file
    if not os.path.exists(CONFIG_PATH):
        raise FileNotFoundError(f"Configuration profile layout file missing: {CONFIG_PATH}")
        
    with open(CONFIG_PATH, "r") as f:
        config_data = json.load(f)
        
    PAGES = config_data["pages"]
    current_page = config_data.get("current_page", "MAIN")
    aircraft = config_data.get("aircraft", "Generic Aircraft")
    
    required_vjoys = set()
    for page_name, layout in PAGES.items():
        for key_idx, btn in layout.items():
            if "vjoy" in btn and btn["vjoy"] in VJOY_MAP:
                required_vjoys.add(VJOY_MAP[btn["vjoy"]])
                
    if not required_vjoys:
        required_vjoys.add(uinput.BTN_0)
        
    vjoy = uinput.Device(list(required_vjoys), name="StreamDeck-Virtual-Joystick")
    print(f"Loaded Profile: '{aircraft}' ({len(PAGES)} pages).")

# --- Canvas Rendering Engine ---
def get_deck_dimensions(deck):
    geom = deck.key_image_format()
    width = geom.get("width") or geom.get("size_width") or getattr(geom, "width", 72)
    height = geom.get("height") or geom.get("size_height") or getattr(geom, "height", 72)
    return width, height

def render_key(deck, label, bg_color=(40, 40, 40), custom_image_path=None, led_config=None, is_active=False):
    width, height = get_deck_dimensions(deck)
    
    if custom_image_path and os.path.exists(custom_image_path):
        try:
            image = Image.open(custom_image_path).resize((width, height)).convert("RGB")
            return PILHelper.to_native_format(deck, image)
        except Exception as e:
            print(f"Failed to load image asset {custom_image_path}: {e}")

    image = Image.new("RGB", (width, height), bg_color)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default()
    except IOError:
        font = None
        
    # Draw Label (Shift text up slightly if LED bar is at bottom)
    text_y = (height / 2) - 4 if (led_config and led_config.get("position") == "bottom") else (height / 2)
    draw.text((width / 2, text_y), label, fill=(255, 255, 255), anchor="mm", align="center")

    # Draw LED Indicator Bar if configured
    if led_config:
        led_h = led_config.get("height", 8)
        color = tuple(led_config.get("color_on", [0, 255, 0])) if is_active else tuple(led_config.get("color_off", [50, 50, 50]))
        margin = 6
        
        if led_config.get("position") == "bottom":
            y0 = height - led_h - 4
            y1 = height - 4
        else: # Top
            y0 = 4
            y1 = 4 + led_h
            
        draw.rectangle([margin, y0, width - margin, y1], fill=color)

    return PILHelper.to_native_format(deck, image)

def refresh_entire_deck():
    global current_page, deck_device, dataref_cache
    if not deck_device:
        return
    page_layout = PAGES.get(current_page, {})
    
    for key_index in range(deck_device.key_count()):
        str_key = str(key_index)
        
        if str_key in page_layout:
            btn = page_layout[str_key]
            mode = btn.get("mode", "write_only")
            bg_tuple = tuple(btn.get("bg", [40, 40, 40]))
            
            label = btn.get("label", "")
            led_config = None
            is_active = False
            
            # Extract image path safely (ensure string type)
            image_path = btn.get("image")
            if not isinstance(image_path, str):
                image_path = None

            # MODE 1: Read-Only Status Display
            if mode == "read_only":
                raw_val = dataref_cache.get(btn.get("dataref"), 0.0)
                fmt = btn.get("label_format", "{val}")
                label = fmt.format(val=raw_val)

            # MODE 2: Toggle Button with LED Indicator
            elif mode == "toggle_led":
                raw_val = dataref_cache.get(btn.get("dataref"))
                str_val = str(raw_val) if raw_val is not None else "0.0"
                led_config = btn.get("led", {})
                target_on = str(led_config.get("on_value", "1.0"))
                is_active = (str_val == target_on)

            # MODE 3: Write-Only
            elif mode == "write_only":
                pass

            img = render_key(deck_device, label, bg_color=bg_tuple, custom_image_path=image_path, led_config=led_config, is_active=is_active)
            deck_device.set_key_image(key_index, img)
        else:
            blank_img = render_key(deck_device, "", bg_color=(0, 0, 0))
            deck_device.set_key_image(key_index, blank_img)
            
# --- Physical Key Event Callbacks ---
def key_change_callback(deck, key, state):
    global current_page
    page_layout = PAGES.get(current_page, {})
    str_key = str(key)
    
    if str_key not in page_layout:
        return
    config = page_layout[str_key]
    mode = config.get("mode", "write_only")

    # Read-only buttons ignore presses
    if mode == "read_only":
        return

    if config.get("type") == "nav" and state:
        current_page = config["target"]
        refresh_entire_deck()
        return
        
    if "vjoy" in config and config["vjoy"] in VJOY_MAP:
        if DEBUG_MODE:
            print(f"[DEBUG] Emitting Virtual Button {config['vjoy']} -> {'DOWN' if state else 'UP'}")
        vjoy.emit(VJOY_MAP[config["vjoy"]], 1 if state else 0)

# --- Background Telemetry Loop ---
def dataref_listener():
    global deck_device, dataref_cache
    
    monitored_refs = set()
    for page_name, layout in PAGES.items():
        for key_idx, btn in layout.items():
            if btn.get("mode") in ["toggle_led", "read_only"] and btn.get("dataref"):
                monitored_refs.add(btn["dataref"])
                
    for index, ref_string in enumerate(monitored_refs):
        xp_net.request_dataref(ref_string, index=index, freq=10)
        
    while True:
        if deck_device:
            incoming_data = xp_net.read_incoming_data()
            changed = False
            
            for ref_string in monitored_refs:
                if ref_string in incoming_data:
                    raw_val = incoming_data[ref_string]
                    if dataref_cache.get(ref_string) != raw_val:
                        dataref_cache[ref_string] = raw_val
                        changed = True
            if changed:
                refresh_entire_deck()
                
        time.sleep(0.02)

def main():
    global deck_device, DEBUG_MODE
    
    parser = argparse.ArgumentParser(description="X-Plane Stream Deck Virtual Flight Controller Engine")
    parser.add_argument("--config", type=str, default="layout.json", help="Path to profile JSON layout file")
    parser.add_argument("--debug", action="store_true", help="Enable terminal trace logging")
    args = parser.parse_args()
    
    if args.debug:
        DEBUG_MODE = True
        print("[DEBUG] Diagnostic trace output initialized.")
        
    load_external_configuration(args.config)
    
    streamdecks = DeviceManager().enumerate()
    if not streamdecks:
        print("Hardware Error: Missing active Elgato Stream Deck device interfaces.")
        return

    deck_device = streamdecks[0]
    deck_device.open()
    deck_device.reset()
    
    deck_device.set_key_callback(key_change_callback)
    refresh_entire_deck()
    
    net_thread = threading.Thread(target=dataref_listener, daemon=True)
    net_thread.start()
    
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        deck_device.reset()
        deck_device.close()

if __name__ == "__main__":
    main()
