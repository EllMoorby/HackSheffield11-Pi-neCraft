import io, json, os, re, socket, threading, time, zlib
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import numpy as np
from PIL import Image

import backends

# ---------- config ----------
HOST = "0.0.0.0"
PICO_PORT = 6969
HTTP_PORT = 8080
DEFAULT_GAME = os.environ.get("PINECRAFT_GAME", "minecraft")
SW, SH = 160, 120          # frame size sent to Pico (must match pico/config.py)
FPS = 7
MAGIC = b"\xAA\x55\xAA\x55"
HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


# ---------- helpers ----------
def clean_username(raw):
    return re.sub(r"[^A-Za-z0-9_]", "", raw or "")[:16]


def to_rgb565(img):
    a = np.asarray(img.convert("RGB").resize((SW, SH)), dtype=np.uint16)
    v = ((a[..., 0] & 0xF8) << 8) | ((a[..., 1] & 0xFC) << 3) | (a[..., 2] >> 3)
    return v.astype(">u2").tobytes()


def pico_packet(jpeg_bytes, health):
    """MAGIC | health | rgb565 frame | crc32 (big endian)"""
    frame = to_rgb565(Image.open(io.BytesIO(jpeg_bytes)))
    crc = zlib.crc32(frame) & 0xFFFFFFFF
    return MAGIC + bytes([health]) + frame + crc.to_bytes(4, "big")


# ---------- sessions ----------
class Session:
    def __init__(self, key, username, game, actions):
        self.key = key              # "<ip>:<requested name>", unique per client
        self.username = username    # in-game name (unique among active sessions)
        self.game, self.actions = game, actions
        self.action = "none"
        self.health = 20
        self.status = "starting"
        self.stop = threading.Event()

    def set_action(self, act):
        if act in self.actions:
            self.action = act


_lock = threading.Lock()
_sessions = {}


def create_session(ip, username, game, actions):
    """Same name from different IPs is allowed; same IP + same name is not."""
    key = f"{ip}:{username}"
    with _lock:
        if key in _sessions:
            return None
        # in-game names must still be unique (Minecraft rejects duplicates)
        taken = {x.username for x in _sessions.values()}
        name, n = username, 2
        while name in taken:
            suffix = f"_{n}"
            name = username[:16 - len(suffix)] + suffix
            n += 1
        s = _sessions[key] = Session(key, name, game, actions)
        return s


def get_session(ip, username):
    with _lock:
        return _sessions.get(f"{ip}:{username}")


def run_session(session, backend, on_frame):
    """Drive a backend, pushing frames via on_frame(jpeg, health)."""
    u = session.username
    try:
        backend.start(session)
        session.status = "streaming"
        print(f"[{u}] streaming ({session.game})")
        interval = 1.0 / FPS
        while not session.stop.is_set():
            t = time.time()
            jpeg, health = backend.grab()
            session.health = health
            try:
                on_frame(jpeg, health)
            except OSError:
                print(f"[{u}] client disconnected")
                break
            time.sleep(max(0, interval - (time.time() - t)))
    except Exception as e:
        print(f"[{u}] session error: {e}")
    finally:
        session.stop.set()
        try:
            backend.stop()
        except Exception as e:
            print(f"[{u}] stop error: {e}")
        with _lock:
            _sessions.pop(session.key, None)
        print(f"[{u}] session ended")


# ---------- Pico TCP ----------
def handle_pico_client(conn, addr):
    """Handshake '<username>[ <game>]\\n', then 'act <name>\\n' lines from the Pico."""
    try:
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(1024)
            if not chunk:
                return
            buf += chunk
        parts = buf.split(b"\n", 1)[0].decode(errors="replace").split()
        username = clean_username(parts[0]) if parts else ""
        game = parts[1] if len(parts) > 1 else DEFAULT_GAME
        if not username:
            print(f"[{addr}] bad handshake")
            return

        cls = backends.get(game)
        if cls is None:
            conn.sendall(b"ERR unknown game\n")
            return
        session = create_session(addr[0], username, game, cls.actions)
        if session is None:
            conn.sendall(b"ERR name in use\n")
            return
        print(f"[{addr}] Pico user={username!r} as {session.username!r} game={game!r}")

        def reader():
            rbuf = b""
            try:
                while not session.stop.is_set():
                    data = conn.recv(256)
                    if not data:
                        break
                    rbuf += data
                    while b"\n" in rbuf:
                        line, rbuf = rbuf.split(b"\n", 1)
                        p = line.decode(errors="replace").split()
                        if len(p) == 2 and p[0] == "act":
                            session.set_action(p[1])
            except OSError:
                pass
            session.stop.set()

        threading.Thread(target=reader, daemon=True).start()
        run_session(session, cls(), lambda jpeg, hp: conn.sendall(pico_packet(jpeg, hp)))
    except OSError as e:
        print(f"[{addr}] connection error: {e}")
    finally:
        try: conn.close()
        except OSError: pass


# ---------- Web HTTP ----------
class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        user = clean_username(qs.get("user", [""])[0])

        if p.path == "/":
            with open(HTML_PATH, "rb") as f:
                return self._send(200, "text/html; charset=utf-8", f.read())

        if p.path == "/status":
            s = get_session(self.client_address[0], user)
            data = {"health": s.health, "status": s.status} if s else {"health": "--", "status": "offline"}
            return self._send(200, "application/json", json.dumps(data).encode())

        if p.path == "/stream":
            if not user:
                return self.send_error(400, "Missing username")
            game = qs.get("game", [DEFAULT_GAME])[0]
            cls = backends.get(game)
            if cls is None:
                return self.send_error(400, "Unknown game")
            session = create_session(self.client_address[0], user, game, cls.actions)
            if session is None:
                return self.send_error(409, "Username already in use")

            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def send_frame(jpeg, health):
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                self.wfile.flush()

            run_session(session, cls(), send_frame)
            return

        self.send_error(404)

    def do_POST(self):
        p = urlparse(self.path)
        if p.path == "/act":
            qs = parse_qs(p.query)
            s = get_session(self.client_address[0], clean_username(qs.get("user", [""])[0]))
            if s:
                s.set_action(qs.get("act", ["none"])[0])
            self.send_response(204)
            self.end_headers()
            return
        self.send_error(404)


def main():
    backends.preload_all()     # main thread (javascript bridge)

    server = ThreadingHTTPServer((HOST, HTTP_PORT), WebHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Web UI on http://{HOST}:{HTTP_PORT}")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, PICO_PORT))
        s.listen()
        print(f"Pico TCP on {HOST}:{PICO_PORT}")
        while True:
            conn, addr = s.accept()
            print(f"Accepted {addr}")
            threading.Thread(target=handle_pico_client, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()