"""
PSARS device simulator - behaves like a Sentinel Node's firmware against the
real telemetry endpoint, so the app can be tested end to end without hardware.

Setup (once):
    python provision_device.py --save-test-device    # creates a real, provisioned
                                                     # unit and test_device.json
    Pair it in the app with the code that command prints.

Run:
    python test.py                  # against the deployed Cloud Run service
    python test.py --local          # against uvicorn on 127.0.0.1:8000
    python test.py --interval 15    # heartbeat every 15 s (default 30)

While running, type at the prompt:
    p + Enter    PANIC - the hidden button. Sent immediately, retried until
                 acknowledged, and every heartbeat after it carries panic=true
    s + Enter    release the panic (the wearer is safe)
    Enter        send a heartbeat now
    q + Enter    power off

What it does like the real firmware (see PSARS_API_Documentation.txt, 2.1):
  - authenticates with its own per-device key (Authorization: Bearer ...)
  - periodic heartbeat with GPS position and battery
  - 200 = delivered; 401 = unprovisioned/wrong key and 422 = payload bug are
    configuration faults, so it stops instead of retrying; 5xx and network
    errors are retried with exponential backoff
The route is a walk (or, during a panic, vehicle speed) from a real landmark,
so every point lands on streets Google/Apple Maps know.
"""

import argparse
import json
import math
import random
import sys
import threading
import time

import requests

DEPLOYED_URL = "https://psars-api-481486286858.europe-west1.run.app/api/v1/telemetry"
LOCAL_URL = "http://127.0.0.1:8000/api/v1/telemetry"
TEST_DEVICE_FILE = "test_device.json"

# Real, mappable starting points.
LANDMARKS = [
    ("University of Ibadan, Ibadan", 7.4432, 3.8994),
    ("Bodija Market, Ibadan", 7.4337, 3.9164),
    ("Ring Road, Ibadan", 7.3690, 3.8765),
    ("Ikeja City Mall, Lagos", 6.6142, 3.3576),
    ("Tafawa Balewa Square, Lagos Island", 6.4468, 3.4017),
    ("Wuse Market, Abuja", 9.0718, 7.4643),
]

WALK_SPEED_MPS = 1.4       # normal heartbeat movement
VEHICLE_SPEED_MPS = 12.0   # ~43 km/h - being driven off during a panic


class ConfigFault(Exception):
    """A response that retrying can't fix (401/422)."""


class Device:
    def __init__(self, device_id, api_key, url, interval):
        self.device_id = device_id
        self.api_key = api_key
        self.url = url
        self.interval = interval
        name, self.lat, self.lng = random.choice(LANDMARKS)
        self.heading = random.uniform(0, 2 * math.pi)
        self.battery = round(random.uniform(78, 100), 1)
        self.panic = False
        self.cancel = False       # sent once, on the ping after the wearer cancels
        self.press_id = 0         # +1 on every real press (firmware keeps it in NVS)
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        print(f"Device {device_id} powered on near {name}.")

    # --- sensors -----------------------------------------------------------

    def move(self, seconds):
        speed = VEHICLE_SPEED_MPS if self.panic else WALK_SPEED_MPS
        self.heading += random.uniform(-0.5, 0.5)  # meander, like following streets
        dist = speed * seconds
        self.lat += (dist * math.cos(self.heading)) / 111_320
        self.lng += (dist * math.sin(self.heading)) / (111_320 * math.cos(math.radians(self.lat)))
        # GPS draws most of the power; tracking harder drains faster.
        self.battery = max(1.0, round(self.battery - (0.4 if self.panic else 0.1), 1))

    def reading(self):
        return {
            "device_id": self.device_id,
            "latitude": round(self.lat, 6),
            "longitude": round(self.lng, 6),
            "panic": self.panic,
            "cancel": self.cancel,
            "press_id": self.press_id,
            "battery": self.battery,
        }

    # --- modem -------------------------------------------------------------

    def send(self, retry_until_acked=False):
        """POST one reading. Retries 5xx/network errors with backoff; raises ConfigFault on 401/422."""
        delay = 2
        attempts = 0
        while not self.stopped.is_set():
            with self.lock:
                payload = self.reading()
            attempts += 1
            try:
                r = requests.post(
                    self.url,
                    json=payload,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=15,
                )
                if r.status_code == 200:
                    reply = r.json()
                    with self.lock:
                        if payload["cancel"]:
                            self.cancel = False
                        if reply.get("command") == "stand_down" and self.panic:
                            # Resolved in the app by the owner or a contact.
                            self.panic = False
                            print("  Backend says STAND DOWN - panic resolved in the app.")
                    tag = "PANIC " if payload["panic"] else "CANCEL " if payload["cancel"] else ""
                    alert = reply.get("alert")
                    if alert and alert != "none":
                        tag += f"[alert {alert}] "
                    print(
                        f"  [{time.strftime('%H:%M:%S')}] {tag}sent {payload['latitude']}, "
                        f"{payload['longitude']}  battery {payload['battery']}%  -> 200"
                    )
                    print(f"      https://maps.google.com/?q={payload['latitude']},{payload['longitude']}")
                    return True
                if r.status_code == 429:
                    print("  throttled (429) - pinging too fast")
                    return False
                if r.status_code in (401, 403, 422):
                    raise ConfigFault(f"{r.status_code}: {r.text}")
                print(f"  server error {r.status_code}, retrying in {delay}s")
            except requests.RequestException as e:
                print(f"  network error ({e.__class__.__name__}), retrying in {delay}s")
            if not retry_until_acked and attempts >= 4:
                print("  giving up on this heartbeat; next one will try again")
                return False
            self.stopped.wait(delay)
            delay = min(delay * 2, 60)
        return False

    # --- firmware loop -----------------------------------------------------

    def heartbeat_loop(self):
        try:
            self.send()
            while not self.stopped.wait(self.interval):
                with self.lock:
                    self.move(self.interval)
                self.send()
        except ConfigFault as e:
            print(f"\nConfiguration fault - stopping (not a network problem): {e}")
            if e.args[0].startswith("401"):
                print("Is this unit provisioned, and is test_device.json's api_key current?")
            self.stopped.set()


def send_now(device, retry_until_acked=False):
    try:
        device.send(retry_until_acked=retry_until_acked)
    except ConfigFault as e:
        print(f"Configuration fault - stopping: {e}")
        device.stopped.set()


def load_credentials():
    try:
        with open(TEST_DEVICE_FILE) as f:
            creds = json.load(f)
        return creds["device_id"], creds["api_key"]
    except FileNotFoundError:
        sys.exit(f"No {TEST_DEVICE_FILE}. Run: python provision_device.py --save-test-device")


def main():
    parser = argparse.ArgumentParser(description="Simulate a PSARS device.")
    parser.add_argument("--local", action="store_true", help="use the local uvicorn server")
    parser.add_argument("--interval", type=int, default=30, help="heartbeat interval in seconds")
    args = parser.parse_args()

    device_id, api_key = load_credentials()
    device = Device(device_id, api_key, LOCAL_URL if args.local else DEPLOYED_URL, args.interval)
    threading.Thread(target=device.heartbeat_loop, daemon=True).start()

    print("Commands: p = PANIC, s = safe (cancel panic), Enter = ping now, q = power off\n")
    while not device.stopped.is_set():
        try:
            cmd = input().strip().lower()
        except (EOFError, KeyboardInterrupt):
            cmd = "q"
        if device.stopped.is_set():
            break
        if cmd == "q":
            device.stopped.set()
        elif cmd == "p":
            with device.lock:
                device.panic = True
                device.press_id += 1
            print(f"PANIC button pressed (press {device.press_id}) - alerting contacts...")
            send_now(device, retry_until_acked=True)
        elif cmd == "s":
            with device.lock:
                device.panic = False
                device.cancel = True
            print("Panic cancelled by the wearer.")
            send_now(device)
        elif cmd == "":
            send_now(device)
        else:
            print("Commands: p = PANIC, s = safe, Enter = ping now, q = power off")
    print("Device powered off.")


if __name__ == "__main__":
    main()
