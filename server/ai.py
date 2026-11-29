"""Optional AI question generation with Google Gemini.

Enabled when config.json has ai.enabled = true and an API key is available
(ai.api_key or the GEMINI_API_KEY environment variable). Uses the Gemini REST
API through the standard library, so no extra packages are needed.

generate() returns draft questions plus an error report. Nothing is saved:
the teacher reviews the drafts in the editor and saves them into a set.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import db
import settings

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_COUNT = 20

QUESTIONS_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "questions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "question": {"type": "STRING"},
                    "answers": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "correct": {"type": "INTEGER"},
                },
                "required": ["question", "answers", "correct"],
                "propertyOrdering": ["question", "answers", "correct"],
            },
        },
    },
    "required": ["questions"],
}

REVIEW_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "reviews": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "index": {"type": "INTEGER"},
                    "verdict": {"type": "STRING", "enum": ["ok", "warning", "error"]},
                    "comment": {"type": "STRING"},
                },
                "required": ["index", "verdict", "comment"],
                "propertyOrdering": ["index", "verdict", "comment"],
            },
        },
    },
    "required": ["reviews"],
}

GENERATE_SYSTEM = (
    "You write multiple-choice quiz questions for school students. The quiz is played "
    "inside Minecraft: each of the four answers is a coloured zone that students walk "
    "into, and the text is shown on a very small 160x120 pixel screen.\n"
    f"Keep every question under {db.WARN_QUESTION} characters and every answer under "
    f"{db.WARN_ANSWER} characters. Each question has exactly 4 answers and exactly one "
    "correct answer; `correct` is its 0-based index. Vary the position of the correct "
    "answer. Wrong answers should be plausible but clearly wrong to someone who knows "
    "the topic. Avoid 'all of the above' / 'none of the above' and trick questions. "
    "Only write questions whose answers are well-established facts."
)

REVIEW_SYSTEM = (
    "You are checking a teacher's multiple-choice quiz before it is used in class. For "
    "each question, independently work out the right answer and compare it with the "
    "marked one. Report verdict 'error' if the marked answer is wrong, more than one "
    "answer is correct, or the question is factually flawed; 'warning' if it is "
    "ambiguous, too hard or too easy for the stated level, or badly worded; otherwise "
    "'ok'. Keep each comment to one short sentence; for 'ok' the comment can be empty."
)


def available():
    """(enabled, reason) for the dashboard."""
    if not settings.AI_ENABLED:
        return False, "AI is turned off in config.json (ai.enabled)."
    if not settings.AI_API_KEY:
        return False, "No API key. Set ai.api_key in config.json or the GEMINI_API_KEY environment variable."
    return True, ""


def _api_error(code, body):
    try:
        msg = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        msg = body[:200]
    if code in (400, 403) and "API key" in msg:
        return "The Gemini API key was rejected."
    if code == 429:
        if "limit: 0" in msg:
            return (f"Model '{settings.AI_MODEL}' is not available on your Gemini plan (quota is 0). "
                    "Pick another model in ai.model in config.json, e.g. gemini-3.5-flash-lite.")
        return "Gemini rate limit or quota reached - wait a moment and try again."
    if code == 503:
        return f"Model '{settings.AI_MODEL}' is overloaded right now - try again or pick another model."
    if code == 404:
        return f"Model '{settings.AI_MODEL}' not found - check ai.model in config.json."
    return f"Gemini API error {code}: {msg}"


def _call(system, prompt, schema):
    """One structured-output request. Returns (data, error_message)."""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "maxOutputTokens": 16000,
        },
    }
    req = urllib.request.Request(
        API_URL.format(model=urllib.parse.quote(settings.AI_MODEL, safe="")),
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": settings.AI_API_KEY},
        method="POST")
    resp = None
    for attempt in range(3):                 # retry transient failures
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                resp = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            err = _api_error(e.code, e.read().decode("utf-8", "replace"))
            if e.code not in (429, 500, 502, 503, 504) or attempt == 2:
                return None, err
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 2:
                return None, "Could not reach the Gemini API (check the internet connection)."
        except ValueError:
            return None, "Gemini returned an unreadable response."
        time.sleep(2 * (attempt + 1))

    block = (resp.get("promptFeedback") or {}).get("blockReason")
    if block:
        return None, f"Gemini blocked this request ({block})."
    cands = resp.get("candidates") or []
    if not cands:
        return None, "Gemini returned no answer."
    reason = cands[0].get("finishReason", "")
    if reason == "MAX_TOKENS":
        return None, "The response was cut off - ask for fewer questions."
    if reason in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
        return None, f"Gemini declined this topic ({reason})."
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    try:
        return json.loads(text), None
    except ValueError:
        return None, "Gemini returned invalid JSON."


def generate(topic, count=10, level="", notes=""):
    """Returns {"ok", "error", "questions", "report"}.

    report = {"summary", "items": [{"index", "severity", "source", "message"}]}
    Questions that fail validation are kept (so the teacher can fix them) but flagged.
    """
    ok, reason = available()
    if not ok:
        return {"ok": False, "error": reason, "questions": [], "report": None}
    topic = str(topic or "").strip()[:300]
    if not topic:
        return {"ok": False, "error": "Enter a topic.", "questions": [], "report": None}
    try:
        count = max(1, min(MAX_COUNT, int(count)))
    except (TypeError, ValueError):
        count = 10

    prompt = f"Topic: {topic}\nNumber of questions: {count}\n"
    if level:
        prompt += f"Student level: {str(level)[:100]}\n"
    if notes:
        prompt += f"Teacher's notes: {str(notes)[:1000]}\n"

    data, err = _call(GENERATE_SYSTEM, prompt, QUESTIONS_SCHEMA)
    if err:
        return {"ok": False, "error": err, "questions": [], "report": None}

    items, questions = [], []
    raw = data.get("questions", [])
    if len(raw) != count:
        items.append({"index": None, "severity": "warning", "source": "check",
                      "message": f"Asked for {count} questions, received {len(raw)}."})

    seen = {}
    for q in raw:
        clean, errs, warns = db.validate_question(q)
        if clean is None:
            continue
        i = len(questions)
        questions.append(clean)
        items += [{"index": i, "severity": "error", "source": "check", "message": m} for m in errs]
        items += [{"index": i, "severity": "warning", "source": "check", "message": m} for m in warns]
        key = clean["question"].lower()
        if key in seen:
            items.append({"index": i, "severity": "warning", "source": "check",
                          "message": f"Duplicate of question {seen[key] + 1}."})
        seen.setdefault(key, i)

    # second pass: an independent answer check
    review_ok = False
    if questions:
        listing = "\n".join(
            f"{i}. {q['question']}\n" + "\n".join(f"   {j}) {a}" for j, a in enumerate(q["answers"]))
            + f"\n   marked correct: {q['correct']}"
            for i, q in enumerate(questions))
        rprompt = f"Topic: {topic}\n" + (f"Student level: {level}\n" if level else "") + "\n" + listing
        rdata, rerr = _call(REVIEW_SYSTEM, rprompt, REVIEW_SCHEMA)
        if rerr:
            items.append({"index": None, "severity": "warning", "source": "review",
                          "message": f"Answer check could not run: {rerr}"})
        else:
            review_ok = True
            for r in rdata.get("reviews", []):
                i = r.get("index")
                if not isinstance(i, int) or not 0 <= i < len(questions) or r.get("verdict") == "ok":
                    continue
                items.append({"index": i, "severity": r["verdict"], "source": "review",
                              "message": r.get("comment") or "Flagged by the answer check."})

    errors = sum(1 for x in items if x["severity"] == "error")
    warnings = sum(1 for x in items if x["severity"] == "warning")
    summary = f"{len(questions)} questions generated, {errors} error(s), {warnings} warning(s)."
    if not review_ok and questions:
        summary += " Answers were NOT independently checked."
    return {"ok": True, "error": "", "questions": questions,
            "report": {"summary": summary, "errors": errors, "warnings": warnings,
                       "reviewed": review_ok, "items": items}}
