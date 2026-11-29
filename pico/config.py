SSID = "Elliott"
PASSWORD = "Testing123"
SERVER_IP = "10.27.64.56"
SERVER_PORT = 6969

USERNAME = "hack1"
GAME = "minecraft"        # "minecraft" | "cs16" (sent in the handshake)
NO_DATA_S = 90

SW, SH = 160, 120         # must match server/main.py

PIN_A, PIN_B, PIN_X, PIN_Y = 12, 13, 14, 15
HOLD_MS = 60

# Bitmask (A=1, B=2, X=4, Y=8) -> action
KEYMAPS = {
    "minecraft": {1: "look_up", 2: "look_down", 4: "break", 8: "place",
                  10: "jump", 3: "left", 12: "right", 5: "forward"},
    "cs16":      {1: "look_up", 2: "look_down", 4: "fire", 8: "reload",
                  10: "jump", 3: "left", 12: "right", 5: "forward"},
}
KEYMAP = KEYMAPS[GAME]
