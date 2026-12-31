"""The owner's PINs through the real API code, on the local Firestore emulator:
  firebase emulators:exec --only firestore --project demo-psars "python test_api_emulator.py"
"""
import os
import sys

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
main.fb_auth.verify_id_token = lambda token: {"uid": token}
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
print("failed:", failed)
sys.exit(bool(failed))
