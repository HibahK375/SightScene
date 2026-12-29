"""
SightScene USB failsafe bridge (laptop side).

Does two jobs:

1. HEARTBEAT: publishes envmonitor/pc_hb to the local broker every 0.5 s.
   The ESP32 listens for it; while it keeps arriving the ESP knows the whole
   MQTT path works and stays silent on USB. When it stops (Wi-Fi down, broker
   unreachable, this side disconnected) the ESP switches to USB immediately.

2. USB -> MQTT: reads lines of the form  "@T <topic> <json>"  from the ESP32
   on COM5 and republishes them to the local broker, so eventMemoryLogger,
   the Investigator, the server and the dashboard all keep working unchanged.
   Anything already received over MQTT is skipped (de-duplicated by
   (topic, t)), so the replay of recent events never double-logs.

Run the other scripts with --broker 127.0.0.1 too (Mosquitto lives on this
laptop, so localhost never changes when the hotspot IP does).

Close the Arduino Serial Monitor first - only one program can hold COM5.

Setup:
    pip install paho-mqtt pyserial

Usage:
    python usb_bridge.py --port COM5
    python usb_bridge.py --port COM5 --no-hb    # test: simulate MQTT loss
"""

import argparse
import json
import threading
import time
from collections import OrderedDict

import paho.mqtt.client as mqtt
import serial
from serial.tools import list_ports

TOPIC_HB = "envmonitor/pc_hb"
HB_INTERVAL_S = 0.5

# ESP32-S3 native USB can reset when a program opens the port and toggles
# DTR/RTS. Start with both False. If the ESP does not send anything over USB,
# try OPEN_WITH_DTR = True.
OPEN_WITH_DTR = False
OPEN_WITH_RTS = False

_seen = OrderedDict()
_seen_lock = threading.Lock()


def key_of(topic, raw):
    try:
        t = json.loads(raw).get("t")
    except Exception:
        return None
    return (topic, t) if t is not None else None


def already_seen(key):
    """Record key; return True if it was already recorded."""
    with _seen_lock:
        if key in _seen:
            return True
        _seen[key] = None
        if len(_seen) > 5000:
            _seen.popitem(last=False)
        return False


def find_port(preferred):
    ports = list(list_ports.comports())
    if any(p.device == preferred for p in ports):
        return preferred
    for p in ports:                      # COM number changed? Look for Espressif's USB ID
        if p.vid == 0x303A:
            return p.device
    return None


def forward(client, line):
    topic, _, raw = line.partition(" ")
    if not topic or not raw:
        return
    key = key_of(topic, raw)
    if key and already_seen(key):
        return                           # already arrived over MQTT
    client.publish(topic, raw)
    if topic.endswith("/event"):
        print(f"[USB->MQTT] {topic} {raw}")


def serial_loop(client, preferred_port, baud):
    while True:
        port = find_port(preferred_port)
        if not port:
            time.sleep(1)
            continue
        try:
            ser = serial.Serial()
            ser.port = port
            ser.baudrate = baud
            ser.timeout = 1
            ser.dtr = OPEN_WITH_DTR
            ser.rts = OPEN_WITH_RTS
            ser.open()
            print(f"[USB] opened {port}")
            with ser:
                while True:
                    line = ser.readline().decode("utf-8", "ignore").strip()
                    if line.startswith("@T "):
                        forward(client, line[3:])
        except (serial.SerialException, OSError) as e:
            print(f"[USB] {e} - reopening in 1s")
            time.sleep(1)


def heartbeat_loop(client):
    while True:
        if client.is_connected():
            client.publish(TOPIC_HB, "1")
        time.sleep(HB_INTERVAL_S)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", default="127.0.0.1")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--no-hb", action="store_true",
                    help="don't send heartbeats (simulates MQTT loss so the ESP falls back to USB)")
    args = ap.parse_args()

    client = mqtt.Client()

    def on_connect(c, u, f, rc):
        print("[MQTT] connected" if rc == 0 else f"[MQTT] connect failed rc={rc}")
        c.subscribe("envmonitor/#")      # also records what already arrived over MQTT

    def on_message(c, u, msg):
        key = key_of(msg.topic, msg.payload)
        if key:
            already_seen(key)

    def on_disconnect(c, u, rc):
        print("[MQTT] disconnected - retrying")

    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    client.reconnect_delay_set(1, 10)
    client.connect_async(args.broker, args.mqtt_port, 15)
    client.loop_start()

    threading.Thread(target=serial_loop, args=(client, args.port, args.baud), daemon=True).start()
    if not args.no_hb:
        threading.Thread(target=heartbeat_loop, args=(client,), daemon=True).start()

    print(f"[BRIDGE] running (heartbeat {'OFF' if args.no_hb else 'on'}). Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()


if __name__ == "__main__":
    main()
