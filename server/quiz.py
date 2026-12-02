"""Quiz engine.

* Controls the Minecraft server over RCON (builds the arena, teleports players).
* Reads each bot's position through backend.position() to decide its zone.
* Draws the question card / countdown / result onto the streamed frames, so Pico
  and web clients show it with no client-side changes.
"""
import io
import math
import os
import random
import socket
import struct
import threading
import time

from PIL import Image, ImageDraw, ImageFont

import db
import settings

HERE = os.path.dirname(os.path.abspath(__file__))
MC_DIR = os.environ.get("QUIZ_MC_DIR", os.path.join(HERE, "..", "game_servers", "minecraft"))

# ---------- tuning ----------
ARENA = (0, 150, 0)        # centre x, standing y, centre z (floor blocks are at y-1)
HALF = 19                  # arena spans centre +/- HALF blocks
GAP = 2                    # neutral cross: |offset| <= GAP is not a zone
SW, SH = 160, 120          # frame size (matches main.py)

# ---------- overlay layout (tune for the Pico screen) ----------
# Quiz text, timer and bars are drawn inside the safe area: the frame minus these
# margins in frame pixels (left, top, right, bottom). If an edge is cut off on
# the screen, raise that margin; uneven margins shift everything sideways/up/down.
QUIZ_MARGIN = (4, 3, 4, 3)
# Multiplies every font size, bar and box. >1 = bigger text, less fits.
QUIZ_TEXT_SCALE = 1.0
# A long question shrinks to this font size before it gets cut off with "...".
QUIZ_MIN_FONT = 8

# index = zone colour. QUAD gives the (x sign, z sign) of each zone.
COLOURS = [
    {"name": "RED",    "block": "red_concrete",    "rgb": (220, 50, 50),  "hex": "#dc3232"},
    {"name": "BLUE",   "block": "blue_concrete",   "rgb": (50, 100, 235), "hex": "#3264eb"},
    {"name": "GREEN",  "block": "lime_concrete",   "rgb": (60, 200, 70),  "hex": "#3cc846"},
    {"name": "YELLOW", "block": "yellow_concrete", "rgb": (240, 210, 40), "hex": "#f0d228"},
]
QUAD = [(-1, -1), (1, -1), (-1, 1), (1, 1)]


# ---------- RCON ----------
def _read_props(path):
    props = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
    except OSError:
        pass
    return props


class Rcon:
    def __init__(self):
        self.sock = None
        self.lock = threading.Lock()
        self._id = 0

    def _connect(self):
        props = _read_props(os.path.join(MC_DIR, "server.properties"))
        host = os.environ.get("QUIZ_RCON_HOST", "localhost")
        port = int(os.environ.get("QUIZ_RCON_PORT", props.get("rcon.port", "25575")))
        pw = os.environ.get("QUIZ_RCON_PASSWORD", props.get("rcon.password", ""))
        if not pw or (props.get("enable-rcon", "false") != "true"
                      and "QUIZ_RCON_PASSWORD" not in os.environ):
            raise RuntimeError("RCON is not enabled. In server.properties set enable-rcon=true "
                               "and rcon.password=<something>, then restart the Minecraft server.")
        s = socket.create_connection((host, port), timeout=5)
        s.settimeout(10)
        self.sock = s
        self._send(3, pw)
        rid, _, _ = self._recv()
        if rid == -1:
            self._close()
            raise RuntimeError("RCON login failed (wrong rcon.password?)")

    def _close(self):
        if self.sock:
            try: self.sock.close()
            except OSError: pass
        self.sock = None

    def _send(self, ptype, body):
        self._id += 1
        data = struct.pack("<ii", self._id, ptype) + body.encode("utf-8") + b"\x00\x00"
        self.sock.sendall(struct.pack("<i", len(data)) + data)

    def _recvn(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("RCON closed")
            buf += chunk
        return buf

    def _recv(self):
        (length,) = struct.unpack("<i", self._recvn(4))
        data = self._recvn(length)
        rid, rtype = struct.unpack("<ii", data[:8])
        return rid, rtype, data[8:-2].decode("utf-8", "replace")

    def command(self, cmd):
        with self.lock:
            for attempt in (0, 1):
                try:
                    if self.sock is None:
                        self._connect()
                    self._send(2, cmd)
                    return self._recv()[2]
                except (OSError, ConnectionError):
                    self._close()
                    if attempt:
                        raise


# ---------- drawing ----------
_fonts = {}


def font(size):
    if size not in _fonts:
        try:
            _fonts[size] = ImageFont.load_default(size=size)
        except TypeError:
            _fonts[size] = ImageFont.load_default()
    return _fonts[size]


def fit(d, s, f, width):
    if d.textlength(s, font=f) <= width:
        return s
    while s and d.textlength(s + "..", font=f) > width:
        s = s[:-1]
    return s + ".."


def wrap(d, text, f, width, max_lines):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= width:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = fit(d, lines[-1] + " ...", f, width)
    return lines


def center_text(d, cx, cy, text, f, fill):
    bb = d.textbbox((0, 0), text, font=f)
    d.text((cx - (bb[2] - bb[0]) / 2 - bb[0], cy - (bb[3] - bb[1]) / 2 - bb[1]), text, font=f, fill=fill)


def px(n):
    """Scale a base size (in pixels at QUIZ_TEXT_SCALE = 1) by QUIZ_TEXT_SCALE."""
    return max(1, round(n * QUIZ_TEXT_SCALE))


def safe_area():
    """(left, top, right, bottom) of the area the overlay is drawn in; right/bottom exclusive."""
    l, t, r, b = QUIZ_MARGIN
    return l, t, SW - r, SH - b


def wrap_to_fit(d, text, width, height):
    """Wrap text into width x height, shrinking the font down to QUIZ_MIN_FONT
    before truncating. Returns (lines, font, line_height)."""
    size = px(11)
    while True:
        f, lh = font(size), size + 1
        max_lines = max(1, height // lh)
        lines = wrap(d, text, f, width, 99)
        if len(lines) <= max_lines:
            return lines, f, lh
        if size <= QUIZ_MIN_FONT:
            return wrap(d, text, f, width, max_lines), f, lh
        size -= 1


def draw_card(q, layout, label):
    img = Image.new("RGB", (SW, SH), (12, 12, 28))
    d = ImageDraw.Draw(img)
    l, t, r, b = safe_area()
    lf = font(px(9))
    d.text((l, t), fit(d, label, lf, r - l), font=lf, fill=(160, 160, 200))
    # four answers anchored to the bottom of the safe area
    row, sq = px(13), px(10)
    ay = b - 4 * row
    af = font(px(9))
    for c in range(4):
        y = ay + c * row
        d.rectangle((l, y, l + sq, y + sq), fill=COLOURS[c]["rgb"])
        tx = l + sq + 4
        d.text((tx, y - 1), fit(d, q["answers"][layout[c]], af, r - tx), font=af, fill=(240, 240, 240))
    # the question fills the space between the label and the answers
    qy = t + px(9) + 3
    lines, qf, lh = wrap_to_fit(d, q["question"], r - l, ay - 2 - qy)
    for line in lines:
        d.text((l, qy), line, font=qf, fill=(255, 255, 255))
        qy += lh
    return img


def draw_countdown(img, secs, q, layout):
    d = ImageDraw.Draw(img)
    l, t, r, b = safe_area()
    # timer box, top-right
    bw, bh = px(30), px(23)
    d.rectangle((r - bw, t, r - 1, t + bh - 1), fill=(0, 0, 0))
    center_text(d, r - bw / 2, t + bh / 2, str(secs), font(px(18)), (255, 255, 255))
    # 2x2 answer bars along the bottom
    half, rh, sq = (r - l) // 2, px(14), px(8)
    af = font(px(9))
    for c in range(4):
        x, y = l + (c % 2) * half, b - (2 - c // 2) * rh
        d.rectangle((x, y, x + half - 1, y + rh - 1), fill=(0, 0, 0))
        d.rectangle((x + 1, y + 1, x + sq, y + rh - 2), fill=COLOURS[c]["rgb"])
        tx = x + sq + 3
        d.text((tx, y + 1), fit(d, q["answers"][layout[c]], af, x + half - 2 - tx), font=af,
               fill=(255, 255, 255))


def draw_result(img, win, region, answer_text, score):
    d = ImageDraw.Draw(img)
    l, t, r, b = safe_area()
    cx = (l + r) / 2
    bh = px(46)
    top = (t + b - px(14)) / 2 - bh / 2     # centred in the space above the score strip
    d.rectangle((l, top, r - 1, top + bh), fill=(30, 170, 60) if win else (190, 40, 40))
    title = "WINNER!" if win else ("WRONG" if region is not None else "NO ZONE")
    center_text(d, cx, top + bh * 0.37, title, font(px(20)), (255, 255, 255))
    sf = font(px(9))
    center_text(d, cx, top + bh * 0.8, fit(d, "Answer: " + answer_text, sf, r - l - 4), sf, (255, 255, 255))
    draw_strip(img, f"Score: {score}")


def draw_strip(img, text):
    d = ImageDraw.Draw(img)
    l, t, r, b = safe_area()
    h, f = px(14), font(px(10))
    d.rectangle((l, b - h, r - 1, b - 1), fill=(0, 0, 0))
    center_text(d, (l + r) / 2, b - h / 2, fit(d, text, f, r - l - 4), f, (255, 255, 255))


# ---------- quiz ----------
class Quiz:
    def __init__(self, list_sessions):
        self.list_sessions = list_sessions      # callable -> [Session]
        self.rcon = Rcon()
        self.lock = threading.RLock()
        self.gen = 0
        self.scores = {}
        self.set_id = None
        self.set_name = ""
        self.questions = []
        self.db_session = None                  # quiz_sessions.id being recorded
        self.read_secs = settings.READ_SECS       # question card shown
        self.answer_secs = settings.ANSWER_SECS   # countdown to walk into a zone
        self.reset()

    def set_timings(self, read_secs, answer_secs):
        """Change the round timings (used from the next question) and save them."""
        try:
            read_secs, answer_secs = int(read_secs), int(answer_secs)
        except (TypeError, ValueError):
            return False, "Timings must be whole numbers of seconds"
        for name, v, (lo, hi) in (("Reading time", read_secs, settings.READ_SECS_RANGE),
                                  ("Answer time", answer_secs, settings.ANSWER_SECS_RANGE)):
            if not lo <= v <= hi:
                return False, f"{name} must be between {lo} and {hi} seconds"
        with self.lock:
            self.read_secs, self.answer_secs = read_secs, answer_secs
        try:
            settings.save_quiz_timings(read_secs, answer_secs)
        except OSError as e:
            return True, f"Applied, but could not save to config.json: {e}"
        return True, ""

    # ----- host actions -----
    def load_set(self, set_id):
        """Load a question set and start a new recorded session."""
        s = db.get_set(set_id)
        if not s:
            return False, "Question set not found"
        if not s["questions"]:
            return False, "That set has no questions"
        with self.lock:
            if self.phase in ("question", "arena", "countdown"):
                return False, "Wait for the current round to finish"
            self._close_db_session()
            self.set_id, self.set_name, self.questions = s["id"], s["name"], s["questions"]
            self._reset_round_state()
            self.db_session = db.start_session(self.set_id, self.set_name)
        return True, ""

    def _close_db_session(self):
        if self.db_session is not None:
            try:
                db.end_session(self.db_session)
            except Exception as e:
                print(f"[quiz] could not close session: {e}")
            self.db_session = None

    def _reset_round_state(self):
        self.gen += 1
        self.phase = "idle"       # idle | question | arena | countdown | result | finished
        self.error = ""
        self.q_index = -1
        self.question = None
        self.layout = [0, 1, 2, 3]   # layout[colour] = answer index
        self.deadline = 0
        self.scores = {}
        for s in self.list_sessions():
            s.q_result, s.q_region = None, None

    def reset(self):
        """End the recorded session and restart the loaded set from question 1."""
        with self.lock:
            self._close_db_session()
            self._reset_round_state()
            if self.set_id is not None:
                s = db.get_set(self.set_id)
                if s and s["questions"]:
                    self.set_name, self.questions = s["name"], s["questions"]
                    self.db_session = db.start_session(self.set_id, self.set_name)
                else:
                    self.set_id, self.set_name, self.questions = None, "", []

    def unload(self):
        with self.lock:
            if self.phase in ("question", "arena", "countdown"):
                return False, "Wait for the current round to finish"
            self._close_db_session()
            self._reset_round_state()
            self.set_id, self.set_name, self.questions = None, "", []
        return True, ""

    def start_next(self):
        with self.lock:
            if not self.questions:
                return False, "Load a question set first"
            if self.phase in ("question", "arena", "countdown"):
                return False, "A round is already running"
            if self.q_index + 1 >= len(self.questions):
                self.phase = "finished"
                self._close_db_session()
                return False, "No more questions"
            if self.db_session is None:
                self.db_session = db.start_session(self.set_id, self.set_name)
            self.q_index += 1
            self.question = self.questions[self.q_index]
            self.layout = [0, 1, 2, 3]
            random.shuffle(self.layout)
            self.error = ""
            self.gen += 1
            gen = self.gen
            for s in self.list_sessions():
                s.q_result, s.q_region = None, None
            self.phase = "question"
            read_secs, answer_secs = self.read_secs, self.answer_secs   # fixed for this round
            self.deadline = time.time() + read_secs
        threading.Thread(target=self._round, args=(gen, read_secs, answer_secs), daemon=True).start()
        return True, ""

    def rebuild_arena(self):
        try:
            self._build_arena()
            return True, ""
        except Exception as e:
            self.error = str(e)
            return False, str(e)

    # ----- round -----
    def _wait(self, gen, secs):
        end = time.time() + secs
        while time.time() < end:
            if gen != self.gen:
                return False
            time.sleep(0.1)
        return gen == self.gen

    def _round(self, gen, read_secs, answer_secs):
        try:
            if not self._wait(gen, read_secs):
                return
            self.phase = "arena"
            self._build_arena()
            self._teleport_all()
            if gen != self.gen:
                return
            self.deadline = time.time() + answer_secs
            self.phase = "countdown"
            if not self._wait(gen, answer_secs):
                return
            self._evaluate()
            self.phase = "result"
        except Exception as e:
            print(f"[quiz] round failed: {e}")
            if gen == self.gen:
                self.error = str(e)
                self.phase = "idle"
                self.q_index -= 1      # let the host retry the same question

    def _cmd(self, cmd):
        out = self.rcon.command(cmd)
        if out and ("Could not" in out or "Unknown" in out or "Incorrect" in out):
            print(f"[quiz] '{cmd}' -> {out}")
        return out

    def _build_arena(self):
        cx, cy, cz = ARENA
        fl = cy - 1
        self._cmd(f"forceload add {cx - HALF} {cz - HALF} {cx + HALF} {cz + HALF}")
        self._cmd("gamerule doDaylightCycle false")
        self._cmd("time set day")
        self._cmd("weather clear")
        # glass box (its bottom layer is replaced by the floor below)
        self._cmd(f"fill {cx - HALF} {fl} {cz - HALF} {cx + HALF} {cy + 5} {cz + HALF} minecraft:glass hollow")
        self._cmd(f"fill {cx - HALF} {fl} {cz - HALF} {cx + HALF} {fl} {cz + HALF} minecraft:light_gray_concrete")
        a, b = GAP + 1, HALF - 1
        for i, (sx, sz) in enumerate(QUAD):
            x1, x2 = sorted((cx + sx * a, cx + sx * b))
            z1, z2 = sorted((cz + sz * a, cz + sz * b))
            self._cmd(f"fill {x1} {fl} {z1} {x2} {fl} {z2} minecraft:{COLOURS[i]['block']}")

    def _active(self):
        return [s for s in self.list_sessions() if s.status == "streaming" and s.backend]

    def _teleport_all(self):
        cx, cy, cz = ARENA
        for s in self._active():
            n = s.username
            self._cmd(f"gamemode adventure {n}")
            self._cmd(f"tp {n} {cx + 0.5 + random.uniform(-1.5, 1.5):.1f} {cy} "
                      f"{cz + 0.5 + random.uniform(-1.5, 1.5):.1f}")

    def _region(self, pos):
        if not pos:
            return None
        cx, cy, cz = ARENA
        if pos[1] < cy - 2 or pos[1] > cy + 6:
            return None
        bx, bz = math.floor(pos[0]) - cx, math.floor(pos[2]) - cz
        if min(abs(bx), abs(bz)) <= GAP or max(abs(bx), abs(bz)) >= HALF:
            return None
        return QUAD.index((1 if bx > 0 else -1, 1 if bz > 0 else -1))

    def correct_colour(self):
        return self.layout.index(self.question["correct"])

    def _evaluate(self):
        correct = self.correct_colour()
        results = []
        for s in self._active():
            try:
                region = self._region(s.backend.position())
            except Exception as e:
                print(f"[quiz] position failed for {s.username}: {e}")
                region = None
            s.q_region = region
            win = region == correct
            s.q_result = "win" if win else "lose"
            if win:
                self.scores[s.key] = self.scores.get(s.key, 0) + 1
            results.append({"player": s.username,
                            "zone": COLOURS[region]["name"] if region is not None else None,
                            "answer_index": self.layout[region] if region is not None else None,
                            "is_correct": win})
        try:
            if self.db_session is not None:
                db.record_round(self.db_session, self.q_index + 1, self.question, results)
        except Exception as e:
            print(f"[quiz] could not save round: {e}")
            self.error = f"Round played but not saved: {e}"
        if self.q_index + 1 >= len(self.questions):
            self._close_db_session()

    # ----- state for the host page -----
    def seconds_left(self):
        return max(0, math.ceil(self.deadline - time.time())) if self.phase in ("question", "countdown") else 0

    def state(self):
        q = self.question
        answers = []
        if q:
            for c in range(4):
                answers.append({"colour": COLOURS[c]["name"], "hex": COLOURS[c]["hex"],
                                "text": q["answers"][self.layout[c]],
                                "correct": self.layout[c] == q["correct"]})
        players = []
        for s in self.list_sessions():
            zone = COLOURS[s.q_region]["name"] if s.q_region is not None else None
            players.append({"name": s.username, "status": s.status, "score": self.scores.get(s.key, 0),
                            "result": s.q_result, "zone": zone})
        return {"phase": self.phase, "seconds_left": self.seconds_left(), "error": self.error,
                "set_id": self.set_id, "set_name": self.set_name, "recording": self.db_session,
                "q_index": self.q_index, "total": len(self.questions),
                "question": q["question"] if q else "", "answers": answers, "players": players,
                "read_seconds": self.read_secs, "answer_seconds": self.answer_secs}

    # ----- frame overlay (called for every streamed frame) -----
    def filter_frame(self, session, jpeg):
        """Returns (jpeg, show_hud)."""
        try:
            phase = self.phase
            if phase == "question" and self.question:
                img = draw_card(self.question, self.layout,
                                f"Q{self.q_index + 1}/{len(self.questions)}   {self.seconds_left()}s")
                return self._encode(img), False

            img = Image.open(io.BytesIO(jpeg)).convert("RGB").resize((SW, SH))
            hud = True
            if phase == "arena":
                draw_strip(img, "Get ready...")
            elif phase == "countdown":
                draw_countdown(img, self.seconds_left(), self.question, self.layout)
            elif phase == "result" and session.q_result:
                win = session.q_result == "win"
                ans = self.question["answers"][self.question["correct"]]
                draw_result(img, win, session.q_region, ans, self.scores.get(session.key, 0))
                hud = False
            elif phase == "finished":
                draw_strip(img, f"Finished! Score: {self.scores.get(session.key, 0)}")
            elif phase == "idle":
                draw_strip(img, "Waiting for teacher...")
            else:
                return jpeg, True
            return self._encode(img), hud
        except Exception as e:
            print(f"[quiz] overlay error: {e}")
            return jpeg, True

    @staticmethod
    def _encode(img):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return buf.getvalue()
