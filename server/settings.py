"""Server configuration, read from config.json next to this file.

On first run config.json is created from config.example.json. Environment
variables override the file:
  PINECRAFT_TEACHER_PASSWORD, PINECRAFT_DB, GEMINI_API_KEY
"""
import json
import os
import shutil

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("PINECRAFT_CONFIG", os.path.join(HERE, "config.json"))
EXAMPLE_PATH = os.path.join(HERE, "config.example.json")

DEFAULT_PASSWORD = "change-me"


def _load():
    if not os.path.exists(CONFIG_PATH) and os.path.exists(EXAMPLE_PATH):
        shutil.copyfile(EXAMPLE_PATH, CONFIG_PATH)
        print(f"[config] created {CONFIG_PATH} from config.example.json")
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise SystemExit(f"[config] could not read {CONFIG_PATH}: {e}")


_cfg = _load()
_quiz = _cfg.get("quiz", {})
_ai = _cfg.get("ai", {})
_stream = _cfg.get("stream", {})

TEACHER_PASSWORD = os.environ.get("PINECRAFT_TEACHER_PASSWORD", _cfg.get("teacher_password", ""))
DB_PATH = os.environ.get("PINECRAFT_DB", _cfg.get("database", "pinecraft.db"))
if not os.path.isabs(DB_PATH):
    DB_PATH = os.path.join(HERE, DB_PATH)

READ_SECS = int(_quiz.get("read_seconds", 8))
ANSWER_SECS = int(_quiz.get("answer_seconds", 10))
RECONNECT_GRACE = float(_stream.get("reconnect_grace_seconds", 30))

AI_ENABLED = bool(_ai.get("enabled", True))
AI_API_KEY = os.environ.get("GEMINI_API_KEY") or _ai.get("api_key", "")
AI_MODEL = _ai.get("model", "gemini-2.5-flash")

if not TEACHER_PASSWORD:
    raise SystemExit("[config] teacher_password is empty in config.json")
if TEACHER_PASSWORD == DEFAULT_PASSWORD:
    print("[config] WARNING: teacher_password is still the default - change it in config.json")
