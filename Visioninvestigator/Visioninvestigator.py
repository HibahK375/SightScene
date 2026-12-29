"""
SightScene Vision Monitor - Ring-Buffer Architecture

Keeps a rolling few seconds of frames in RAM so the "before" state is a
real pre-event frame, not just "the first capture taken after the trigger
fired" - a genuinely causal before/after comparison instead of a
before/during one.

Captured JPGs are pruned after RETENTION_HOURS - only the images age out;
the database row (including the text description of what changed) is kept
permanently. This matches the project's privacy-preserving premise: raw
visual evidence is transient, the structured memory of what was concluded
is not.
"""

import argparse
import json
import os
import time
from collections import deque

import cv2
import paho.mqtt.client as mqtt
from ultralytics import YOLO

# ============================================================
# CONFIGURATION
# ============================================================

BUFFER_SECONDS = 5.0
BUFFER_FPS = 2.0
MAX_BUFFER_LEN = int(BUFFER_SECONDS * BUFFER_FPS)

INVESTIGATION_LEVELS = {"STRONG"}
CONFIDENCE_THRESHOLD = 0.40
MOVE_THRESHOLD_PX = 40

RETENTION_HOURS = 24          # captured images older than this get deleted
CLEANUP_INTERVAL_S = 3600     # how often to check (once an hour)

TOPIC_EVENT = "envmonitor/event"
TOPIC_VISION = "envmonitor/vision"

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_DIR = os.path.join(BASE_DIR, "captures")


class Investigator:
    def __init__(self, mqtt_client, model, camera_index):
        self.client = mqtt_client
        self.model = model
        self.cap = cv2.VideoCapture(camera_index)
        self.frame_buffer = deque(maxlen=MAX_BUFFER_LEN)
        self.last_buffer_time = 0
        self.last_cleanup_time = 0
        self.trigger_payload = None

    def on_event(self, payload):
        level = str(payload.get("level", "")).upper()
        if level in INVESTIGATION_LEVELS:
            self.trigger_payload = payload

    def process_trigger(self):
        print(f"\n[VISION] {self.trigger_payload.get('level')} Event! Investigating...")

        if len(self.frame_buffer) == 0:
            print("[VISION] Buffer empty, cannot establish 'before' state. Aborting.")
            self.trigger_payload = None
            return

        before_t, before_frame = self.frame_buffer[0]
        ok, after_frame = self.cap.read()
        after_t = int(time.time() * 1000)

        if not ok:
            print("[VISION] Failed to capture 'after' frame.")
            self.trigger_payload = None
            return

        print("[VISION] Running localized inference...")
        before_detections, before_annotated = self._run_yolo(before_frame)
        after_detections, after_annotated = self._run_yolo(after_frame)

        os.makedirs(OUTPUT_DIR, exist_ok=True)
        before_filename = f"before_{before_t}.jpg"
        after_filename = f"after_{after_t}.jpg"
        cv2.imwrite(os.path.join(OUTPUT_DIR, before_filename), before_annotated)
        cv2.imwrite(os.path.join(OUTPUT_DIR, after_filename), after_annotated)

        changes = self._compare_detections(before_detections, after_detections)

        payload = {
            "type": "investigation",
            "trigger_level": self.trigger_payload.get("level"),
            "event_t": self.trigger_payload.get("t"),
            "before_frame": before_filename,
            "after_frame": after_filename,
            "changes": changes,
            "detections": after_detections,
        }

        self.client.publish(TOPIC_VISION, json.dumps(payload))
        print(f"[VISION] Investigation Complete. Changes: {changes}")

        self.trigger_payload = None
        self.frame_buffer.clear()

    def cleanup_old_captures(self):
        cutoff_ms = int(time.time() * 1000) - RETENTION_HOURS * 3600 * 1000
        if not os.path.isdir(OUTPUT_DIR):
            return
        pruned = 0
        for fname in os.listdir(OUTPUT_DIR):
            if not fname.endswith(".jpg"):
                continue
            try:
                # filenames are before_<epoch_ms>.jpg / after_<epoch_ms>.jpg
                ts = int(fname.rsplit("_", 1)[-1].replace(".jpg", ""))
                if ts < cutoff_ms:
                    os.remove(os.path.join(OUTPUT_DIR, fname))
                    pruned += 1
            except (ValueError, OSError):
                continue
        if pruned:
            print(f"[VISION] Pruned {pruned} capture(s) older than {RETENTION_HOURS}h")

    def tick(self):
        self.cap.grab()

        now = time.time()
        if now - self.last_cleanup_time >= CLEANUP_INTERVAL_S:
            self.cleanup_old_captures()
            self.last_cleanup_time = now

        if self.trigger_payload:
            self.process_trigger()
            return

        if now - self.last_buffer_time >= (1.0 / BUFFER_FPS):
            ok, frame = self.cap.retrieve()
            if ok:
                self.frame_buffer.append((int(now * 1000), frame))
                self.last_buffer_time = now

    def _run_yolo(self, frame):
        results = self.model(frame, verbose=False)[0]
        detections = []
        for box in results.boxes:
            conf = float(box.conf[0])
            if conf >= CONFIDENCE_THRESHOLD:
                label = self.model.names[int(box.cls[0])]
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                detections.append({
                    "label": label,
                    "confidence": round(conf, 2),
                    "center": [(x1 + x2) / 2, (y1 + y2) / 2],
                })
        return detections, results.plot()

    def _compare_detections(self, prev_det, curr_det):
        prev_labels = {d["label"]: d for d in prev_det}
        curr_labels = {d["label"]: d for d in curr_det}
        changes = []

        for label in curr_labels:
            if label not in prev_labels:
                changes.append(f"{label} appeared")
        for label in prev_labels:
            if label not in curr_labels:
                changes.append(f"{label} disappeared")
        for label in curr_labels:
            if label in prev_labels:
                c1, c2 = prev_labels[label]["center"], curr_labels[label]["center"]
                dist = ((c1[0] - c2[0]) ** 2 + (c1[1] - c2[1]) ** 2) ** 0.5
                if dist > MOVE_THRESHOLD_PX:
                    changes.append(f"{label} moved")

        return changes if changes else ["no significant change detected"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--broker", required=True)
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--camera", type=int, default=0)
    args = parser.parse_args()

    print("[VISION] Loading YOLOv8n...")
    model = YOLO("yolov8n.pt")
    client = mqtt.Client()

    investigator = Investigator(client, model, args.camera)

    def on_connect(c, u, f, rc):
        print("[MQTT] Connected." if rc == 0 else f"Fail: {rc}")
        c.subscribe(TOPIC_EVENT)

    def on_message(c, u, msg):
        try:
            investigator.on_event(json.loads(msg.payload.decode()))
        except Exception:
            pass

    client.on_connect = on_connect
    client.on_message = on_message

    #######client.connect(args.broker, args.port, 60)
    client.reconnect_delay_set(1, 10)
    client.connect_async(args.broker, args.port, 15)
    client.loop_start()

    print(f"[VISION] Volatile Sentry Active. Buffering {BUFFER_SECONDS}s of history in RAM.")
    print(f"[VISION] Captured images auto-pruned after {RETENTION_HOURS}h (event records are kept permanently).")
    try:
        while True:
            investigator.tick()
            time.sleep(0.05)
    except KeyboardInterrupt:
        print("\n[VISION] Shutting down...")
    finally:
        investigator.cap.release()
        client.loop_stop()


if __name__ == "__main__":
    main()