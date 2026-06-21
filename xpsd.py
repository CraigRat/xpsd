import time
import threading
import socket
import struct
from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
import uinput

# --- X-Plane UDP Network Driver ---
class XPlaneUDP:
    def __init__(self, xp_ip="127.0.0.1", xp_port=49000, listen_port=49001):
        self.xp_address = (xp_ip, xp_port)
        self.listen_port = listen_port
        
        # Instantiate bidirectional UDP network socket
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", self.listen_port))
        self.sock.settimeout(0.5)
        
        self.datarefs = {}  # Map indices to Dataref strings

    def request_dataref(self, dataref_string, index, freq=10):
        """Sends an RREF packet subscription block commanding X-Plane to stream updates."""
        self.datarefs[index] = dataref_string
        
        # Format string spec: 4s (command), i (freq), i (index tracking ID), 400s (padded string block)
        cmd = b"RREF\x00"
        msg = struct.pack("<4sii400s", cmd, freq, index, dataref_string.encode('utf-8'))
        self.sock.sendto(msg, self.xp_address)

    def read_incoming_data(self):
        """Unpacks active floating-point packets sent from the simulator environment."""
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
            print(f"Network processing exception: {e}")
            
        return results

# --- Virtual Hardware Definition ---
ALL_VIRTUAL_BUTTONS = [uinput.BTN_0, uinput.BTN_1, uinput.BTN_2, uinput.BTN_3]
vjoy = uinput.Device(ALL_VIRTUAL_BUTTONS, name="StreamDeck-Virtual-Joystick")

# --- Application UI & State Mapping ---
current_page = "MAIN"
dataref_cache = {}
deck_device = None
xp_net = XPlaneUDP()

AP_MODE_REF = "sim/cockpit/autopilot/autopilot_mode"
FD_MODE_REF = "sim/cockpit2/autopilot/flight_director_mode"

PAGES = {
    "MAIN": {
        0: {"label": "AP", "type": "toggle", "dataref": AP_MODE_REF, "vjoy": uinput.BTN_0},
        1: {"label": "FD", "type": "toggle", "dataref": FD_MODE_REF, "vjoy": uinput.BTN_1},
        14: {"label": "Comms\n-->", "type": "nav", "target": "COMMS"}
    },
    "COMMS": {
        0: {"label": "COM1\nFlip", "type": "momentary", "vjoy": uinput.BTN_2},
        1: {"label": "NAV1\nFlip", "type": "momentary", "vjoy": uinput.BTN_3},
        14: {"label": "<--\nBack", "type": "nav", "target": "MAIN"}
    }
}

# --- Canvas Rendering Engine ---
def render_key(deck, label, bg_color=(40, 40, 40)):
    """Dynamically creates key bitmaps safely across multiple streamdeck library API versions."""
    geom = deck.key_image_format()
    
    # Version-agnostic fallback tracking for hardware dimensions
    width = geom.get("width") or geom.get("size_width")
    height = geom.get("height") or geom.get("size_height")
    if not width:
        width = getattr(geom, "width", getattr(geom, "size_width", 72))
        height = getattr(geom, "height", getattr(geom, "size_height", 72))

    image = Image.new("RGB", (width, height), bg_color)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default()
    except IOError:
        font = None
        
    draw.text((width / 2, height / 2), label, fill=(255, 255, 255), anchor="mm", align="center")
    return PILHelper.to_native_format(deck, image)

def refresh_entire_deck():
    """Wipes active key layout buffers and parses structural data arrays matching the page context."""
    global current_page, deck_device, dataref_cache
    if not deck_device:
        return
    page_layout = PAGES[current_page]
    
    for key_index in range(deck_device.key_count()):
        if key_index in page_layout:
            button_config = page_layout[key_index]
            if button_config["type"] == "nav":
                img = render_key(deck_device, button_config["label"], bg_color=(0, 50, 150))
            elif button_config["type"] == "toggle" and "dataref" in button_config:
                is_active = dataref_cache.get(button_config["dataref"], False)
                bg = (0, 128, 0) if is_active else (40, 40, 40)
                status_text = f"{button_config['label']}\n{'[ON]' if is_active else '[OFF]'}"
                img = render_key(deck_device, status_text, bg_color=bg)
            else:
                img = render_key(deck_device, button_config["label"])
            deck_device.set_key_image(key_index, img)
        else:
            blank_img = render_key(deck_device, "", bg_color=(0, 0, 0))
            deck_device.set_key_image(key_index, blank_img)

# --- Hardware Key Event Callbacks ---
def key_change_callback(deck, key, state):
    global current_page
    page_layout = PAGES[current_page]
    if key not in page_layout:
        return
    config = page_layout[key]
    
    if config["type"] == "nav" and state:
        current_page = config["target"]
        refresh_entire_deck()
        return
        
    if "vjoy" in config:
        vjoy.emit(config["vjoy"], 1 if state else 0)

# --- Background Telemetry Thread Loop ---
def dataref_listener():
    global deck_device, dataref_cache
    
    # Establish network listeners for tracked cockpit metrics
    xp_net.request_dataref(AP_MODE_REF, index=0, freq=10)
    xp_net.request_dataref(FD_MODE_REF, index=1, freq=10)
    
    while True:
        if deck_device:
            incoming_data = xp_net.read_incoming_data()
            changed = False
            
            if AP_MODE_REF in incoming_data:
                is_ap_on = incoming_data[AP_MODE_REF] == 2
                if dataref_cache.get(AP_MODE_REF) != is_ap_on:
                    dataref_cache[AP_MODE_REF] = is_ap_on
                    changed = True
                    
            if FD_MODE_REF in incoming_data:
                is_fd_on = incoming_data[FD_MODE_REF] > 0
                if dataref_cache.get(FD_MODE_REF) != is_fd_on:
                    dataref_cache[FD_MODE_REF] = is_fd_on
                    changed = True
            
            if changed:
                refresh_entire_deck()
                
        time.sleep(0.02)

# --- Main Runtime Routine ---
def main():
    global deck_device
    streamdecks = DeviceManager().enumerate()
    if not streamdecks:
        print("Hardware Initialization Error: Missing Elgato Stream Deck device interfaces.")
        return

    deck_device = streamdecks[0]
    deck_device.open()
    deck_device.reset()
    
    deck_device.set_key_callback(key_change_callback)
    refresh_entire_deck()
    
    net_thread = threading.Thread(target=dataref_listener, daemon=True)
    net_thread.start()
    
    print("Bridge connection live. Terminate program loop via Ctrl+C.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        deck_device.reset()
        deck_device.close()

if __name__ == "__main__":
    main()
