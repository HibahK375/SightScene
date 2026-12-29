"""
Event memory logger for SightScene.

Subscribes to envmonitor/event (every fused decision) and envmonitor/vision
(object detection results, only present during STRONG-triggered
investigations). Writes everything into a single SQLite table - this is
the "Remember" stage the LLM query layer reads from.

Also sends an email alert on STRONG events (rate-limited), so the user
knows to go check the dashboard.

Stores the context breakdown (effective threshold, whether night/recurrence
adjustments were active) alongside each event, so the LLM can explain WHY
something was classified the way it was, not just report raw z-scores.

Also stores received_at_ms - a reliable epoch-millisecond integer,
separate from the human-readable "timestamp" string - because filtering
by comparing ISO-format text strings against SQLite's datetime() output
doesn't reliably match on format (timezone offsets, millisecond precision,
'T' vs space separator). Numeric comparison on received_at_ms is what
sightsceneServer.py actually filters on.

Setup:
    pip install paho-mqtt python-dotenv

    Create a .env file in this same folder (fyp/) with:
        EMAIL_SENDER=youraddress@gmail.com
        EMAIL_PASSWORD=your-gmail-app-password
        EMAIL_RECIPIENT=whoever-should-get-alerts@example.com
    Optional (defaults shown):
        SMTP_SERVER=smtp.gmail.com
        SMTP_PORT=587

Usage:
    python eventMemoryLogger.py --broker 192.168.1.100
"""

import argparse
import json
import os
import smtplib
import sqlite3
import time
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import paho.mqtt.client as mqtt
from dotenv import load_dotenv

# ============================================================
# CONFIGURATION
# ============================================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(SCRIPT_DIR, ".env"))

TOPIC_EVENT = "envmonitor/event"
TOPIC_VISION = "envmonitor/vision"

DB_PATH = os.path.join(SCRIPT_DIR, "Visioninvestigator", "sightscene_events.db")
CAPTURES_DIR = os.path.join(SCRIPT_DIR, "captures")

VISION_MATCH_WINDOW_S = 90

# ============================================================
# EMAIL ALERT CONFIG
# ============================================================

EMAIL_SENDER="hibahk375@gmail.com"
EMAIL_PASSWORD="kwxr zpiw pmio vaaz"
EMAIL_RECIPIENT="khatkhatayhibah@gmail.com"
SMTP_SERVER="smtp.gmail.com"
SMTP_PORT=587
EMAIL_COOLDOWN_S = 60
_last_email_time = 0


# ============================================================
# DATABASE
# ============================================================

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_time_ms INTEGER,
            received_at_ms INTEGER,
            timestamp TEXT,
            level TEXT,
            audio_z REAL,
            imu_z REAL,
            classifier_label TEXT,
            vision_json TEXT,
            vision_description TEXT,
            effective_threshold REAL,
            context_night INTEGER,
            context_recurring INTEGER
        )
    """)

    # Adds new columns if this is an existing DB from before these fields
    # existed - CREATE TABLE IF NOT EXISTS alone won't add columns to a
    # table that already exists.
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    new_cols = [
        ("received_at_ms", "INTEGER"),
        ("effective_threshold", "REAL"),
        ("context_night", "INTEGER"),
        ("context_recurring", "INTEGER"),
    ]
    for col, coltype in new_cols:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} {coltype}")

    conn.commit()
    return conn


def describe_changes(changes):
    if not changes:
        return "no visual data"
    return "; ".join(changes)


# ============================================================
# EMAIL
# ============================================================

def send_alert_email(payload):
    global _last_email_time
    if not (EMAIL_SENDER and EMAIL_PASSWORD and EMAIL_RECIPIENT):
        return
    now = time.time()
    if now - _last_email_time < EMAIL_COOLDOWN_S:
        return
    _last_email_time = now

    body = (
        f"A STRONG severity event was just detected.\n\n"
        f"Audio Z: {payload.get('audioZ', 0):.2f}\n"
        f"IMU Z: {payload.get('imuZ', 0):.2f}\n"
        f"Time: {datetime.now().astimezone().isoformat(timespec='milliseconds')}\n\n"
        f"Check the SightScene dashboard for details."
    )
    msg = MIMEText(body)
    msg["Subject"] = "SightScene Alert: STRONG event detected"
    msg["From"] = EMAIL_SENDER
    msg["To"] = EMAIL_RECIPIENT

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.send_message(msg)
        print(f"[EMAIL] Alert sent to {EMAIL_RECIPIENT}")
    except Exception as e:
        print(f"[EMAIL] Failed to send alert: {e}")


def send_investigation_email(vision_payload):
    # Sent once the vision investigation actually completes and a frame is
    # available - not gated by the same cooldown as the immediate alert,
    # since this only ever fires once per real investigation (which is
    # already naturally rate-limited by the trigger logic upstream).
    if not (EMAIL_SENDER and EMAIL_PASSWORD and EMAIL_RECIPIENT):
        return

    after_frame = vision_payload.get("after_frame")
    changes = vision_payload.get("changes", [])
    frame_path = os.path.join(CAPTURES_DIR, after_frame) if after_frame else None

    msg = MIMEMultipart()
    msg["Subject"] = "SightScene: Investigation complete - captured frame attached"
    msg["From"] = EMAIL_SENDER
    msg["To"] = EMAIL_RECIPIENT

    body = (
        f"Visual investigation of the recent STRONG alert is complete.\n\n"
        f"Changes detected: {describe_changes(changes)}\n"
        f"Time: {datetime.now().astimezone().isoformat(timespec='milliseconds')}\n\n"
        f"See attached frame."
    )
    msg.attach(MIMEText(body))

    if frame_path and os.path.exists(frame_path):
        with open(frame_path, "rb") as f:
            img = MIMEImage(f.read())
            img.add_header("Content-Disposition", "attachment", filename=after_frame)
            msg.attach(img)
    else:
        print(f"[EMAIL] Warning: capture frame not found at {frame_path}, sending without attachment")

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.send_message(msg)
        print(f"[EMAIL] Investigation frame sent to {EMAIL_RECIPIENT}")
    except Exception as e:
        print(f"[EMAIL] Failed to send investigation email: {e}")


# ============================================================
# MAIN
# ============================================================

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--broker", required=True)
    parser.add_argument("--port", type=int, default=1883)
    args = parser.parse_args()

    conn = init_db()
    print(f"Logging to {DB_PATH}")
    if not (EMAIL_SENDER and EMAIL_PASSWORD and EMAIL_RECIPIENT):
        print("Email alerts not configured (set EMAIL_SENDER/EMAIL_PASSWORD/EMAIL_RECIPIENT in .env) - skipping")

    state = {"last_strong_row_id": None, "last_strong_time": 0}

    def on_connect(client, userdata, flags, rc):
        print("Connected to MQTT broker" if rc == 0 else f"MQTT connect failed, rc={rc}")
        client.subscribe(TOPIC_EVENT)
        client.subscribe(TOPIC_VISION)

    def on_message(client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode())
        except Exception:
            return

        if msg.topic == TOPIC_EVENT:
            level = payload.get("level", "none")
            if level == "none":
                return

            received_at_ms = int(time.time() * 1000)
            timestamp = datetime.fromtimestamp(received_at_ms / 1000).astimezone().isoformat(timespec="milliseconds")

            cur = conn.execute(
                """
                INSERT INTO events (
                    device_time_ms, received_at_ms, timestamp, level, audio_z, imu_z,
                    effective_threshold, context_night, context_recurring
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.get("t"), received_at_ms, timestamp, level,
                    payload.get("audioZ"), payload.get("imuZ"),
                    payload.get("effThreshold"), payload.get("ctxNight"), payload.get("ctxRecurring"),
                )
            )
            conn.commit()

            print(f"Logged event: {level} (audioZ={payload.get('audioZ')}, imuZ={payload.get('imuZ')}, "
                  f"effThreshold={payload.get('effThreshold')}, night={payload.get('ctxNight')}, "
                  f"recurring={payload.get('ctxRecurring')}, time={timestamp})")

            if level == "STRONG":
                state["last_strong_row_id"] = cur.lastrowid
                state["last_strong_time"] = time.time()
                send_alert_email(payload)

        elif msg.topic == TOPIC_VISION:
            if state["last_strong_row_id"] is None or \
               time.time() - state["last_strong_time"] > VISION_MATCH_WINDOW_S:
                print("Vision result arrived with no recent STRONG event to attach to - skipping")
                return

            changes = payload.get("changes", [])
            conn.execute(
                "UPDATE events SET vision_json = ?, vision_description = ? WHERE id = ?",
                (json.dumps(payload), describe_changes(changes), state["last_strong_row_id"])
            )
            conn.commit()
            print(f"Attached vision result to event #{state['last_strong_row_id']}: {describe_changes(changes)}")
            send_investigation_email(payload)

    client = mqtt.Client()
    client.on_connect = on_connect
    client.on_message = on_message
    #############client.connect(args.broker, args.port, 60)
    client.reconnect_delay_set(1, 10)
    client.connect_async(args.broker, args.port, 15)

    print("Listening for events (Ctrl+C to stop)...")
    client.loop_forever()


if __name__ == "__main__":
    main()