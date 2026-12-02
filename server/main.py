import hmac, io, json, os, re, secrets, socket, threading, time, zlib
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import numpy as np
from PIL import Image

import settings          # loads config.json (must come before db / quiz)
import ai
import backends
import db
from quiz import Quiz

# ---------- config ----------
HOST = "0.0.0.0"
PICO_PORT = 6969
HTTP_PORT = 8080
DEFAULT_GAME = os.environ.get("PINECRAFT_GAME", "minecraft")
SW, SH = 160, 120          # frame size sent to Pico (must match pico/config.py)
FPS = 7
MAGIC = b"\xAA\x55\xAA\x55"
HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(HERE, "index.html")
HOST_HTML_PATH = os.path.join(HERE, "host.html")
CLIENT_WRITE_TIMEOUT = 20  # a client that cannot take a frame for this long is dropped
TEACHER_TOKEN_TTL = 12 * 3600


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
    """One bot. It outlives individual connections: clients attach and detach,
    and the bot is only stopped after RECONNECT_GRACE seconds with no client."""

    def __init__(self, key, username, game, actions):
        self.key = key              # "<ip>:<requested name>", unique per client
        self.username = username    # in-game name (unique among active sessions)
        self.game, self.actions = game, actions
        self.action = "none"
        self.health = 20
        self.status = "starting"
        self.stop = threading.Event()
        self.backend = None
        self.q_result = None    # "win" | "lose" | None
        self.q_region = None
        # frame hand-off between the producer thread and attached clients
        self.cond = threading.Condition()
        self.frame = None           # (jpeg, hud_health)
        self.frame_id = 0
        self.viewers = 0
        self.last_viewer = time.time()

    def set_action(self, act):
        if act in self.actions:
            self.action = act

    def attach(self):
        with self.cond:
            self.viewers += 1
            self.last_viewer = time.time()

    def detach(self):
        with self.cond:
            self.viewers -= 1
            self.last_viewer = time.time()
            if self.viewers <= 0:
                self.action = "none"        # don't keep walking while nobody is watching

    def publish(self, jpeg, hud_health):
        with self.cond:
            self.frame = (jpeg, hud_health)
            self.frame_id += 1
            self.cond.notify_all()

    def next_frame(self, last_id, timeout=2.0):
        """Wait for a frame newer than last_id. Returns (id, frame) or (last_id, None)."""
        with self.cond:
            self.cond.wait_for(lambda: self.frame_id != last_id or self.stop.is_set(), timeout)
            if self.frame_id == last_id or self.frame is None:
                return last_id, None
            return self.frame_id, self.frame


_lock = threading.Lock()
_sessions = {}


def get_or_create_session(ip, username, game, cls):
    """Same IP + name re-attaches to the running bot (reconnects after a drop).
    Same name from different IPs gets its own bot with a suffixed in-game name."""
    key = f"{ip}:{username}"
    with _lock:
        s = _sessions.get(key)
        if s and not s.stop.is_set():
            if s.game != game:
                return None, "That name is already playing a different game"
            return s, ""
        taken = {x.username for x in _sessions.values()}
        name, n = username, 2
        while name in taken:
            suffix = f"_{n}"
            name = username[:16 - len(suffix)] + suffix
            n += 1
        s = _sessions[key] = Session(key, name, game, cls.actions)
    threading.Thread(target=run_session, args=(s, cls()), daemon=True).start()
    return s, ""


def get_session(ip, username):
    with _lock:
        return _sessions.get(f"{ip}:{username}")


def list_sessions():
    with _lock:
        return list(_sessions.values())


quiz = Quiz(list_sessions)


def run_session(session, backend):
    """Producer: drives the backend and publishes frames for attached clients."""
    u = session.username
    grace = settings.RECONNECT_GRACE
    try:
        session.backend = backend
        backend.start(session)
        if session.stop.is_set():
            return
        session.status = "streaming"
        session.last_viewer = time.time()      # start-up time doesn't count towards the grace
        print(f"[{u}] streaming ({session.game})")
        interval = 1.0 / FPS
        while not session.stop.is_set():
            t = time.time()
            if session.viewers <= 0 and t - session.last_viewer > grace:
                print(f"[{u}] no client for {grace:.0f}s, stopping")
                break
            jpeg, health = backend.grab()
            session.health = health
            jpeg, hud = quiz.filter_frame(session, jpeg)
            session.publish(jpeg, health if hud else 255)   # 255 = Pico hides its HUD
            time.sleep(max(0, interval - (time.time() - t)))
    except Exception as e:
        print(f"[{u}] session error: {e}")
        session.status = f"error: {e}"
    finally:
        session.stop.set()
        with session.cond:
            session.cond.notify_all()
        try:
            backend.stop()
        except Exception as e:
            print(f"[{u}] stop error: {e}")
        with _lock:
            if _sessions.get(session.key) is session:
                _sessions.pop(session.key, None)
        print(f"[{u}] session ended")


def pump_frames(session, send, label, waiting=None):
    """Consumer: push the session's frames to one client until it drops or the bot ends.
    waiting() is called about once a second while the bot is still starting up."""
    session.attach()
    last = 0
    try:
        while not session.stop.is_set():
            last, frame = session.next_frame(last, timeout=1.0)
            if frame is None:
                if waiting and last == 0:
                    waiting()
                continue
            send(*frame)
    except OSError:
        print(f"[{label}] client disconnected (bot kept for {settings.RECONNECT_GRACE:.0f}s)")
    finally:
        session.detach()


# ---------- Pico TCP ----------
def handle_pico_client(conn, addr):
    """Handshake '<username>[ <game>]\\n', then 'act <name>\\n' lines from the Pico."""
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    try:
        conn.settimeout(15)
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
        session, err = get_or_create_session(addr[0], username, game, cls)
        if session is None:
            conn.sendall(b"ERR " + err.encode() + b"\n")
            return
        print(f"[{addr}] Pico user={username!r} as {session.username!r} game={game!r}")
        conn.settimeout(CLIENT_WRITE_TIMEOUT)
        gone = threading.Event()

        def reader():
            rbuf = b""
            try:
                while not gone.is_set() and not session.stop.is_set():
                    try:
                        data = conn.recv(256)
                    except socket.timeout:
                        continue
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
            gone.set()
            try: conn.shutdown(socket.SHUT_RDWR)    # wake the writer
            except OSError: pass

        threading.Thread(target=reader, daemon=True).start()

        def send(jpeg, hp):
            if gone.is_set():
                raise OSError("client gone")
            conn.sendall(pico_packet(jpeg, hp))

        pump_frames(session, send, session.username)
    except OSError as e:
        print(f"[{addr}] connection error: {e}")
    finally:
        try: conn.close()
        except OSError: pass


# ---------- teacher auth ----------
_tokens = {}            # token -> expiry
_tokens_lock = threading.Lock()


def new_token():
    t = secrets.token_urlsafe(32)
    with _tokens_lock:
        now = time.time()
        for k in [k for k, exp in _tokens.items() if exp < now]:
            del _tokens[k]
        _tokens[t] = now + TEACHER_TOKEN_TTL
    return t


def token_valid(t):
    with _tokens_lock:
        exp = _tokens.get(t)
        return bool(exp and exp > time.time())


def drop_token(t):
    with _tokens_lock:
        _tokens.pop(t, None)


def check_password(pw):
    return hmac.compare_digest(str(pw).encode(), settings.TEACHER_PASSWORD.encode())


# ---------- Web HTTP ----------
ROUTE_ID = re.compile(r"^/api/(sets|sessions)/(\d+)(/[a-z]+|\.csv)?$")


class WebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ----- plumbing -----
    def _send(self, code, ctype, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200, headers=None):
        self._send(code, "application/json", json.dumps(obj).encode(), headers)

    def _err(self, code, msg):
        self._json({"ok": False, "error": msg}, code)

    def _file(self, path):
        with open(path, "rb") as f:
            self._send(200, "text/html; charset=utf-8", f.read())

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > 1_000_000:
            raise ValueError("Request too large")
        try:
            data = json.loads(self.rfile.read(n))
        except ValueError:
            raise ValueError("Invalid JSON")
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def _token(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c["pc_teacher"].value if "pc_teacher" in c else ""

    def _is_teacher(self):
        return token_valid(self._token())

    # ----- GET -----
    def do_GET(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        path = p.path

        if path == "/":
            return self._file(HTML_PATH)
        if path in ("/host", "/teacher"):
            return self._file(HOST_HTML_PATH)
        if path == "/status":
            return self._status(qs)
        if path == "/stream":
            return self._stream(qs)
        if path == "/api/me":
            ok, reason = ai.available()
            return self._json({"teacher": self._is_teacher(), "ai": {"enabled": ok, "reason": reason}})

        if path.startswith("/api/"):
            if not self._is_teacher():
                return self._err(401, "Please sign in")
            try:
                return self._teacher_get(path)
            except Exception as e:
                print(f"[http] GET {path} failed: {e}")
                return self._err(500, str(e))
        self.send_error(404)

    def _status(self, qs):
        user = clean_username(qs.get("user", [""])[0])
        s = get_session(self.client_address[0], user)
        if s:
            data = {"health": s.health, "status": s.status, "name": s.username,
                    "phase": quiz.phase, "score": quiz.scores.get(s.key, 0)}
        else:
            data = {"health": None, "status": "offline", "phase": quiz.phase}
        self._json(data)

    def _stream(self, qs):
        user = clean_username(qs.get("user", [""])[0])
        if not user:
            return self.send_error(400, "Missing username")
        game = qs.get("game", [DEFAULT_GAME])[0] or DEFAULT_GAME
        cls = backends.get(game)
        if cls is None:
            return self.send_error(400, "Unknown game")
        session, err = get_or_create_session(self.client_address[0], user, game, cls)
        if session is None:
            return self.send_error(409, err)

        self.close_connection = True
        self.connection.settimeout(CLIENT_WRITE_TIMEOUT)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def send(jpeg, health):
            self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                             + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
            self.wfile.flush()

        def waiting():
            # Before the first frame: blank lines in the multipart preamble keep the
            # connection visibly alive while the bot spawns.
            self.wfile.write(b"\r\n")
            self.wfile.flush()

        pump_frames(session, send, session.username, waiting)

    def _teacher_get(self, path):
        if path == "/api/quiz/state":
            return self._json(quiz.state())
        if path == "/api/sets":
            return self._json({"ok": True, "sets": db.list_sets()})
        if path == "/api/sessions":
            return self._json({"ok": True, "sessions": db.list_sessions()})
        m = ROUTE_ID.match(path)
        if m and not m.group(3):
            kind, oid = m.group(1), int(m.group(2))
            obj = db.get_set(oid) if kind == "sets" else db.get_session(oid)
            if not obj:
                return self._err(404, "Not found")
            return self._json({"ok": True, kind[:-1]: obj})
        if m and m.group(1) == "sessions" and m.group(3) == ".csv":
            return self._session_csv(int(m.group(2)))
        return self._err(404, "Unknown endpoint")

    def _session_csv(self, sid):
        import csv
        s = db.get_session(sid)
        if not s:
            return self._err(404, "Not found")
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["session", "set", "question_number", "question", "correct_answer",
                    "player", "zone", "answer_given", "is_correct", "played_at"])
        for r in s["rounds"]:
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["played_at"]))
            for p in r["responses"]:
                w.writerow([s["id"], s["set_name"], r["q_number"], r["question"],
                            r["answers"][r["correct"]], p["player"], p["zone"] or "",
                            p["answer"] or "", "yes" if p["is_correct"] else "no", when])
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", s["set_name"])[:40] or "quiz"
        self._send(200, "text/csv; charset=utf-8", out.getvalue().encode("utf-8"),
                   {"Content-Disposition": f'attachment; filename="session-{sid}-{name}.csv"'})

    # ----- POST / PUT / DELETE -----
    def do_POST(self):
        p = urlparse(self.path)
        if p.path == "/act":
            qs = parse_qs(p.query)
            s = get_session(self.client_address[0], clean_username(qs.get("user", [""])[0]))
            if s:
                s.set_action(qs.get("act", ["none"])[0])
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p.path == "/api/login":
            return self._login()
        if p.path == "/api/logout":
            drop_token(self._token())
            return self._json({"ok": True}, headers={
                "Set-Cookie": "pc_teacher=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
        self._teacher_write("POST", p.path)

    def do_PUT(self):
        self._teacher_write("PUT", urlparse(self.path).path)

    def do_DELETE(self):
        self._teacher_write("DELETE", urlparse(self.path).path)

    def _login(self):
        try:
            pw = self._body().get("password", "")
        except ValueError as e:
            return self._err(400, str(e))
        if not check_password(pw):
            time.sleep(1)       # slow down guessing
            return self._err(401, "Incorrect password")
        t = new_token()
        self._json({"ok": True}, headers={
            "Set-Cookie": f"pc_teacher={t}; Path=/; HttpOnly; SameSite=Strict; Max-Age={TEACHER_TOKEN_TTL}"})

    def _teacher_write(self, method, path):
        try:
            body = self._body()             # always drain the body (keep-alive)
        except ValueError as e:
            self.close_connection = True
            return self._err(400, str(e))
        if not path.startswith("/api/"):
            return self.send_error(404)
        if not self._is_teacher():
            return self._err(401, "Please sign in")
        try:
            return self._route_write(method, path, body)
        except ValueError as e:
            return self._err(400, str(e))
        except Exception as e:
            print(f"[http] {method} {path} failed: {e}")
            return self._err(500, str(e))

    def _route_write(self, method, path, body):
        if method == "POST":
            if path == "/api/quiz/next":
                ok, err = quiz.start_next()
            elif path == "/api/quiz/reset":
                quiz.reset()
                ok, err = True, ""
            elif path == "/api/quiz/arena":
                ok, err = quiz.rebuild_arena()
            elif path == "/api/quiz/load":
                ok, err = quiz.load_set(int(body.get("set_id", 0)))
            elif path == "/api/quiz/unload":
                ok, err = quiz.unload()
            elif path == "/api/quiz/timings":
                ok, err = quiz.set_timings(body.get("read_seconds"), body.get("answer_seconds"))
                if ok:      # err here is only a "could not save" warning
                    return self._json({"ok": True, "warning": err})
            elif path == "/api/sets":
                sid = db.create_set(body.get("name"), body.get("description", ""), body.get("questions", []))
                return self._json({"ok": True, "id": sid})
            elif path == "/api/ai/generate":
                res = ai.generate(body.get("topic"), body.get("count", 10),
                                  body.get("level", ""), body.get("notes", ""))
                return self._json(res, 200 if res["ok"] else 400)
            else:
                m = ROUTE_ID.match(path)
                if m and m.group(1) == "sets" and m.group(3) == "/duplicate":
                    sid = db.duplicate_set(int(m.group(2)))
                    return self._json({"ok": bool(sid), "id": sid}, 200 if sid else 404)
                return self._err(404, "Unknown endpoint")
            return self._json({"ok": ok, "error": err}, 200 if ok else 409)

        m = ROUTE_ID.match(path)
        if not m or m.group(3):
            return self._err(404, "Unknown endpoint")
        kind, oid = m.group(1), int(m.group(2))
        if method == "PUT" and kind == "sets":
            ok = db.update_set(oid, body.get("name"), body.get("description", ""), body.get("questions", []))
            return self._json({"ok": ok}, 200 if ok else 404)
        if method == "DELETE":
            if kind == "sets" and quiz.set_id == oid:
                return self._err(409, "That set is loaded in the live quiz - unload it first")
            if kind == "sessions" and quiz.db_session == oid:
                return self._err(409, "That session is still being recorded")
            ok = db.delete_set(oid) if kind == "sets" else db.delete_session(oid)
            return self._json({"ok": ok}, 200 if ok else 404)
        return self._err(405, "Method not allowed")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    db.init()
    db.close_open_sessions()
    backends.preload_all()     # main thread (javascript bridge)

    server = Server((HOST, HTTP_PORT), WebHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Student page on http://{HOST}:{HTTP_PORT}/  -  teacher dashboard on /host")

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
