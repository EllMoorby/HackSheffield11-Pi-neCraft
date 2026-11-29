import socket, threading, time, io, re, json, zlib, math
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import numpy as np
from PIL import Image
from javascript import require, On
from playwright.sync_api import sync_playwright

Vec3 = require("vec3").Vec3
FACES = {0: (0, -1, 0), 1: (0, 1, 0), 2: (0, 0, -1),
         3: (0, 0, 1), 4: (-1, 0, 0), 5: (1, 0, 0)}
ACTIONS = (
    "none",
    "left", "right",
    "forward", "back", "jump",
    "break", "place",
    "look_up", "look_down"
)
TURN_RATE = 0.12   # radians per tick (20 ticks/s)

HOST, PORT = "0.0.0.0", 6969          # Pico connects here
HTTP_PORT = 8080                      # Web browsers connect here
MC_HOST, MC_PORT = "localhost", 25565
MC_VERSION = "1.21.4"                 # match your Paper version
W, H = 320, 240
SW, SH = 160, 120                     # what we render and send
FPS = 7
BASE_VIEWER_PORT = 3007

MAGIC = b"\xAA\x55\xAA\x55"

# require once, in the main thread
mineflayer = require("mineflayer")
require("canvas")
viewer = require("prismarine-viewer")

sessions_lock = threading.Lock()
active = {}        # username -> viewer port
web_sessions = {}  # username -> {"state": ..., "health": ..., "status": ..., "stop": ...}


def get_daylight(bot):
    try:
        # 0 = sunrise, 6000 = noon, 12000 = sunset, 18000 = midnight
        t = bot.time.timeOfDay % 24000
    except Exception:
        return 1.0
    sun = math.sin((t / 24000.0) * 2 * math.pi)
    # 0.42 = midnight floor, 0.64 = sunrise/sunset, 1.0 = daytime
    return max(0.42, min(1.0, (sun + 0.7) / 1.1))


def claim(username):
    """Reserve the username and a free viewer port, or return None."""
    with sessions_lock:
        if username in active:
            return None
        used = set(active.values())
        port = BASE_VIEWER_PORT
        while port in used:
            port += 1
        active[username] = port
        return port


def release(username):
    with sessions_lock:
        active.pop(username, None)
        web_sessions.pop(username, None)


def to_rgb565(img):
    a = np.asarray(img.convert("RGB").resize((SW, SH)), dtype=np.uint16)
    v = ((a[..., 0] & 0xF8) << 8) | ((a[..., 1] & 0xFC) << 3) | (a[..., 2] >> 3)
    return v.astype(">u2").tobytes()


def run_bot_session(username, state, stop, on_frame, on_status=None):
    """Shared Mineflayer + Playwright loop used by both Pico and Web clients."""
    port = claim(username)
    if port is None:
        return False

    print(f"[{username}] creating bot (viewer port {port})")
    spawned = threading.Event()
    chunks = {"n": 0}
    bot = None

    def set_status(msg):
        if on_status:
            on_status(msg)

    try:
        set_status("spawning")
        bot = mineflayer.createBot({
            "host": MC_HOST, "port": MC_PORT,
            "username": username, "version": MC_VERSION,
        })

        @On(bot, "spawn")
        def on_spawn(*args):
            if not spawned.is_set():
                print(f"[{username}] spawned")
                viewer.mineflayer(bot, {"port": port, "firstPerson": True, "viewDistance": 3})
                spawned.set()

        @On(bot, "chunkColumnLoad")
        def on_chunk(*args):
            chunks["n"] += 1

        @On(bot, "error")
        def on_error(*args):
            print(f"[{username}] bot error: {args}")

        @On(bot, "kicked")
        def on_kicked(*args):
            print(f"[{username}] kicked: {args}")
            stop.set()

        @On(bot, "end")
        def on_end(*args):
            print(f"[{username}] bot disconnected: {args}")
            stop.set()

        if not spawned.wait(30):
            print(f"[{username}] never spawned")
            return True

        busy = {"dig": False}

        def get_targets():
            yaw = bot.entity.yaw
            pitch = bot.entity.pitch
            try:
                if yaw == 0:
                    bot.entity.yaw = 0.000001
                if pitch == 0:
                    bot.entity.pitch = 0.000001
                entity = bot.entityAtCursor(3.5)
                block = bot.blockAtCursor(5)
                return entity, block
            finally:
                bot.entity.yaw = yaw
                bot.entity.pitch = pitch

        def do_break():
            try:
                entity, block = get_targets()

                # Attack entity if it's in range and not behind a closer block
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
                print(f"[{username}] break/attack failed: {e}")
            finally:
                busy["dig"] = False

        def do_place():
            try:
                block = bot.blockAtCursor(5)
                if block:
                    dx, dy, dz = FACES[int(block.face)]
                    bot.placeBlock(block, Vec3(dx, dy, dz))
            except Exception as e:
                print(f"[{username}] place failed: {e}")

        def controller():
            last = None
            while not stop.is_set():
                act = state["act"]
                try:
                    if act != last:
                        for c in ("forward", "back", "jump"):
                            bot.setControlState(c, False)
                        if act in ("forward", "back", "jump"):
                            bot.setControlState(act, True)
                        if act == "place":
                            threading.Thread(target=do_place, daemon=True).start()
                        last = act
                    if act in ("left", "right"):
                        sign = 1 if act == "left" else -1
                        bot.look(bot.entity.yaw + sign * TURN_RATE, bot.entity.pitch, True)
                    elif act == "break" and not busy["dig"]:
                        busy["dig"] = True
                        threading.Thread(target=do_break, daemon=True).start()
                    elif act in ("look_up", "look_down"):
                        sign = 1 if act == "look_up" else -1
                        pitch = bot.entity.pitch + sign * TURN_RATE
                        pitch = max(-1.5, min(1.5, pitch))
                        bot.look(bot.entity.yaw, pitch, True)
                except Exception as e:
                    print(f"[{username}] control error: {e}")
                time.sleep(0.05)

        threading.Thread(target=controller, daemon=True).start()

        set_status("loading chunks")
        t0 = time.time()
        while chunks["n"] < 20 and time.time() - t0 < 30 and not stop.is_set():
            time.sleep(0.5)

        set_status("starting viewer")
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--enable-webgl", "--ignore-gpu-blocklist"]
            )
            page = browser.new_page(viewport={"width": SW, "height": SH})
            page.goto(f"http://localhost:{port}")

            t0 = time.time()
            while time.time() - t0 < 60 and not stop.is_set():
                time.sleep(1.5)
                img = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
                if len(img.getcolors(maxcolors=SW * SH)) > 200:
                    break

            set_status("streaming")
            print(f"[{username}] streaming")

            interval = 1.0 / FPS
            last_light = -1.0
            while not stop.is_set():
                start = time.time()

                light = round(get_daylight(bot), 2)
                if light != last_light:
                    page.evaluate(f"document.body.style.filter = 'brightness({light})'")
                    last_light = light

                jpeg_bytes = page.screenshot(type="jpeg", quality=80)
                health = bot.health
                if health is None:
                    health = 20
                health = max(0, min(20, int(round(health))))

                try:
                    on_frame(jpeg_bytes, health)
                except OSError:
                    print(f"[{username}] client disconnected")
                    break

                time.sleep(max(0, interval - (time.time() - start)))

            browser.close()

    except Exception as e:
        print(f"[{username}] session error: {e}")
    finally:
        stop.set()
        if bot is not None:
            try: bot.viewer.close()
            except Exception: pass
            try: bot.quit()
            except Exception: pass
        release(username)
        print(f"[{username}] session ended")

    return True


# ---------- Pico TCP Server ----------

def handle_pico_client(conn, addr):
    try:
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(1024)
            if not chunk:
                conn.close()
                return
            buf += chunk
        line = buf.split(b"\n", 1)[0].decode(errors="replace").strip()
        username = re.sub(r"[^A-Za-z0-9_]", "", line)[:16]
        if not username:
            print(f"[{addr}] bad handshake: {line!r}")
            conn.close()
            return

        print(f"[{addr}] Pico user={username!r}")
        state = {"act": "none"}
        stop = threading.Event()

        def reader():
            rbuf = b""
            try:
                while not stop.is_set():
                    data = conn.recv(256)
                    if not data:
                        break
                    rbuf += data
                    while b"\n" in rbuf:
                        rline, rbuf = rbuf.split(b"\n", 1)
                        parts = rline.decode(errors="replace").split()
                        if len(parts) == 2 and parts[0] == "act" and parts[1] in ACTIONS:
                            state["act"] = parts[1]
            except OSError:
                pass
            stop.set()

        threading.Thread(target=reader, daemon=True).start()

        def send_pico_frame(jpeg_bytes, health):
            img = Image.open(io.BytesIO(jpeg_bytes))
            frame = to_rgb565(img)
            checksum = zlib.crc32(frame) & 0xFFFFFFFF
            packet = MAGIC + bytes([health]) + frame + checksum.to_bytes(4, "big")
            conn.sendall(packet)

        ok = run_bot_session(username, state, stop, send_pico_frame)
        if not ok:
            print(f"[{addr}] username {username!r} already in use")
            conn.sendall(b"ERR name in use\n")
    except OSError as e:
        print(f"[{addr}] handshake error: {e}")
    finally:
        try: conn.close()
        except OSError: pass


# ---------- Web HTTP Server ----------

WEB_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<title>Pi-neCraft Web</title>
<style>
  * { box-sizing: border-box; user-select: none; -webkit-user-select: none; }
  body {
    margin: 0; background: #0d0d1a; color: #e6e6f0;
    font-family: system-ui, sans-serif;
    display: flex; flex-direction: column; align-items: center;
    padding: 16px; gap: 16px;
  }
  #connect-bar { display: flex; gap: 8px; }
  input {
    padding: 8px 12px; border-radius: 6px; border: 1px solid #444;
    background: #1a1a2e; color: #fff; font-size: 16px; width: 160px;
  }
  button {
    padding: 10px 14px; border-radius: 8px; border: none;
    background: #2b2b48; color: #fff; font-size: 14px; font-weight: 600;
    cursor: pointer; touch-action: none;
  }
  button:active, button.active { background: #5865f2; }
  #viewport {
    position: relative; width: 480px; max-width: 95vw; aspect-ratio: 4 / 3;
    background: #000; border: 2px solid #333; border-radius: 8px; overflow: hidden;
  }
  #stream {
    width: 100%; height: 100%; object-fit: contain;
    image-rendering: pixelated; display: block;
  }
  #crosshair {
    position: absolute; top: 50%; left: 50%;
    width: 16px; height: 16px; transform: translate(-50%, -50%);
    pointer-events: none;
  }
  #crosshair::before, #crosshair::after {
    content: ""; position: absolute; background: rgba(255,255,255,0.85);
    box-shadow: 0 0 2px #000;
  }
  #crosshair::before { left: 7px; top: 0; width: 2px; height: 16px; }
  #crosshair::after  { top: 7px; left: 0; height: 2px; width: 16px; }
  #hud {
    position: absolute; top: 8px; left: 10px; right: 10px;
    display: flex; justify-content: space-between;
    font-weight: bold; text-shadow: 1px 1px 2px #000; pointer-events: none;
  }
  #health { color: #ff4d4d; }
  .controls {
    display: flex; flex-wrap: wrap; justify-content: center; gap: 24px;
    max-width: 520px;
  }
  .pad {
    display: grid; grid-template-columns: repeat(3, 72px);
    grid-auto-rows: 52px; gap: 6px;
  }
  .pad button { width: 100%; height: 100%; }
  .empty { visibility: hidden; }
</style>
</head>
<body>
  <div id="connect-bar">
    <input id="user" value="web1" maxlength="16" placeholder="Username">
    <button id="join-btn">Connect</button>
  </div>

  <div id="viewport">
    <img id="stream" alt="Minecraft Stream">
    <div id="crosshair"></div>
    <div id="hud">
      <span id="health">HP: --</span>
      <span id="status">Idle</span>
    </div>
  </div>

  <div class="controls">
    <!-- Movement Pad -->
    <div class="pad">
      <div class="empty"></div>
      <button data-act="forward">Fwd</button>
      <div class="empty"></div>
      <button data-act="left">Left</button>
      <button data-act="back">Back</button>
      <button data-act="right">Right</button>
      <div class="empty"></div>
      <button data-act="jump">Jump</button>
      <div class="empty"></div>
    </div>

    <!-- Look & Action Pad -->
    <div class="pad">
      <div class="empty"></div>
      <button data-act="look_up">Look Up</button>
      <div class="empty"></div>
      <button data-act="break">Break</button>
      <button data-act="look_down">Look Dn</button>
      <button data-act="place">Place</button>
    </div>
  </div>

<script>
  let currentUser = null;
  let statusTimer = null;
  const img = document.getElementById("stream");
  const statusEl = document.getElementById("status");
  const healthEl = document.getElementById("health");

  document.getElementById("join-btn").onclick = () => {
    const u = document.getElementById("user").value.replace(/[^A-Za-z0-9_]/g, "");
    if (!u) return;
    currentUser = u;
    statusEl.textContent = "Connecting...";
    img.src = "/stream?user=" + encodeURIComponent(u) + "&t=" + Date.now();

    if (statusTimer) clearInterval(statusTimer);
    statusTimer = setInterval(async () => {
      if (!currentUser) return;
      try {
        const res = await fetch("/status?user=" + encodeURIComponent(currentUser));
        if (res.ok) {
          const data = await res.json();
          healthEl.textContent = "HP: " + data.health;
          statusEl.textContent = data.status;
        }
      } catch {}
    }, 500);
  };

  function sendAct(act) {
    if (!currentUser) return;
    fetch("/act?user=" + encodeURIComponent(currentUser) + "&act=" + encodeURIComponent(act), {
      method: "POST"
    }).catch(() => {});
  }

  document.querySelectorAll("button[data-act]").forEach(btn => {
    const act = btn.dataset.act;
    const start = (e) => { e.preventDefault(); btn.classList.add("active"); sendAct(act); };
    const stop  = (e) => { e.preventDefault(); btn.classList.remove("active"); sendAct("none"); };
    btn.addEventListener("pointerdown", start);
    btn.addEventListener("pointerup", stop);
    btn.addEventListener("pointerleave", stop);
    btn.addEventListener("pointercancel", stop);
  });
</script>
</body>
</html>
"""


class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # suppress noisy HTTP request logs

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/":
            body = WEB_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/status":
            user = re.sub(r"[^A-Za-z0-9_]", "", qs.get("user", [""])[0])[:16]
            with sessions_lock:
                sess = web_sessions.get(user)
            data = {"health": sess["health"], "status": sess["status"]} if sess else {"health": "--", "status": "offline"}
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/stream":
            user = re.sub(r"[^A-Za-z0-9_]", "", qs.get("user", [""])[0])[:16]
            if not user:
                self.send_error(400, "Missing username")
                return

            state = {"act": "none"}
            stop = threading.Event()
            sess = {"state": state, "health": 20, "status": "starting", "stop": stop}

            with sessions_lock:
                if user in active:
                    self.send_error(409, "Username already in use")
                    return
                web_sessions[user] = sess

            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def send_web_frame(jpeg_bytes, health):
                sess["health"] = health
                self.wfile.write(
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(jpeg_bytes)).encode() + b"\r\n\r\n"
                    + jpeg_bytes + b"\r\n"
                )
                self.wfile.flush()

            def update_status(msg):
                sess["status"] = msg

            run_bot_session(user, state, stop, send_web_frame, update_status)
            return

        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/act":
            qs = parse_qs(parsed.query)
            user = re.sub(r"[^A-Za-z0-9_]", "", qs.get("user", [""])[0])[:16]
            act = qs.get("act", ["none"])[0]
            with sessions_lock:
                sess = web_sessions.get(user)
            if sess and act in ACTIONS:
                sess["state"]["act"] = act
            self.send_response(204)
            self.end_headers()
            return

        self.send_error(404)


def start_http_server():
    server = ThreadingHTTPServer((HOST, HTTP_PORT), WebHandler)
    print(f"Web UI listening on http://{HOST}:{HTTP_PORT}")
    server.serve_forever()


def main():
    threading.Thread(target=start_http_server, daemon=True).start()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, PORT))
        s.listen()
        print(f"Pico TCP listening on {HOST}:{PORT}")
        while True:
            conn, addr = s.accept()
            print(f"Accepted {addr}")
            threading.Thread(target=handle_pico_client, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()