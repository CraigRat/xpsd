import os
import time
import json
import threading
import socket
import struct
import argparse  # Added for CLI flag parsing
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
DEBUG_MODE = False  # Global tracking flag for diagnostic logs

# --- Mapping String Configs to Linux uinput Constants ---
VJOY_MAP = {
    "BTN_0": uinput.BTN_0, "BTN_1": uinput.BTN_1, "BTN_2": uinput.BTN_2, "BTN_3": uinput.BTN_3,
    "BTN_4": uinput.BTN_4, "BTN_5": uinput.BTN_5, "BTN_6": uinput.BTN_6, "BTN_7": uinput.BTN_7,
}

# --- X-Plane UDP Network Driver ---
class XPlaneUDP:
    def __init__(self, xp_ip="127.0.0.1", xp_port=49000, listen_port=49001):
        self.xp_address = (xp_ip, xp_port)
        self.listen_port = listen_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", self.listen_port))
        self.sock.settimeout(0.5)
        self.datarefs = {}

    def request_dataref(self, dataref_string, index, freq=10):
        self.datarefs[index] = dataref_string
        cmd = b"RREF\x00"
        msg = struct.pack("<4sii400s", cmd, freq, index, dataref_string.encode('utf-8'))
        self.sock.sendto(msg, self.xp_address)
        if DEBUG_MODE:
            print(f"[DEBUG] Subscribed to Dataref [{index}]: {dataref_string}")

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

def load_external_configuration():
    global PAGES, current_page, vjoy
    if not os.path.exists(CONFIG_PATH):
        raise FileNotFoundError(f"Configuration profile layout file missing: {CONFIG_PATH}")
        
    with open(CONFIG_PATH, "r") as f:
        config_data = json.load(f)
        
    PAGES = config_data["pages"]
    current_page = config_data.get("current_page", "MAIN")
    
    required_vjoys = set()
    for page_name, layout in PAGES.items():
        for key_idx, btn in layout.items():
            if "vjoy" in btn and btn["vjoy"] in VJOY_MAP:
                required_vjoys.add(VJOY_MAP[btn["vjoy"]])
                
    if not required_vjoys:
        required_vjoys.add(uinput.BTN_0)
        
    vjoy = uinput.Device(list(required_vjoys), name="StreamDeck-Virtual-Joystick")
    print(f"Loaded {len(PAGES)} pages. Virtual joystick initialized with {len(required_vjoys)} buttons.")

# --- Canvas Rendering Engine ---
def get_deck_dimensions(deck):
    geom = deck.key_image_format()
    width = geom.get("width") or geom.get("size_width") or getattr(geom, "width", 72)
    height = geom.get("height") or geom.get("size_height") or getattr(geom, "height", 72)
    return width, height

def render_key(deck, label, bg_color=(40, 40, 40), custom_image_path=None):
    width, height = get_deck_dimensions(deck)
    
    if custom_image_path and os.path.exists(custom_image_path):
        try:
            image = Image.open(custom_image_path).resize((width, height)).convert("RGB")
            return PILHelper.to_native_format(deck, image)
        except Exception as e:
            print(f"Failed to load image asset {custom_image_path}: {e}")

    # Fallback layout
    image = Image.new("RGB", (width, height), bg_color)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default()
    except IOError:
        font = None
        
    draw.text((width / 2, height / 2), label, fill=(255, 255, 255), anchor="mm", align="center")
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
            states_config = btn.get("states", {})
            
            current_value = None
            if "dataref" in btn:
                current_value = dataref_cache.get(btn["dataref"])
            
            str_value = str(current_value) if current_value is not None else "0.0"
            
            # Match layout configs
            state_data = states_config.get(str_value)
            matched_via = "explicit"
            
            if not state_data:
                state_data = states_config.get("fallback", {})
                matched_via = "fallback"

            if DEBUG_MODE and "dataref" in btn:
                print(f"[DEBUG] Render Key {str_key} | Dataref: {btn['dataref']} | Raw Float: {current_value} | Matched State: '{str_value}' via {matched_via}")

            label = state_data.get("label", btn.get("label", ""))
            image_path = state_data.get("image")
            bg_list = state_data.get("bg", [40, 40, 40])
            bg_tuple = tuple(bg_list)

            img = render_key(deck_device, label, bg_color=bg_tuple, custom_image_path=image_path)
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
    
    if DEBUG_MODE:
        print(f"[DEBUG] Physical Key Action | Index: {str_key} | State: {'PRESSED' if state else 'RELEASED'} | Current Page: {current_page}")

    if config["type"] == "nav" and state:
        current_page = config["target"]
        if DEBUG_MODE:
            print(f"[DEBUG] Page Navigator Swapped Context Target -> {current_page}")
        refresh_entire_deck()
        return
        
    if "vjoy" in config and config["vjoy"] in VJOY_MAP:
        if DEBUG_MODE:
            print(f"[DEBUG] Emitting Linux Virtual Input Event -> {config['vjoy']} Value: {1 if state else 0}")
        vjoy.emit(VJOY_MAP[config["vjoy"]], 1 if state else 0)

# --- Background Telemetry Thread Loop ---
def dataref_listener():
    global deck_device, dataref_cache
    
    monitored_refs = set()
    for page_name, layout in PAGES.items():
        for key_idx, btn in layout.items():
            if "dataref" in btn and btn["dataref"]:
                monitored_refs.add(btn["dataref"])
                
    for index, ref_string in enumerate(monitored_refs):
        xp_net.request_dataref(ref_string, index=index, freq=10)
        
    print(f"Network backend scanning {len(monitored_refs)} raw dataref targets.")
    
    while True:
        if deck_device:
            incoming_data = xp_net.read_incoming_data()
            changed = False
            
            for ref_string in monitored_refs:
                if ref_string in incoming_data:
                    raw_val = incoming_data[ref_string]
                    
                    if dataref_cache.get(ref_string) != raw_val:
                        if DEBUG_MODE:
                            print(f"[DEBUG] Telemetry Delta | Dataref: {ref_string} | Old: {dataref_cache.get(ref_string)} -> New Live Float: {raw_val}")
                        dataref_cache[ref_string] = raw_val
                        changed = True
            if changed:
                refresh_entire_deck()
                
        time.sleep(0.02)

# --- Runtime Execution Core ---
def main():
    global deck_device, DEBUG_MODE
    
    # Configure command line argument processing 
    parser = argparse.ArgumentParser(description="X-Plane Stream Deck Virtual Flight Controller Engine")
    parser.add_argument("--debug", action="store_true", help="Enable terminal trace logging of network and hardware states")
    args = parser.parse_args()
    
    if args.debug:
        DEBUG_MODE = True
        print("[DEBUG] Diagnostic trace output initialized.")
        
    load_external_configuration()
    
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
