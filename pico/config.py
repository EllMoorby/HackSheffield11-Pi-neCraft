SSID = "Elliott"
PASSWORD = "Testing123"
SERVER_IP = "10.27.64.56"
SERVER_PORT = 6969

USERNAME = "hack1"
GAME = "minecraft"        # "minecraft" | "cs16" (sent in the handshake)
NO_DATA_S = 90

SW, SH = 160, 120         # must match server/main.py

# ---------- screen ----------
# "pack"  = Pico Display Pack, 1.14" 240x135 (this board)
# "pack2" = Pico Display Pack 2.0, 320x240
DISPLAY = "pack"
# The SW x SH frame is scaled by DISPLAY_SCALE (nearest neighbour), centred on
# the screen, then shifted by OFFSET_X / OFFSET_Y pixels (+x right, +y down).
# Parts pushed off the screen are clipped.
#   1.125 -> 180x135, fills the screen height (whole frame visible)
#   1.0   -> 160x120, pixel-exact but smaller
#   1.5   -> 240x180, fills the width but crops top/bottom
DISPLAY_SCALE = 1.125
OFFSET_X = 0
OFFSET_Y = 0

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
