"""SQLite storage: question sets, quiz sessions, rounds and student responses."""
import json
import os
import sqlite3
import threading
import time

import settings

HERE = os.path.dirname(os.path.abspath(__file__))
LEGACY_QUESTIONS = os.path.join(HERE, "questions.json")

# Limits that keep text readable on the 160x120 Pico frame.
MAX_QUESTION = 200
MAX_ANSWER = 60
WARN_QUESTION = 90      # roughly what fits on the 4-line question card
WARN_ANSWER = 22        # roughly what fits beside a colour swatch

SCHEMA = """
CREATE TABLE IF NOT EXISTS question_sets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id    INTEGER NOT NULL REFERENCES question_sets(id) ON DELETE CASCADE,
    position  INTEGER NOT NULL,
    question  TEXT NOT NULL,
    answers   TEXT NOT NULL,          -- JSON list of 4 strings
    correct   INTEGER NOT NULL        -- 0-3
);
CREATE INDEX IF NOT EXISTS idx_questions_set ON questions(set_id, position);

CREATE TABLE IF NOT EXISTS quiz_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id     INTEGER REFERENCES question_sets(id) ON DELETE SET NULL,
    set_name   TEXT NOT NULL,         -- copied so history survives set edits/deletes
    started_at REAL NOT NULL,
    ended_at   REAL
);
CREATE TABLE IF NOT EXISTS rounds (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     INTEGER NOT NULL REFERENCES quiz_sessions(id) ON DELETE CASCADE,
    q_number       INTEGER NOT NULL,  -- 1-based position in the set
    question       TEXT NOT NULL,
    answers        TEXT NOT NULL,     -- JSON list, original order
    correct        INTEGER NOT NULL,
    played_at      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS responses (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id     INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    player       TEXT NOT NULL,
    zone         TEXT,                -- colour name or NULL (no zone)
    answer_index INTEGER,             -- index into rounds.answers, NULL if no zone
    is_correct   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_responses_round ON responses(round_id);
"""

_lock = threading.RLock()
_conn = None


def conn():
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
        _conn.execute("PRAGMA journal_mode = WAL")
        _conn.executescript(SCHEMA)
        _conn.commit()
    return _conn


def init():
    """Create tables and import the old questions.json once."""
    with _lock:
        c = conn()
        if c.execute("SELECT COUNT(*) FROM question_sets").fetchone()[0] == 0:
            _import_legacy()


def _import_legacy():
    try:
        with open(LEGACY_QUESTIONS, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return
    qs = [q for q, errs, _ in (validate_question(r) for r in raw) if not errs]
    if qs:
        create_set("Starter questions", "Imported from questions.json", qs)
        print(f"[db] imported {len(qs)} questions from questions.json")


# ---------- validation ----------
def validate_question(raw):
    """Return (clean_question, errors, warnings)."""
    errors, warnings = [], []
    if not isinstance(raw, dict):
        return None, ["not an object"], []
    text = str(raw.get("question") or "").strip()
    answers = raw.get("answers")
    correct = raw.get("correct")

    if not text:
        errors.append("question text is empty")
    elif len(text) > MAX_QUESTION:
        errors.append(f"question is longer than {MAX_QUESTION} characters")
    elif len(text) > WARN_QUESTION:
        warnings.append(f"question is {len(text)} characters; it may be cut off on the Pico screen")

    if not isinstance(answers, list) or len(answers) != 4:
        errors.append("needs exactly 4 answers")
        answers = []
    else:
        answers = [str(a or "").strip() for a in answers]
        for i, a in enumerate(answers):
            label = "ABCD"[i]
            if not a:
                errors.append(f"answer {label} is empty")
            elif len(a) > MAX_ANSWER:
                errors.append(f"answer {label} is longer than {MAX_ANSWER} characters")
            elif len(a) > WARN_ANSWER:
                warnings.append(f"answer {label} is {len(a)} characters; it may be cut off on the Pico screen")
        lowered = [a.lower() for a in answers if a]
        if len(set(lowered)) != len(lowered):
            errors.append("two answers are identical")

    if isinstance(correct, bool) or not isinstance(correct, int) or not 0 <= correct < 4:
        errors.append("correct answer must be 0-3")
        correct = 0

    clean = {"question": text, "answers": answers, "correct": correct}
    return clean, errors, warnings


def validate_set(name, questions):
    """Raises ValueError with a readable message when the set cannot be saved."""
    if not str(name or "").strip():
        raise ValueError("Set name is required")
    if not isinstance(questions, list):
        raise ValueError("questions must be a list")
    clean = []
    for i, q in enumerate(questions):
        c, errs, _ = validate_question(q)
        if errs:
            raise ValueError(f"Question {i + 1}: " + "; ".join(errs))
        clean.append(c)
    return str(name).strip()[:120], clean


# ---------- question sets ----------
def _row_set(r, count=None):
    d = {"id": r["id"], "name": r["name"], "description": r["description"],
         "created_at": r["created_at"], "updated_at": r["updated_at"]}
    if count is not None:
        d["question_count"] = count
    return d


def list_sets():
    with _lock:
        rows = conn().execute(
            "SELECT s.*, (SELECT COUNT(*) FROM questions q WHERE q.set_id = s.id) AS n "
            "FROM question_sets s ORDER BY s.updated_at DESC").fetchall()
        return [_row_set(r, r["n"]) for r in rows]


def get_set(set_id):
    with _lock:
        c = conn()
        r = c.execute("SELECT * FROM question_sets WHERE id = ?", (set_id,)).fetchone()
        if not r:
            return None
        qs = c.execute("SELECT question, answers, correct FROM questions "
                       "WHERE set_id = ? ORDER BY position", (set_id,)).fetchall()
        d = _row_set(r, len(qs))
        d["questions"] = [{"question": q["question"], "answers": json.loads(q["answers"]),
                           "correct": q["correct"]} for q in qs]
        return d


def _write_questions(c, set_id, questions):
    c.execute("DELETE FROM questions WHERE set_id = ?", (set_id,))
    c.executemany(
        "INSERT INTO questions (set_id, position, question, answers, correct) VALUES (?, ?, ?, ?, ?)",
        [(set_id, i, q["question"], json.dumps(q["answers"]), q["correct"]) for i, q in enumerate(questions)])


def create_set(name, description, questions):
    name, questions = validate_set(name, questions)
    now = time.time()
    with _lock:
        c = conn()
        cur = c.execute("INSERT INTO question_sets (name, description, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?)", (name, str(description or "")[:500], now, now))
        _write_questions(c, cur.lastrowid, questions)
        c.commit()
        return cur.lastrowid


def update_set(set_id, name, description, questions):
    name, questions = validate_set(name, questions)
    with _lock:
        c = conn()
        cur = c.execute("UPDATE question_sets SET name = ?, description = ?, updated_at = ? WHERE id = ?",
                        (name, str(description or "")[:500], time.time(), set_id))
        if cur.rowcount == 0:
            return False
        _write_questions(c, set_id, questions)
        c.commit()
        return True


def delete_set(set_id):
    with _lock:
        c = conn()
        cur = c.execute("DELETE FROM question_sets WHERE id = ?", (set_id,))
        c.commit()
        return cur.rowcount > 0


def duplicate_set(set_id):
    s = get_set(set_id)
    if not s:
        return None
    return create_set(s["name"] + " (copy)", s["description"], s["questions"])


# ---------- quiz sessions ----------
def start_session(set_id, set_name):
    with _lock:
        c = conn()
        cur = c.execute("INSERT INTO quiz_sessions (set_id, set_name, started_at) VALUES (?, ?, ?)",
                        (set_id, set_name, time.time()))
        c.commit()
        return cur.lastrowid


def end_session(session_id):
    """Close a session. Sessions where no round was played are removed."""
    if session_id is None:
        return
    with _lock:
        c = conn()
        n = c.execute("SELECT COUNT(*) FROM rounds WHERE session_id = ?", (session_id,)).fetchone()[0]
        if n == 0:
            c.execute("DELETE FROM quiz_sessions WHERE id = ?", (session_id,))
        else:
            c.execute("UPDATE quiz_sessions SET ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                      (time.time(), session_id))
        c.commit()


def close_open_sessions():
    """Called at start-up: anything still open was interrupted by a restart."""
    with _lock:
        c = conn()
        for (sid,) in c.execute("SELECT id FROM quiz_sessions WHERE ended_at IS NULL").fetchall():
            end_session(sid)


def record_round(session_id, q_number, question, results):
    """results: [{"player", "zone", "answer_index", "is_correct"}]."""
    with _lock:
        c = conn()
        cur = c.execute("INSERT INTO rounds (session_id, q_number, question, answers, correct, played_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (session_id, q_number, question["question"], json.dumps(question["answers"]),
                         question["correct"], time.time()))
        rid = cur.lastrowid
        c.executemany("INSERT INTO responses (round_id, player, zone, answer_index, is_correct) "
                      "VALUES (?, ?, ?, ?, ?)",
                      [(rid, r["player"], r["zone"], r["answer_index"], int(r["is_correct"])) for r in results])
        c.commit()
        return rid


def list_sessions():
    with _lock:
        rows = conn().execute("""
            SELECT s.*,
                   (SELECT COUNT(*) FROM rounds r WHERE r.session_id = s.id) AS n_rounds,
                   (SELECT COUNT(DISTINCT p.player) FROM responses p JOIN rounds r ON r.id = p.round_id
                     WHERE r.session_id = s.id) AS n_players,
                   (SELECT AVG(p.is_correct) FROM responses p JOIN rounds r ON r.id = p.round_id
                     WHERE r.session_id = s.id) AS accuracy
            FROM quiz_sessions s ORDER BY s.started_at DESC""").fetchall()
        return [{"id": r["id"], "set_id": r["set_id"], "set_name": r["set_name"],
                 "started_at": r["started_at"], "ended_at": r["ended_at"],
                 "rounds": r["n_rounds"], "players": r["n_players"],
                 "accuracy": r["accuracy"]} for r in rows]


def get_session(session_id):
    with _lock:
        c = conn()
        s = c.execute("SELECT * FROM quiz_sessions WHERE id = ?", (session_id,)).fetchone()
        if not s:
            return None
        rounds = []
        for r in c.execute("SELECT * FROM rounds WHERE session_id = ? ORDER BY played_at", (session_id,)):
            answers = json.loads(r["answers"])
            resp = [{"player": p["player"], "zone": p["zone"], "answer_index": p["answer_index"],
                     "answer": answers[p["answer_index"]] if p["answer_index"] is not None else None,
                     "is_correct": bool(p["is_correct"])}
                    for p in c.execute("SELECT * FROM responses WHERE round_id = ? ORDER BY player", (r["id"],))]
            rounds.append({"id": r["id"], "q_number": r["q_number"], "question": r["question"],
                           "answers": answers, "correct": r["correct"], "played_at": r["played_at"],
                           "responses": resp})
        return {"id": s["id"], "set_id": s["set_id"], "set_name": s["set_name"],
                "started_at": s["started_at"], "ended_at": s["ended_at"], "rounds": rounds}


def delete_session(session_id):
    with _lock:
        c = conn()
        cur = c.execute("DELETE FROM quiz_sessions WHERE id = ?", (session_id,))
        c.commit()
        return cur.rowcount > 0
