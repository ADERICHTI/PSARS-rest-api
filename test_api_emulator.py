"""The owner's PINs through the real API code, on the local Firestore emulator:
  firebase emulators:exec --only firestore --project demo-psars "python test_api_emulator.py"
"""
import os
import sys
import time

assert os.environ.get("FIRESTORE_EMULATOR_HOST"), "Run this through the Firestore emulator."
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "demo-psars")
import firebase_admin
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore as gfs

from firebase_admin import firestore

# Never the real project or its key: main.py gets the emulator's client.
emulator = gfs.Client(project="demo-psars", credentials=AnonymousCredentials())
firebase_admin.initialize_app = lambda *a, **k: None
firestore.client = lambda *a, **k: emulator
import main
from fastapi.testclient import TestClient

assert main.db is emulator
signed_in = time.time()
main.fb_auth.verify_id_token = lambda token: {"uid": token, "auth_time": signed_in}
api = TestClient(main.app)
failed = 0


def check(name, ok, got=""):
    global failed
    failed += not ok
    print("PASS" if ok else "FAIL", name, "" if ok else got)


def post(path, uid="owner", **body):
    r = api.post(path, json={"device_id": "u1", **body}, headers={"Authorization": f"Bearer {uid}"})
    return r.status_code, r.json()


ref = main.db.collection("devices").document("u1")
PANIC = {"app_panic": {"active": True, "latitude": 7.4}, "device_panic": {"active": True, "press_id": 3}}
ref.set({"owner_user_id": "owner", "owner_name": "Ada", **PANIC})
doc = lambda: ref.get().to_dict()

check("a stranger can't cancel", post("/api/v1/panic/cancel", "someone")[0] == 403)
check("no PINs can be set mid-panic", post("/api/v1/deffee/settings", safe_pin="2468", duress_pin="1357")[0] == 409)
check("without PINs, cancel just works", post("/api/v1/panic/cancel")[0] == 200)
d = doc()
check("app and unit panic are over", not d["app_panic"]["active"] and not d["device_panic"]["active"], d)
check("the unit is told to stand down", d["stand_down"]["press_id"] == 3 and d["last_resolution"]["by"] == "owner", d)
check("PINs are set", post("/api/v1/deffee/settings", safe_pin="2468", duress_pin="1357")[0] == 200 and doc()["deffee_settings"]["pins"])
ref.set(PANIC, merge=True)
check("then cancel asks for one", post("/api/v1/panic/cancel") == (400, {"detail": "PIN needed"}) and doc()["app_panic"]["active"])
check("a wrong one is refused", post("/api/v1/panic/cancel", pin="0000") == (400, {"detail": "Wrong PIN"}) and doc()["app_panic"]["active"])
safe = post("/api/v1/panic/cancel", pin="2468")
check("the safe one ends it", safe[0] == 200 and not doc()["app_panic"]["active"] and "deffee_panic" not in doc(), safe)
ref.set(PANIC, merge=True)
duress = post("/api/v1/panic/cancel", pin="1357")
d = doc()
check("the duress one gives the same reply", duress == safe, duress)
check("the panic looks ended", not d["app_panic"]["active"] and not d["device_panic"]["active"], d)
check("contacts get a silent alert", d["deffee_panic"]["active"] and d["deffee_panic"]["silent"], d)
check("a forced PIN change looks done", post("/api/v1/deffee/settings", safe_pin="1111", duress_pin="2222", pin="1357")[0] == 200)
ref.set({"deffee_panic": {"active": False}}, merge=True)
check("but the old safe PIN still stands", post("/api/v1/deffee/settings", learning=True)[0] == 200
      and post("/api/v1/panic/cancel", pin="1111")[0] == 400 and post("/api/v1/panic/cancel", pin="2468")[0] == 200)

# Forgotten safe PIN, and removing the unit
signed_in = time.time() - 900
check("a reset needs a fresh sign-in", post("/api/v1/deffee/pins/reset") == (403, {"detail": "Confirm it's you"}))
signed_in = time.time()
check("then it starts, and contacts will be told", post("/api/v1/deffee/pins/reset")[0] == 200 and doc()["pin_reset_at"]
      and doc()["deffee_settings"]["reset"]["from"] > time.time() + 86000, doc())
check("new PINs still wait", post("/api/v1/deffee/settings", safe_pin="1111", duress_pin="2222")[0] == 400)
signed_in = 0
check("cancelling needs no fresh sign-in", post("/api/v1/deffee/pins/reset", cancel=True)[0] == 200
      and doc()["deffee_settings"]["reset"] is None, doc())
note = lambda: ref.collection("deffee").document("release").get().to_dict()
check("removing needs the PIN", post("/api/v1/device/release") == (400, {"detail": "PIN needed"}) and note() is None)
ok = post("/api/v1/device/release", pin="2468")
check("the safe one allows it", ok[0] == 200 and note()["forced"] is False, note())
check("the duress one looks the same, and doesn't", post("/api/v1/device/release", pin="1357") == ok and note()["forced"]
      and doc()["deffee_panic"]["silent"], note())
# Consent, and how long locations are kept
u2 = main.db.collection("devices").document("u2")
u2.set({"owner_user_id": "owner"})
post("/api/v1/deffee/settings", device_id="u2", learning=True, consent_version="2026-12")
kept = [d.to_dict() for d in u2.collection("deffee").stream()]
check("consent is saved with its date and wording", any("2026-12" in str(k) and "agreed_at" in str(k) for k in kept), kept)
main.apply_ping(main.db.transaction(), u2, main.TelemetryData(device_id="u2", latitude=7.4, longitude=3.9), main.datetime.now(main.timezone.utc))
[place] = [d.to_dict() for d in u2.collection("locations").stream()]
days = (place["expires_at"].timestamp() - time.time()) / 86400
check("a saved location expires after 90 days", 89.9 < days < 90.1, days)
check("the live location has no expiry", "expires_at" not in u2.get().to_dict()["latest_location"])
print("failed:", failed)
sys.exit(bool(failed))
