
import gc
import time
import socket
import network
import micropython
from machine import Pin
from picographics import PicoGraphics, DISPLAY_PICO_DISPLAY_2, PEN_RGB565
import binascii

gc.collect()

# ---------- display ----------
display = PicoGraphics(
    display=DISPLAY_PICO_DISPLAY_2,
    pen_type=PEN_RGB565
)

W, H = display.get_bounds()
fb = memoryview(display)

SW, SH = 160, 120
rx = bytearray(SW * SH * 2)
rxv = memoryview(rx)

@micropython.viper
def upscale(src: ptr16, dst: ptr16):
    for y in range(120):
        s = y * 160
        d0 = (y * 2) * 320
        d1 = d0 + 320

        for x in range(160):
            p = src[s + x]
            i = x * 2

            dst[d0 + i] = p
            dst[d0 + i + 1] = p
            dst[d1 + i] = p
            dst[d1 + i + 1] = p


print("bounds:", W, H, "fb bytes:", len(fb), "free:", gc.mem_free())

# ---------- network ----------
SSID = "Elliott"
PASSWORD = "Testing123"
SERVER_IP = "10.27.64.56"
SERVER_PORT = 6969
USERNAME = "hack1"
NO_DATA_S = 90

# ---------- buttons ----------
bA = Pin(12, Pin.IN, Pin.PULL_UP)
bB = Pin(13, Pin.IN, Pin.PULL_UP)
bX = Pin(14, Pin.IN, Pin.PULL_UP)
bY = Pin(15, Pin.IN, Pin.PULL_UP)

# Bitmask -> action
ACTIONS = {
    # Individual buttons
    1: "look_up",      # A
    2: "look_down",    # B
    4: "break",        # X
    8: "place",        # Y

    # Button combinations
    10: "jump",        # B + Y
    3: "left",         # A + B
    12: "right",       # X + Y
    5: "forward",      # A + X
}

HOLD_MS = 60

ctl = {
    "cand": "none",
    "since": 0,
    "cur": "none",
}

def read_mask():
    return (
        (1 - bA.value())
        | ((1 - bB.value()) << 1)
        | ((1 - bX.value()) << 2)
        | ((1 - bY.value()) << 3)
    )

def poll(sock):
    mask = read_mask()
    action = ACTIONS.get(mask, "none")
    now = time.ticks_ms()

    if action != ctl["cand"]:
        ctl["cand"] = action
        ctl["since"] = now
        return

    if (
        action != ctl["cur"]
        and time.ticks_diff(now, ctl["since"]) >= HOLD_MS
    ):
        ctl["cur"] = action
        try:
            sock.sendall(("act " + action + "\n").encode())
        except OSError:
            pass

# ---------- display helpers ----------
BG = display.create_pen(10, 10, 25)
FG = display.create_pen(230, 230, 240)

def status(msg):
    display.set_pen(BG)
    display.clear()
    display.set_pen(FG)
    display.text(msg, 10, 10, 300, scale=2)
    display.update()
    print(msg)

def draw_fps(value):
    s = str(value)
    w = display.measure_text(s, 2)
    x = W - w - 4

    display.set_pen(BG)
    display.rectangle(x - 2, 2, w + 4, 20)

    display.set_pen(FG)
    display.text(s, 30, 30, w + 4, scale=2)

def draw_crosshair():
    cx = W // 2
    cy = H // 2
    size = 7
    gap = 2

    display.set_pen(BG)

    # Dark outline for visibility
    display.line(cx - size - 1, cy, cx - gap + 1, cy)
    display.line(cx + gap - 1, cy, cx + size + 1, cy)
    display.line(cx, cy - size - 1, cx, cy - gap + 1)
    display.line(cx, cy + gap - 1, cx, cy + size + 1)

    display.set_pen(FG)

    # Crosshair
    display.line(cx - size, cy, cx - gap, cy)
    display.line(cx + gap, cy, cx + size, cy)
    display.line(cx, cy - size, cx, cy - gap)
    display.line(cx, cy + gap, cx, cy + size)


def draw_health(value):
    s = str(value)

    display.set_pen(display.create_pen(255,0,0))
    display.text(s, 60, 60, 40, scale=2)

# ---------- Wi-Fi ----------
def connect_wifi():
    network.WLAN(network.AP_IF).active(False)

    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)

    if not wlan.isconnected():
        wlan.connect(SSID, PASSWORD)

        start = time.time()
        while not wlan.isconnected() and time.time() - start < 15:
            time.sleep(0.2)

    return wlan.isconnected()

status("connecting wifi")

while not connect_wifi():
    status("no wifi, retrying")
    time.sleep(2)

status("wifi ok " + network.WLAN(network.STA_IF).ifconfig()[0])
time.sleep(1)

# ---------- frame protocol ----------
MAGIC = b"\xAA\x55\xAA\x55"
hdr = bytearray(4)
one = bytearray(1)
health_byte = bytearray(1)
crc_bytes = bytearray(4)
health_value = 20

def fill(sock, view, last):
    got = 0
    total = len(view)

    while got < total:
        poll(sock)

        try:
            n = sock.readinto(view[got:])

        except OSError as e:
            if e.args and e.args[0] in (110, 11):
                if time.time() - last > NO_DATA_S:
                    return False, last
                continue
            raise

        if not n:
            return False, last

        got += n
        last = time.time()

    return True, last

# ---------- stream ----------
while True:
    sock = None

    try:
        status("connecting " + SERVER_IP)

        sock = socket.socket()
        sock.settimeout(5.0)
        sock.connect((SERVER_IP, SERVER_PORT))
        sock.sendall((USERNAME + "\n").encode())
        sock.settimeout(0.1)

        status("waiting for bot")

        ctl.update({
            "cand": "none",
            "since": 0,
            "cur": "none",
        })

        last_data = time.time()
        fps_frames = 0
        fps_start = time.ticks_ms()
        fps_value = 0

        while True:
            # Find frame header
            ok, last_data = fill(sock, memoryview(hdr), last_data)
            if not ok:
                break

            while bytes(hdr) != MAGIC:
                ok, last_data = fill(sock, memoryview(one), last_data)
                if not ok:
                    break

                hdr[0], hdr[1], hdr[2], hdr[3] = (
                    hdr[1], hdr[2], hdr[3], one[0]
                )

            if not ok:
                break

            # Receive health value
            ok, last_data = fill(sock, memoryview(health_byte), last_data)
            if not ok:
                break

            health_value = health_byte[0]

            # Receive frame
            ok, last_data = fill(sock, rxv, last_data)
            if not ok:
                break

            # Receive checksum
            ok, last_data = fill(sock, memoryview(crc_bytes), last_data)
            if not ok:
                break

            # Verify frame
            received_crc = int.from_bytes(crc_bytes, "big")
            calculated_crc = binascii.crc32(rxv) & 0xFFFFFFFF

            if received_crc != calculated_crc:
                print(
                    "CORRUPT FRAME:",
                    "received =", hex(received_crc),
                    "calculated =", hex(calculated_crc)
                )
                continue

            # Only display verified frames
            upscale(rx, fb)

            # FPS calculation
            fps_frames += 1
            now = time.ticks_ms()

            elapsed = time.ticks_diff(now, fps_start)

            if elapsed >= 1000:
                fps_value = int(fps_frames * 1000 / elapsed)
                fps_frames = 0
                fps_start = now

            # Draw HUD
            draw_crosshair()
            draw_health(health_value)
            draw_fps(fps_value)

            display.update()

    except OSError as e:
        status("error: " + str(e))

    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    time.sleep(2)
