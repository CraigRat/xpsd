import os
import time
import json
import threading
import socket
import struct
from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
import uinput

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

# --- Global State Framework Containers ---
CONFIG_PATH = "layout.json"
current_page = "MAIN"
dataref_cache = {}
deck_device = None
xp_net = XPlaneUDP()
PAGES = {}
vjoy = None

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
    """Generates visual key assets, prioritizing local state-specific images over canvas fonts."""
    width, height = get_deck_dimensions(deck)
    
    if custom_image_path and os.path.exists(custom_image_path):
        try:
            image = Image.open(custom_image_path).resize((width, height)).convert("RGB")
            return PILHelper.to_native_format(deck, image)
        except Exception as e:
            print(f"Failed to load image asset {custom_image_path}: {e}")

    # Fallback layout if image path is null or target file is missing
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
            raw_image_config = btn.get("image")
            
            # Resolve image configuration type (String, Dictionary or Null)
            img_on_path = None
            img_off_path = None
            if isinstance(raw_image_config, dict):
                img_on_path = raw_image_config.get("on")
                img_off_path = raw_image_config.get("off")
            elif isinstance(raw_image_config, str):
                img_on_path = raw_image_config
                img_off_path = raw_image_config

            if btn["type"] == "nav":
                bg = (0, 50, 150)
                img = render_key(deck_device, btn["label"], bg_color=bg, custom_image_path=img_off_path)
                
            elif btn["type"] == "toggle" and "dataref" in btn:
                is_active = dataref_cache.get(btn["dataref"], False)
                active_path = img_on_path if is_active else img_off_path
                
                bg = (0, 128, 0) if is_active else (40, 40, 40)
                status_text = f"{btn['label']}\n{'[ON]' if is_active else '[OFF]'}"
                
                img = render_key(deck_device, status_text, bg_color=bg, custom_image_path=active_path)
            else:
                img = render_key(deck_device, btn["label"], custom_image_path=img_off_path)
                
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
    
    if config["type"] == "nav" and state:
        current_page = config["target"]
        refresh_entire_deck()
        return
        
    if "vjoy" in config and config["vjoy"] in VJOY_MAP:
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
        
    print(f"Network backend monitoring {len(monitored_refs)} dynamic simulation points.")
    
    while True:
        if deck_device:
            incoming_data = xp_net.read_incoming_data()
            changed = False
            
            for ref_string in monitored_refs:
                if ref_string in incoming_data:
                    raw_val = incoming_data[ref_string]
                    
                    if "autopilot_mode" in ref_string:
                        is_active = (raw_val == 2)
                    else:
                        is_active = (raw_val > 0)
                        
                    if dataref_cache.get(ref_string) != is_active:
                        dataref_cache[ref_string] = is_active
                        changed = True
            if changed:
                refresh_entire_deck()
                
        time.sleep(0.02)

# --- Runtime Execution Core ---
def main():
    global deck_device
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
