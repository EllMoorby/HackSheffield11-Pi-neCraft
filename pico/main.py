import gc, time, socket, network, binascii, micropython
from array import array
from machine import Pin
from picographics import PicoGraphics, DISPLAY_PICO_DISPLAY, DISPLAY_PICO_DISPLAY_2, PEN_RGB565
import config

gc.collect()

# ---------- display ----------
DRIVERS = {"pack": DISPLAY_PICO_DISPLAY, "pack2": DISPLAY_PICO_DISPLAY_2}
display = PicoGraphics(display=DRIVERS[config.DISPLAY], pen_type=PEN_RGB565)
W, H = display.get_bounds()
fb = memoryview(display)
BG = display.create_pen(10, 10, 25)
FG = display.create_pen(230, 230, 240)
RED = display.create_pen(255, 0, 0)
BLACK = display.create_pen(0, 0, 0)

rx = bytearray(config.SW * config.SH * 2)
rxv = memoryview(rx)


def make_layout():
    """Where the frame lands on screen: scaled by DISPLAY_SCALE, centred,
    shifted by OFFSET_X/Y and clipped to the screen.
    Returns (maps, params, (x0, y0, x1, y1)) for blit() and the HUD."""
    ow = int(config.SW * config.DISPLAY_SCALE + 0.5)
    oh = int(config.SH * config.DISPLAY_SCALE + 0.5)
    ox = (W - ow) // 2 + config.OFFSET_X
    oy = (H - oh) // 2 + config.OFFSET_Y
    x0, x1 = max(0, ox), min(W, ox + ow)
    y0, y1 = max(0, oy), min(H, oy + oh)
    x1, y1 = max(x0, x1), max(y0, y1)
    # maps = source column for each visible screen column, then source row for each visible row
    maps = array("H", [(x - ox) * config.SW // ow for x in range(x0, x1)] +
                      [(y - oy) * config.SH // oh for y in range(y0, y1)])
    params = array("i", [config.SW, x1 - x0, y1 - y0, y0 * W + x0, W])
    return maps, params, (x0, y0, x1, y1)


MAPS, PARAMS, RECT = make_layout()


@micropython.viper
def blit(src: ptr16, dst: ptr16, maps: ptr16, p: ptr32):
    sw = p[0]
    ow = p[1]
    oh = p[2]
    base = p[3]
    dw = p[4]
    for y in range(oh):
        s = maps[ow + y] * sw
        d = base + y * dw
        for x in range(ow):
            dst[d + x] = src[s + maps[x]]


def status(msg):
    display.set_pen(BG)
    display.clear()
    display.set_pen(FG)
    display.text(msg, 4, 4, W - 8, scale=2)
    display.update()
    print(msg)


def draw_hud(health, fps):
    x0, y0, x1, y1 = RECT
    # crosshair at the centre of the picture
    cx, cy, size, gap = (x0 + x1) // 2, (y0 + y1) // 2, 7, 2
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
    # health (top-left; the quiz timer sits top-right and answers at the bottom)
    hs = str(health)
    hw = display.measure_text(hs, 2)
    display.set_pen(BLACK)
    display.rectangle(x0 + 1, y0 + 1, hw + 4, 18)
    display.set_pen(RED)
    display.text(hs, x0 + 3, y0 + 3, hw + 4, scale=2)
    # fps, small, next to health
    fs = str(fps)
    fw = display.measure_text(fs, 1)
    fx = x0 + hw + 8
    display.set_pen(BLACK)
    display.rectangle(fx, y0 + 1, fw + 4, 10)
    display.set_pen(FG)
    display.text(fs, fx + 2, y0 + 2, fw + 4, scale=1)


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
        cleared = False

        while True:
            result, last = read_frame(sock, last)
            if result == "closed":
                break
            if result == "corrupt":
                continue

            if not cleared:                # blank the letterbox around the picture once
                display.set_pen(BLACK)
                display.clear()
                cleared = True
            blit(rx, fb, MAPS, PARAMS)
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