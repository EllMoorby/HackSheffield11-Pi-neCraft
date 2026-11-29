"""Minecraft backend: mineflayer bot + prismarine-viewer rendered via headless Chromium."""
import io
import math
import threading
import time

from javascript import require, On, off
from PIL import Image
from playwright.sync_api import sync_playwright

from backends import GameBackend

# ---------- config ----------
MC_HOST, MC_PORT = "localhost", 25565
MC_VERSION = "1.21.4"          # match your Paper version
BASE_VIEWER_PORT = 3007
SW, SH = 160, 120              # viewport size (matches frame size sent to Pico)
TURN_RATE = 0.12               # radians per tick (20 ticks/s)

# require once, at import time (backends.preload_all() imports us on the main thread)
Vec3 = require("vec3").Vec3
mineflayer = require("mineflayer")
require("canvas")
viewer = require("prismarine-viewer")

FACES = {0: (0, -1, 0), 1: (0, 1, 0), 2: (0, 0, -1),
         3: (0, 0, 1), 4: (-1, 0, 0), 5: (1, 0, 0)}

# ---------- viewer port allocation ----------
_port_lock = threading.Lock()
_used_ports = set()


def _claim_port():
    with _port_lock:
        port = BASE_VIEWER_PORT
        while port in _used_ports:
            port += 1
        _used_ports.add(port)
        return port


def _release_port(port):
    with _port_lock:
        _used_ports.discard(port)


def get_daylight(bot):
    try:
        # 0 = sunrise, 6000 = noon, 12000 = sunset, 18000 = midnight
        t = bot.time.timeOfDay % 24000
    except Exception:
        return 1.0
    sun = math.sin((t / 24000.0) * 2 * math.pi)
    return max(0.42, min(1.0, (sun + 0.7) / 1.1))


class MinecraftBackend(GameBackend):
    name = "minecraft"
    actions = (
        "none",
        "left", "right",
        "forward", "back", "jump",
        "break", "place",
        "look_up", "look_down",
    )

    def __init__(self):
        self.s = None
        self.bot = None
        self.port = None
        self.pw = None
        self.browser = None
        self.page = None
        self.last_light = -1.0
        self.busy = {"dig": False}

    # ---------- lifecycle ----------
    def start(self, session):
        s = self.s = session
        u = s.username
        self.port = _claim_port()
        print(f"[{u}] creating bot (viewer port {self.port})")

        spawned = threading.Event()
        chunks = {"n": 0}
        s.status = "spawning"

        bot = self.bot = mineflayer.createBot({
            "host": MC_HOST, "port": MC_PORT,
            "username": u, "version": MC_VERSION,
            "viewDistance": "tiny",   # far fewer chunk events / less Node load
        })

        @On(bot, "spawn")
        def on_spawn(*args):
            if not spawned.is_set():
                print(f"[{u}] spawned")
                spawned.set()      # keep the bridge callback thread light

        @On(bot, "chunkColumnLoad")
        def on_chunk(*args):
            chunks["n"] += 1

        @On(bot, "error")
        def on_error(*args):
            print(f"[{u}] bot error: {args}")

        @On(bot, "kicked")
        def on_kicked(*args):
            print(f"[{u}] kicked: {args}")
            s.stop.set()

        @On(bot, "end")
        def on_end(*args):
            print(f"[{u}] bot disconnected: {args}")
            s.stop.set()

        if not spawned.wait(30):
            raise RuntimeError("bot never spawned")

        # start the viewer from this thread, not inside the event callback
        viewer.mineflayer(bot, {"port": self.port, "firstPerson": True, "viewDistance": 3})

        threading.Thread(target=self._controller, daemon=True).start()

        s.status = "loading chunks"
        t0 = time.time()
        while chunks["n"] < 20 and time.time() - t0 < 30 and not s.stop.is_set():
            time.sleep(0.5)
        off(bot, "chunkColumnLoad", on_chunk)   # stop flooding the callback thread

        s.status = "starting viewer"
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(
            headless=True, args=["--enable-webgl", "--ignore-gpu-blocklist"])
        self.page = self.browser.new_page(viewport={"width": SW, "height": SH})
        self.page.goto(f"http://localhost:{self.port}")

        # wait until the viewer has actually rendered something
        t0 = time.time()
        while time.time() - t0 < 60 and not s.stop.is_set():
            time.sleep(1.5)
            img = Image.open(io.BytesIO(self.page.screenshot())).convert("RGB")
            if len(img.getcolors(maxcolors=SW * SH)) > 200:
                break

    def grab(self):
        light = round(get_daylight(self.bot), 2)
        if light != self.last_light:
            self.page.evaluate(f"document.body.style.filter = 'brightness({light})'")
            self.last_light = light

        jpeg = self.page.screenshot(type="jpeg", quality=80)
        health = self.bot.health
        if health is None:
            health = 20
        return jpeg, max(0, min(20, int(round(health))))

    def stop(self):
        if self.browser:
            try: self.browser.close()
            except Exception: pass
        if self.pw:
            try: self.pw.stop()
            except Exception: pass
        if self.bot is not None:
            try: self.bot.viewer.close()
            except Exception: pass
            try: self.bot.quit()
            except Exception: pass
        if self.port is not None:
            _release_port(self.port)

    def position(self):
        p = self.bot.entity.position
        return float(p.x), float(p.y), float(p.z)

    # ---------- input ----------
    def _get_targets(self):
        bot = self.bot
        yaw = bot.entity.yaw
        pitch = bot.entity.pitch
        try:
            # cursor raycasts misbehave at exactly 0
            if yaw == 0:
                bot.entity.yaw = 0.000001
            if pitch == 0:
                bot.entity.pitch = 0.000001
            return bot.entityAtCursor(3.5), bot.blockAtCursor(5)
        finally:
            bot.entity.yaw = yaw
            bot.entity.pitch = pitch

    def _do_break(self):
        bot, u = self.bot, self.s.username
        try:
            entity, block = self._get_targets()

            # attack entity if in range and not behind a closer block
            if entity:
                pos = bot.entity.position
                ent_dist = pos.distanceTo(entity.position)
                blk_dist = pos.distanceTo(block.position) if block else 999
                if ent_dist <= blk_dist:
                    bot.attack(entity)
                    time.sleep(0.5)  # attack cooldown
                    return

            if block:
                bot.dig(block)
        except Exception as e:
            print(f"[{u}] break/attack failed: {e}")
        finally:
            self.busy["dig"] = False

    def _do_place(self):
        bot, u = self.bot, self.s.username
        try:
            block = bot.blockAtCursor(5)
            if block:
                dx, dy, dz = FACES[int(block.face)]
                bot.placeBlock(block, Vec3(dx, dy, dz))
        except Exception as e:
            print(f"[{u}] place failed: {e}")

    def _controller(self):
        bot, s = self.bot, self.s
        last = None
        while not s.stop.is_set():
            act = s.action
            try:
                if act != last:
                    for c in ("forward", "back", "jump"):
                        bot.setControlState(c, False)
                    if act in ("forward", "back", "jump"):
                        bot.setControlState(act, True)
                    if act == "place":
                        threading.Thread(target=self._do_place, daemon=True).start()
                    last = act

                if act in ("left", "right"):
                    sign = 1 if act == "left" else -1
                    bot.look(bot.entity.yaw + sign * TURN_RATE, bot.entity.pitch, True)
                elif act == "break" and not self.busy["dig"]:
                    self.busy["dig"] = True
                    threading.Thread(target=self._do_break, daemon=True).start()
                elif act in ("look_up", "look_down"):
                    sign = 1 if act == "look_up" else -1
                    pitch = max(-1.5, min(1.5, bot.entity.pitch + sign * TURN_RATE))
                    bot.look(bot.entity.yaw, pitch, True)
            except Exception as e:
                print(f"[{s.username}] control error: {e}")
            time.sleep(0.05)
