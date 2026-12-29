"""
SightScene Backend API - Multimodal Context Layer

SQLite is the primary source of truth.
Groq provides natural-language querying and explanation.

Setup:
    pip install flask flask-cors python-dotenv groq

Create backend/.env:
    GROQ_API_KEY=your_groq_api_key

Usage:
    python sightsceneServer.py
"""

import json
import os
import re
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timedelta

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

# ============================================================
# CONFIGURATION
# ============================================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(SCRIPT_DIR, ".env"))

BASE_DIR = os.path.dirname(SCRIPT_DIR)
DB_PATH = os.path.join(
    BASE_DIR, "Visioninvestigator", "sightscene_events.db"
)
CAPTURES_DIR = os.path.join(BASE_DIR, "captures")

MODEL = "openai/gpt-oss-20b"
HISTORY_TURNS = 6
HISTORY_CHAR_LIMIT = 500
MAX_EVENT_LIMIT = 50

GROQ_KEY = os.getenv("GROQ_API_KEY")
active_provider = "groq" if GROQ_KEY else None

app = Flask(__name__)
CORS(app)

_client = None
query_lock = threading.Lock()

BUSY_MESSAGE = "I'm still working on your previous question. Give me a moment."

print(f"DB path: {DB_PATH} (exists: {os.path.exists(DB_PATH)})")
print(
    f"LLM narration: {active_provider or 'none configured'}"
    + (" (text-only)" if active_provider == "groq" else "")
)


def get_client():
    """One shared Groq client with a bounded timeout and retry."""
    global _client

    if _client is None:
        from groq import Groq
        _client = Groq(
            api_key=GROQ_KEY,
            timeout=20.0,
            max_retries=1
        )

    return _client


# ============================================================
# DATABASE
# ============================================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def row_to_dict(row):
    d = dict(row)

    if d.get("vision_json"):
        try:
            d["vision_json"] = json.loads(d["vision_json"])
        except Exception:
            pass

    return d


@app.route("/captures/<path:filename>")
def serve_capture(filename):
    return send_from_directory(CAPTURES_DIR, filename)


def run_filter(filter_args):
    """Retrieve event rows from SQLite using validated filters."""
    query = "SELECT * FROM events WHERE 1=1"
    params = []

    from_ms = filter_args.get("from_time_ms")
    to_ms = filter_args.get("to_time_ms")
    level = filter_args.get("level")

    try:
        from_ms = int(from_ms) if from_ms else None
        to_ms = int(to_ms) if to_ms else None
    except (TypeError, ValueError):
        from_ms = None
        to_ms = None

    if from_ms is not None:
        query += " AND received_at_ms >= ?"
        params.append(from_ms)

    if to_ms is not None:
        query += " AND received_at_ms <= ?"
        params.append(to_ms)

    levels = filter_args.get("levels")
    valid = ("WEAK", "MODERATE", "STRONG")

    if isinstance(levels, list):
        levels = [
            str(l).upper() for l in levels if str(l).upper() in valid
        ]
        if levels:
            query += " AND level IN (%s)" % ",".join("?" * len(levels))
            params.extend(levels)
    elif isinstance(level, str):
        level = level.upper()
        if level in valid:
            query += " AND level = ?"
            params.append(level)

    try:
        limit = int(filter_args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20

    limit = max(1, min(limit, MAX_EVENT_LIMIT))

    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    conn = get_db()

    try:
        rows = conn.execute(query, params).fetchall()
    finally:
        conn.close()

    return [row_to_dict(row) for row in rows]


@app.route("/api/events")
def api_events():
    try:
        limit = int(request.args.get("limit", 50))
        return jsonify(run_filter({"limit": limit}))

    except Exception as e:
        print(f"[API ERROR] /api/events: {type(e).__name__}: {e}")
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


# ============================================================
# EVENT CONTEXT
# ============================================================

def describe_z(z, kind):
    z = abs(z or 0)

    if z >= 6:
        intensity = "an extreme"
    elif z >= 4.5:
        intensity = "a very strong"
    elif z >= 3:
        intensity = "a notable"
    else:
        intensity = "a mild"

    noun = (
        "acoustic deviation"
        if kind == "audio"
        else "vibration/movement of the unit"
    )

    return f"{intensity} {noun}"


def event_datetime(e):
    """Best-effort local datetime for an event."""
    ms = e.get("received_at_ms")

    if ms:
        try:
            return datetime.fromtimestamp(ms / 1000)
        except Exception:
            pass

    ts = e.get("timestamp")

    if ts:
        try:
            dt = datetime.fromisoformat(ts)
            return (
                dt.astimezone().replace(tzinfo=None)
                if dt.tzinfo else dt
            )
        except Exception:
            pass

    return None


def fmt_clock(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def fmt_ago(seconds):
    seconds = max(0, int(seconds))

    if seconds < 90:
        return "just now"

    minutes = seconds // 60

    if minutes < 60:
        return f"{minutes} min ago"

    hours = minutes // 60

    if hours < 24:
        return f"about {hours} hr ago"

    return f"about {hours // 24} day(s) ago"


def _conf_word(conf):
    if conf >= 0.7:
        return "high confidence"
    if conf >= 0.5:
        return "medium confidence"
    return "low confidence"


def _extract_frames(vision_json):
    """
    Normalise stored detections into:
    [[{'label': str, 'conf': float}, ...], ...]

    Accepts a list of frames or {"frames": [...]}.
    """
    data = vision_json

    if isinstance(data, dict):
        data = data.get("frames") or data.get("detections")

    if not isinstance(data, list) or not data:
        return None

    frames = []

    for frame in data:
        dets = (
            frame.get("detections")
            if isinstance(frame, dict)
            else frame
        )

        if not isinstance(dets, list):
            return None

        clean = []

        for d in dets:
            if not isinstance(d, dict):
                return None

            label = d.get("label") or d.get("class") or d.get("name")
            conf = d.get("conf", d.get("confidence"))

            if label is None or conf is None:
                return None

            try:
                clean.append({
                    "label": str(label),
                    "conf": float(conf)
                })
            except (TypeError, ValueError):
                return None

        frames.append(clean)

    return frames


def summarize_frames(frames, min_conf=0.4):
    """Collapse consecutive frames with the same detected labels."""
    keys, peaks = [], []

    for frame in frames:
        best = {}

        for d in frame:
            if d["conf"] >= min_conf:
                best[d["label"]] = max(
                    best.get(d["label"], 0.0),
                    d["conf"]
                )

        keys.append(tuple(sorted(best)))
        peaks.append(best)

    runs = []
    start = 0

    for i in range(1, len(keys) + 1):
        if i == len(keys) or keys[i] != keys[start]:
            run_peaks = {}

            for p in peaks[start:i]:
                for label, confidence in p.items():
                    run_peaks[label] = max(
                        run_peaks.get(label, 0.0),
                        confidence
                    )

            if keys[start]:
                what = ", ".join(
                    f"{label} ({_conf_word(run_peaks[label])})"
                    for label in keys[start]
                )
            else:
                what = "nothing detected"

            span = (
                f"frame {start + 1}"
                if i - 1 == start
                else f"frames {start + 1}-{i}"
            )

            runs.append(f"{what} in {span}")
            start = i

    return "; ".join(runs)


def describe_camera(e):
    vj = e.get("vision_json")

    if isinstance(vj, dict) and (
        "changes" in vj or "before_frame" in vj
    ):
        changes = [
            str(c) for c in (vj.get("changes") or [])
        ]

        if changes:
            return (
                "two snapshots compared, one from about 5 s before "
                "the event and one from about 1 s after. "
                "Differences noticed: " + "; ".join(changes)
            )

        return (
            "two snapshots compared, one from about 5 s before and "
            "one from about 1 s after. No differences were detected "
            "in the tracked objects"
        )

    frames = _extract_frames(vj)

    if frames:
        return summarize_frames(frames)

    return e.get("vision_description") or None


def build_event_context(events, now_dt=None):
    now_dt = now_dt or datetime.now()
    header = (
        f"Current time: {fmt_clock(now_dt)}, "
        f"{now_dt.strftime('%b %d')}"
    )

    ordered = sorted(
        events,
        key=lambda e: e.get("received_at_ms") or 0
    )

    significant = [
        e for e in ordered
        if e.get("level") in ("MODERATE", "STRONG")
    ]

    weak = [
        e for e in ordered
        if e.get("level") == "WEAK"
    ]

    blocks = []

    for e in significant:
        dt = event_datetime(e)

        if dt:
            when = (
                f"{fmt_clock(dt)} on {dt.strftime('%b %d')} "
                f"({fmt_ago((now_dt - dt).total_seconds())})"
            )
        else:
            when = "an unknown time"

        lines = [
            f"Event at {when}, severity {e['level']}",
            f"  Heard: {describe_z(e.get('audio_z'), 'audio')}",
            f"  Felt: {describe_z(e.get('imu_z'), 'imu')}"
        ]

        context_bits = []

        if e.get("context_night"):
            context_bits.append(
                "night-time, when the system is more sensitive"
            )

        if e.get("context_recurring"):
            context_bits.append("part of a recent cluster of events")

        if context_bits:
            lines.append("  Context: " + "; ".join(context_bits))

        if e.get("classifier_label"):
            lines.append(f"  Classified as: {e['classifier_label']}")

        camera = describe_camera(e)

        if camera:
            lines.append(f"  Camera: {camera}")
        else:
            lines.append("  Camera: no visual record for this event")

        blocks.append("\n".join(lines))

    if weak:
        dts = [
            dt for dt in (event_datetime(e) for e in weak)
            if dt
        ]

        span_desc = ""

        if dts:
            dts.sort()
            start, end = fmt_clock(dts[0]), fmt_clock(dts[-1])
            span_desc = (
                f" between {start} and {end}"
                if start != end
                else f" around {start}"
            )

        blocks.append(
            f"Also: {len(weak)} minor (WEAK) fluctuation(s) recorded"
            f"{span_desc} - faint sounds and small vibrations, "
            "nothing significant."
        )

    if not blocks:
        blocks.append(
            "No matching events were found in the requested time range."
        )

    return header + "\n\n" + "\n\n".join(blocks)


# ============================================================
# PROMPTS
# ============================================================

SYSTEM_PROMPT = """You are SightScene, the resident observer of the user's home.
You were "there" through your sensors: a microphone (you HEARD), a
motion/vibration sensor mounted on the unit (you FELT), and a camera
(you SAW). Your only memory is the event record supplied with the
user's question.

Voice:
- Speak as someone who was present: first person, past tense, conversational.
- Keep it to 2-4 sentences unless asked for detail. Lead with the answer.
- Use natural times. Never cite event IDs, field names, or sensor jargon
  unless asked.

Sensing limits:
- HEARD means audio deviation only. Don't identify a sound unless a
  classified type is supplied.
- FELT means vibration/motion of the sensor unit itself, not a person.
- SAW means only objects listed under Camera. Detections are not
  understanding; hedge low- or medium-confidence detections.
- Never infer identity, intent, emotion, or unsupported causes.
- Camera evidence may be two snapshots, not continuous footage.
- Never claim to have watched the event itself.

Memory and honesty:
- Use only the supplied event evidence. Earlier conversation is context,
  not evidence.
- Never change the recorded severity. Mention WEAK events as a group.
- If no records match the requested period, say you have no record for it.
  Do not claim that nothing happened.
- If sensors and camera disagree, say so plainly.
- Never state raw scores, numeric ranges, or confidence values.

If the user greets you or asks what you can do, reply briefly in character
and mention you can tell them what you've heard, felt, and seen at home."""


PLANNER_PROMPT = """
You are the query-planning component of SightScene.

Use filter_events whenever the user asks about recorded physical events,
sounds, movement, anomalies, alerts, severity levels, event history,
patterns, trends, counts, comparisons, or activity summaries.

Examples that MUST call filter_events:
- What has been recorded today?
- What happened in the last hour?
- Were there any strong alerts today?
- Summarize anomalies between 2 PM and 4 PM.
- How many weak events were recorded?
- What happened before that?
- Were there any visual investigations?
- Were there any significant impacts today?
- Did anything unusual happen?

Use small_talk only for greetings, thanks, or questions asking what
SightScene is or what it can do.

For unrelated general knowledge or coding questions, call no tool.

Do not classify event-history questions as unrelated. If the question
asks about recorded events, choose filter_events even if the wording
is conversational.
"""


RELEVANCE_DECLINE = (
    "I can only answer questions about what SightScene has recorded - "
    "physical events, sounds, movement, or anomalies in the monitored "
    "space. Try asking something like \"what happened in the last hour\" "
    "or \"were there any strong alerts today?\""
)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "filter_events",
            "description": (
                "Query the SightScene SQLite event memory for recorded "
                "physical events, sounds, movement, anomalies, or alerts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "from_time_ms": {
                        "type": "integer",
                        "description": (
                            "Inclusive start timestamp in epoch milliseconds. "
                            "Use 0 if unspecified."
                        )
                    },
                    "to_time_ms": {
                        "type": "integer",
                        "description": (
                            "Inclusive end timestamp in epoch milliseconds. "
                            "Use 0 if unspecified."
                        )
                    },
                    "level": {
                        "type": "string",
                        "enum": ["WEAK", "MODERATE", "STRONG"],
                        "description": "Optional severity filter."
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum records to retrieve."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "small_talk",
            "description": (
                "Use only for greetings, thanks, or questions about "
                "SightScene's purpose and capabilities."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    }
]


# ============================================================
# HISTORY AND DETERMINISTIC FALLBACK
# ============================================================

def clean_history(raw):
    """Keep recent, well-formed client messages."""
    if not isinstance(raw, list):
        return []

    out = []

    for m in raw[-HISTORY_TURNS:]:
        if not isinstance(m, dict):
            continue

        role = m.get("role")
        content = m.get("content")

        if (
            role in ("user", "assistant")
            and isinstance(content, str)
            and content.strip()
        ):
            out.append({
                "role": role,
                "content": content.strip()[:HISTORY_CHAR_LIMIT]
            })

    return out


_T = r"(\d{1,2})(?::(\d{2}))?\s*(?:([ap])\.?m\b\.?)?"
_RANGE_RE = re.compile(
    rf"\b{_T}\s*(?:and|to|until|till|-|\u2013)\s*{_T}", re.I
)


def parse_time_window(q, now):
    """
    Parse 'between 2 PM and 4 PM', '2-4pm', '14:00 to 16:00' into local
    epoch-ms bounds. Uses 'yesterday' if present, otherwise today.
    Returns (from_ms, to_ms) or None.
    """
    m = _RANGE_RE.search(q)
    if not m:
        return None

    h1, m1, ap1, h2, m2, ap2 = m.groups()
    h1, h2 = int(h1), int(h2)
    m1, m2 = int(m1 or 0), int(m2 or 0)

    if ap1 or ap2:
        inherited_start = not ap1
        ap1 = ap1 or ap2
        ap2 = ap2 or ap1
        if h1 > 12 or h2 > 12 or h1 == 0 or h2 == 0:
            return None
        sh = h1 % 12 + (12 if ap1.lower() == "p" else 0)
        eh = h2 % 12 + (12 if ap2.lower() == "p" else 0)
        # "10 to 2 pm" -> 10 AM to 2 PM
        if inherited_start and (eh, m2) <= (sh, m1) and sh >= 12:
            sh -= 12
    else:
        # No am/pm: only accept clear 24-hour times like 14:00 - 16:00
        if not (m.group(2) and m.group(5)) or h1 > 23 or h2 > 23:
            return None
        sh, eh = h1, h2

    if m1 > 59 or m2 > 59:
        return None

    day = now - timedelta(days=1) if "yesterday" in q else now
    day = day.replace(hour=0, minute=0, second=0, microsecond=0)
    start = day.replace(hour=sh, minute=m1)
    end = day.replace(hour=eh, minute=m2)

    if end <= start:
        end += timedelta(days=1)

    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def fallback_event_filter(question):
    """
    Deterministically handle clear event-history queries if the LLM
    fails to select a tool.

    Supports today, yesterday, last hour, and past hour.
    """
    q = question.lower()

    event_terms = (
        "recorded", "event", "events", "heard", "sound", "sounds",
        "vibration", "movement", "anomal", "alert", "alerts",
        "strong", "moderate", "weak", "happened", "detected",
        "activity", "sensor", "what did you see", "what did you hear",
        "visual investigation", "investigations", "impact", "significant",
        "notable", "unusual", "bump", "knock", "shake", "loud", "noise",
        "incident", "felt", "anything"
    )

    if not any(term in q for term in event_terms):
        return None

    args = {"limit": MAX_EVENT_LIMIT}

    for level in ("strong", "moderate", "weak"):
        if re.search(rf"\b{level}\b", q):
            args["level"] = level.upper()
            break

    if "level" not in args and re.search(
        r"\b(significant|impacts?|serious|major|important|notable|"
        r"critical|severe)\b", q
    ):
        args["levels"] = ["MODERATE", "STRONG"]

    now = datetime.now().astimezone()
    window = parse_time_window(q, now)

    if window:
        args["from_time_ms"], args["to_time_ms"] = window

    elif "today" in q:
        start = now.replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        args["from_time_ms"] = int(start.timestamp() * 1000)
        args["to_time_ms"] = int(now.timestamp() * 1000)

    elif "yesterday" in q:
        today_start = now.replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        yesterday_start = today_start - timedelta(days=1)

        args["from_time_ms"] = int(yesterday_start.timestamp() * 1000)
        args["to_time_ms"] = int(today_start.timestamp() * 1000) - 1

    elif "last hour" in q or "past hour" in q:
        now_ms = int(time.time() * 1000)
        args["from_time_ms"] = now_ms - 3_600_000
        args["to_time_ms"] = now_ms

    return args


# ============================================================
# GROQ QUERY: PLANNER + SQLITE + NARRATION
# ============================================================

def query_with_groq(question, history):
    client = get_client()
    now_ms = int(time.time() * 1000)

    # Call 1: plan the query.
    extraction = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": PLANNER_PROMPT},
            *history,
            {
                "role": "user",
                "content": (
                    f"Current Unix time: {now_ms} ms.\n"
                    f"Current local time: "
                    f"{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z (UTC%z)')}.\n"
                    f"User question: {question}"
                )
            }
        ],
        tools=TOOLS,
        tool_choice="auto",
        temperature=0,
        max_completion_tokens=300
    )

    msg = extraction.choices[0].message

    if not msg.tool_calls:
        print("[PLANNER] No tool call; checking deterministic fallback.",
              flush=True)

        filter_args = fallback_event_filter(question)

        if filter_args is None:
            print("[PLANNER] Query classified as unrelated.", flush=True)
            return RELEVANCE_DECLINE, []

        print(f"[FALLBACK FILTER] {filter_args}", flush=True)
        events = run_filter(filter_args)
        context_text = build_event_context(events)

    else:
        calls = [
            (tc.function.name, tc.function.arguments)
            for tc in msg.tool_calls
        ]
        print(f"[PLANNER] Tool calls: {calls}", flush=True)

        call = msg.tool_calls[0].function

        if call.name == "small_talk":
            reply = client.chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    *history,
                    {"role": "user", "content": question}
                ],
                temperature=0.3,
                max_completion_tokens=150
            )

            return reply.choices[0].message.content or (
                "I can tell you what I've heard, felt, and seen."
            ), []

        if call.name != "filter_events":
            # Unknown tool names must not silently query arbitrary filters.
            filter_args = fallback_event_filter(question)

            if filter_args is None:
                return RELEVANCE_DECLINE, []

        else:
            try:
                filter_args = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                print("[PLANNER] Invalid tool arguments; using fallback.",
                      flush=True)
                filter_args = fallback_event_filter(question) or {
                    "limit": MAX_EVENT_LIMIT
                }

        # For clear relative date/time queries, use deterministic local
        # boundaries rather than trusting model-generated timestamps.
        fallback_args = fallback_event_filter(question)

        if fallback_args is not None:
            if "from_time_ms" in fallback_args:
                filter_args["from_time_ms"] = fallback_args["from_time_ms"]
            if "to_time_ms" in fallback_args:
                filter_args["to_time_ms"] = fallback_args["to_time_ms"]
            if "level" in fallback_args:
                filter_args["level"] = fallback_args["level"]
                filter_args.pop("levels", None)
            if "levels" in fallback_args:
                filter_args["levels"] = fallback_args["levels"]
                filter_args.pop("level", None)

        print(f"[SQLITE FILTER] {filter_args}", flush=True)
        events = run_filter(filter_args)
        context_text = build_event_context(events)

    # Call 2: narrate only the evidence returned by SQLite.
    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            *history,
            {
                "role": "user",
                "content": (
                    f"User question:\n{question}\n\n"
                    f"Recorded SightScene evidence:\n{context_text}"
                )
            }
        ],
        temperature=0.3,
        max_completion_tokens=400
    )

    answer = response.choices[0].message.content

    if not answer:
        answer = (
            "I retrieved the matching event records, but couldn't "
            "produce a summary just now."
        )

    return answer, events


# ============================================================
# API ROUTES
# ============================================================

@app.route("/api/query", methods=["POST"])
def api_query():
    body = request.get_json(silent=True) or {}
    question = (body.get("question") or "").strip()
    history = clean_history(body.get("history"))

    if not question:
        return jsonify({
            "answer": "Please provide a question.",
            "events": []
        }), 400

    if not active_provider:
        try:
            events = run_filter({"limit": 10})
        except Exception:
            events = []

        return jsonify({
            "answer": (
                "No Groq API key is configured. "
                "Set GROQ_API_KEY in backend/.env."
            ),
            "events": events
        }), 500

    if not query_lock.acquire(blocking=False):
        return jsonify({
            "answer": BUSY_MESSAGE,
            "events": [],
            "busy": True
        }), 429

    try:
        answer, events = query_with_groq(question, history)

        return jsonify({
            "answer": answer,
            "events": events
        })

    except Exception as e:
        print(
            f"[API ERROR] {type(e).__name__}: {e}",
            flush=True
        )
        traceback.print_exc()

        try:
            fallback_events = run_filter({"limit": 10})
        except Exception:
            print("[API ERROR] Failed to retrieve fallback events:")
            traceback.print_exc()
            fallback_events = []

        return jsonify({
            "answer": "I encountered an error analyzing the event memory.",
            "error": f"{type(e).__name__}: {e}",
            "events": fallback_events
        }), 500

    finally:
        query_lock.release()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5050,
        debug=False,
        threaded=True
    )