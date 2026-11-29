import gc, time, socket, network, binascii, micropython
from machine import Pin
from picographics import PicoGraphics, DISPLAY_PICO_DISPLAY_2, PEN_RGB565
import config

gc.collect()

# ---------- display ----------
display = PicoGraphics(display=DISPLAY_PICO_DISPLAY_2, pen_type=PEN_RGB565)
W, H = display.get_bounds()
fb = memoryview(display)
BG = display.create_pen(10, 10, 25)
FG = display.create_pen(230, 230, 240)
RED = display.create_pen(255, 0, 0)

rx = bytearray(config.SW * config.SH * 2)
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


def status(msg):
    display.set_pen(BG)
    display.clear()
    display.set_pen(FG)
    display.text(msg, 10, 10, 300, scale=2)
    display.update()
    print(msg)


def draw_hud(health, fps):
    # crosshair
    cx, cy, size, gap = W // 2, H // 2, 7, 2
    display.set_pen(BG)
    display.line(cx - size - 1, cy, cx - gap + 1, cy)
    display.line(cx + gap - 1, cy, cx + size + 1, cy)
    display.line(cx, cy - size - 1, cx, cy - gap + 1)
    display.line(cx, cy + gap - 1, cx, cy + size + 1)
    display.set_pen(FG)
    display.line(cx - size, cy, cx - gap, cy)
    display.line(cx + gap, cy, cx + size, cy)
    display.line(cx, cy - size, cx, cy - gap)
    display.line(cx, cy + gap, cx, cy + size)
    # health
    display.set_pen(RED)
    display.text(str(health), 60, 60, 40, scale=2)
    # fps
    s = str(fps)
    w = display.measure_text(s, 2)
    display.set_pen(BG)
    display.rectangle(W - w - 6, 2, w + 4, 20)
    display.set_pen(FG)
    display.text(s, 30, 30, w + 4, scale=2)


# ---------- buttons ----------
pins = [Pin(p, Pin.IN, Pin.PULL_UP) for p in (config.PIN_A, config.PIN_B, config.PIN_X, config.PIN_Y)]
ctl = {"cand": "none", "since": 0, "cur": "none"}


def poll(sock):
    mask = 0
    for i, p in enumerate(pins):
        mask |= (1 - p.value()) << i
    action = config.KEYMAP.get(mask, "none")
    now = time.ticks_ms()
    if action != ctl["cand"]:
        ctl["cand"], ctl["since"] = action, now
        return
    if action != ctl["cur"] and time.ticks_diff(now, ctl["since"]) >= config.HOLD_MS:
        ctl["cur"] = action
        try:
            sock.sendall(("act " + action + "\n").encode())
        except OSError:
            pass


# ---------- network ----------
def connect_wifi():
    network.WLAN(network.AP_IF).active(False)
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(config.SSID, config.PASSWORD)
        start = time.time()
        while not wlan.isconnected() and time.time() - start < 15:
            time.sleep(0.2)
    return wlan.isconnected()


# ---------- frame protocol: MAGIC | health | frame | crc32 ----------
MAGIC = b"\xAA\x55\xAA\x55"
hdr, one, hp_b, crc_b = bytearray(4), bytearray(1), bytearray(1), bytearray(4)
health_value = 20


def fill(sock, view, last):
    got, total = 0, len(view)
    while got < total:
        poll(sock)
        try:
            n = sock.readinto(view[got:])
        except OSError as e:
            if e.args and e.args[0] in (110, 11):
                if time.time() - last > config.NO_DATA_S:
                    return False, last
                continue
            raise
        if not n:
            return False, last
        got += n
        last = time.time()
    return True, last


def read_frame(sock, last):
    """Returns (status, last): status is 'ok', 'closed' or 'corrupt'."""
    global health_value
    ok, last = fill(sock, memoryview(hdr), last)
    if not ok:
        return "closed", last
    while bytes(hdr) != MAGIC:
        ok, last = fill(sock, memoryview(one), last)
        if not ok:
            return "closed", last
        hdr[0], hdr[1], hdr[2], hdr[3] = hdr[1], hdr[2], hdr[3], one[0]

    for buf in (memoryview(hp_b), rxv, memoryview(crc_b)):
        ok, last = fill(sock, buf, last)
        if not ok:
            return "closed", last
        if buf is not rxv and len(buf) == 1:
            health_value = hp_b[0]

    if int.from_bytes(crc_b, "big") != binascii.crc32(rxv) & 0xFFFFFFFF:
        print("CORRUPT FRAME")
        return "corrupt", last
    return "ok", last


# ---------- main ----------
status("connecting wifi")
while not connect_wifi():
    status("no wifi, retrying")
    time.sleep(2)
status("wifi ok " + network.WLAN(network.STA_IF).ifconfig()[0])
time.sleep(1)

while True:
    sock = None
    try:
        status("connecting " + config.SERVER_IP)
        sock = socket.socket()
        sock.settimeout(5.0)
        sock.connect((config.SERVER_IP, config.SERVER_PORT))
        sock.sendall((config.USERNAME + " " + config.GAME + "\n").encode())
        sock.settimeout(0.1)
        status("waiting for bot")

        ctl.update({"cand": "none", "since": 0, "cur": "none"})
        last = time.time()
        frames, fps = 0, 0
        t0 = time.ticks_ms()

        while True:
            result, last = read_frame(sock, last)
            if result == "closed":
                break
            if result == "corrupt":
                continue

            upscale(rx, fb)
            frames += 1
            elapsed = time.ticks_diff(time.ticks_ms(), t0)
            if elapsed >= 1000:
                fps = int(frames * 1000 / elapsed)
                frames, t0 = 0, time.ticks_ms()

            if health_value != 255:        # 255 = server says hide the HUD
                draw_hud(health_value, fps)
            display.update()

    except OSError as e:
        status("error: " + str(e))
    finally:
        if sock is not None:
            try: sock.close()
            except OSError: pass
    time.sleep(2)