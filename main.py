import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import firebase_admin
from dotenv import load_dotenv
from firebase_admin import auth as fb_auth, credentials, firestore, messaging
from google.cloud.firestore_v1.base_query import FieldFilter
from fastapi import FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field
from typing import Optional

import deffee_link
from deffee.engine import Ping as DeffeePing
from panic_logic import (
    Ping,
    alert_status,
    failed_auth_update,
    implausible_jump,
    next_panic_state,
    too_soon,
)

load_dotenv()
log = logging.getLogger("psars")

# 1. Initialize Firebase Admin SDK.
# Locally, use the service account key file. In Cloud Run, no key file is
# shipped in the image at all - the service runs as an attached IAM service
# account, and firebase_admin.initialize_app() with no args picks that up
# automatically via Application Default Credentials.
if os.path.exists("service-account-key.json"):
    cred = credentials.Certificate("service-account-key.json")
    firebase_admin.initialize_app(cred)
else:
    firebase_admin.initialize_app()

db = firestore.client()
app = FastAPI(title="PSARS Backend API")

# 2. Define Request Schema (Matches what ESP32 POSTs)
# How long the location history is kept. The privacy policy says the same.
LOCATION_KEPT_FOR = timedelta(days=90)


class TelemetryData(BaseModel):
    device_id: str
    latitude: float
    longitude: float
    panic: bool = False
    # The only way a device ends its own panic. A plain panic=false never
    # does (see panic_logic.py).
    cancel: bool = False
    # Goes up by one on every real press of the panic control.
    press_id: Optional[int] = None
    battery: Optional[float] = None

# Per-device auth: each device's key is provisioned once (see
# provision_device.py) as a SHA-256 hash stored at
# devices/{device_id}/secrets/auth - a path with no firestore.rules match,
# so it's unreachable from any client, only from this backend via the admin
# SDK. The raw key itself is never stored anywhere - only its hash.
def verify_device_key(device_id: str, authorization: Optional[str]):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or malformed Authorization header")

    provided_key = authorization.removeprefix("Bearer ").strip()

    secret_ref = db.collection("devices").document(device_id).collection("secrets").document("auth")
    secret_doc = secret_ref.get()
    if not secret_doc.exists:
        raise HTTPException(status_code=401, detail="Unknown or unprovisioned device")
    secret = secret_doc.to_dict()

    # Set with provision_device.py --lock, e.g. when a unit is reported
    # stolen or its key is suspected leaked.
    if secret.get("locked"):
        raise HTTPException(status_code=403, detail="Device locked")

    stored_hash = secret.get("api_key_hash", "")
    provided_hash = hashlib.sha256(provided_key.encode()).hexdigest()

    if not hmac.compare_digest(provided_hash, stored_hash):
        record_failed_auth(device_id, secret_ref, secret)
        raise HTTPException(status_code=401, detail="Invalid device key")


def record_failed_auth(device_id: str, secret_ref, secret: dict):
    update, flag = failed_auth_update(secret, datetime.now(timezone.utc))
    secret_ref.set(update, merge=True)
    log.warning(json.dumps({"event": "failed_device_auth", "device_id": device_id, "count": update["failed_auth_count"]}))
    if flag:
        security_event(device_id, "repeated_failed_auth", {"attempts": update["failed_auth_count"]})


# Things worth a human look: repeated wrong keys, impossible jumps in
# location. Kept in security_events/ (no firestore.rules match, so only the
# backend and the console can read it) and logged at WARNING, which a
# Cloud Logging alert can page on.
def security_event(device_id: str, kind: str, details: dict):
    db.collection("security_events").add(
        {"device_id": device_id, "kind": kind, "details": details, "at": firestore.SERVER_TIMESTAMP}
    )
    log.warning(json.dumps({"event": "security", "kind": kind, "device_id": device_id, **details}))


@firestore.transactional
def apply_ping(transaction, device_ref, data: TelemetryData, now: datetime):
    """Read the device, work out the new panic state and write it, atomically."""
    snap = device_ref.get(transaction=transaction)
    device = snap.to_dict() if snap.exists else {}
    last_seen = device.get("last_seen")

    if too_soon(last_seen, now):
        return None

    outcome = next_panic_state(device, Ping(panic=data.panic, cancel=data.cancel, press_id=data.press_id))
    jump = implausible_jump(device.get("latest_location"), last_seen, data.latitude, data.longitude, now)

    location = {
        "device_id": data.device_id,
        "latitude": data.latitude,
        "longitude": data.longitude,
        "battery": data.battery,
        # The panic state the backend holds, which is what the app and
        # contacts see. What the unit itself reported is kept beside it.
        "panic": outcome.active,
        "reported_panic": data.panic,
        "press_id": data.press_id,
        "timestamp": firestore.SERVER_TIMESTAMP,
    }
    # Firestore deletes each history record by itself once this passes (TTL, firestore.indexes.json).
    history = {**location, "expires_at": datetime.now(timezone.utc) + LOCATION_KEPT_FOR}
    device_panic = {"active": outcome.active, "press_id": outcome.press_id}
    if outcome.started:
        device_panic["started_at"] = firestore.SERVER_TIMESTAMP
    updates = {"latest_location": location, "last_seen": firestore.SERVER_TIMESTAMP, "device_panic": device_panic}
    if outcome.ended:
        device_panic["ended_at"] = firestore.SERVER_TIMESTAMP
        updates["last_resolution"] = {"by": "device", "at": firestore.SERVER_TIMESTAMP}
    if outcome.clear_stand_down:
        updates["stand_down"] = firestore.DELETE_FIELD
    if device.get("signal_lost"):
        # Pings are arriving again; dispatchPanicAlerts tells contacts.
        updates["signal_lost"] = firestore.DELETE_FIELD

    transaction.set(device_ref, updates, merge=True)
    transaction.set(device_ref.collection("locations").document(), history)
    return outcome, device, jump


# 3. HTTP Route for Hardware Telemetry
@app.post("/api/v1/telemetry", status_code=status.HTTP_200_OK)
async def receive_telemetry(data: TelemetryData, authorization: Optional[str] = Header(None)):
    # Runs before the try block below on purpose: HTTPException is a subclass
    # of Exception, so raising it inside that block would get caught by its
    # bare `except Exception` and rewritten into a misleading 500.
    verify_device_key(data.device_id, authorization)

    device_ref = db.collection("devices").document(data.device_id)
    now = datetime.now(timezone.utc)
    try:
        result = apply_ping(db.transaction(), device_ref, data, now)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    if result is None:
        raise HTTPException(status_code=429, detail="Too many requests - wait 2 seconds between pings")
    outcome, device, jump = result

    if jump:
        security_event(data.device_id, "implausible_jump", {"speed_mps": round(jump), "latitude": data.latitude, "longitude": data.longitude})
    for w in outcome.warnings:
        log.info(json.dumps({"event": "panic_note", "device_id": data.device_id, "note": w}))

    run_deffee(data, device, outcome.active)

    # Alerts are NOT sent from here. The dispatchPanicAlerts Cloud Function
    # (Cloud-functions/index.js) reacts to the device_panic write above: it
    # alerts contacts once when a panic starts and once when it ends.
    #
    # The reply is the only way the backend talks to the device - the unit
    # never listens for incoming messages - so instructions ride on it:
    #   alert    none | active | acknowledged (a contact said they're responding)
    #   command  "stand_down" once a contact or the owner resolved this panic
    #            in the app while the unit still reports panic=true
    return {
        "status": "success",
        "panic_triggered": outcome.active,
        "alert": alert_status(device, outcome.active),
        "command": outcome.command,
    }


# ---------------------------------------------------------------------------
# Deffee: learns how the owner normally moves and asks "Are you okay?" when
# something is off (deffee_link.py). It never delays or blocks the ping reply
# for long, and a failure in it never fails the ping.
# ---------------------------------------------------------------------------

@firestore.transactional
def _deffee_step(transaction, device_id, step):
    rec, sref, pref = deffee_link.load(db, device_id, transaction)
    result = step(rec)
    acts = result[1] if isinstance(result, tuple) else result
    deffee_link.save(transaction, device_id, rec, sref, pref, acts)
    return result


def _deffee_act(device_id: str, acts, owner_uid: Optional[str]):
    if acts.device:
        db.collection("devices").document(device_id).set(acts.device, merge=True)
    if acts.push_owner and owner_uid:
        user = db.collection("users").document(owner_uid).get()
        token = user.get("fcm_token") if user.exists else None
        if token:
            p = acts.push_owner
            messaging.send(messaging.Message(
                token=token, data=p["data"],
                notification=messaging.Notification(title=p["title"], body=p["body"]),
                android=messaging.AndroidConfig(priority="high")))


def run_deffee(data: TelemetryData, device: dict, panic_now: bool):
    if not device.get("owner_user_id"):
        return                                   # unclaimed unit: nobody to learn about
    if panic_now:
        device = {**device, "device_panic": {"active": True}}
    ping = DeffeePing(datetime.now(timezone.utc).timestamp(), data.latitude, data.longitude, None, data.battery)
    try:
        acts = _deffee_step(db.transaction(), data.device_id, lambda rec: deffee_link.on_ping(rec, device, ping))
        _deffee_act(data.device_id, acts, device.get("owner_user_id"))
    except Exception:
        log.exception(json.dumps({"event": "deffee_failed", "device_id": data.device_id}))


def _owned_device(device_id: str, authorization: Optional[str], just_signed_in: bool = False) -> dict:
    """The device, if the caller (Firebase ID token) is its owner."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sign in first")
    try:
        token = fb_auth.verify_id_token(authorization.removeprefix("Bearer ").strip())
    except Exception:
        raise HTTPException(status_code=401, detail="Sign in again")
    uid = token["uid"]
    if just_signed_in and datetime.now(timezone.utc).timestamp() - token.get("auth_time", 0) > 300:
        raise HTTPException(status_code=403, detail="Confirm it's you")
    snap = db.collection("devices").document(device_id).get()
    if not snap.exists or snap.get("owner_user_id") != uid:
        raise HTTPException(status_code=403, detail="Only the owner can do this")
    return snap.to_dict()


class DeffeeAnswer(BaseModel):
    device_id: str
    reply: str                       # "fine" or "help"
    pin: Optional[str] = None        # needed with "fine" once PINs are set


@app.post("/api/v1/deffee/answer")
async def deffee_answer(body: DeffeeAnswer, authorization: Optional[str] = Header(None)):
    """The owner's answer to "Are you okay?". The safe and duress PIN get the same reply."""
    device = _owned_device(body.device_id, authorization)
    now = datetime.now(timezone.utc).timestamp()
    try:
        result, acts = _deffee_step(db.transaction(), body.device_id,
                                    lambda rec: deffee_link.answer(rec, now, body.reply, body.pin))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _deffee_act(body.device_id, acts, device.get("owner_user_id"))
    if result in ("wrong_pin", "pin_needed"):
        raise HTTPException(status_code=400, detail="Wrong PIN" if result == "wrong_pin" else "PIN needed")
    return {"status": "ok"}


class CancelPanic(BaseModel):
    device_id: str
    pin: Optional[str] = None        # needed once PINs are set


@app.post("/api/v1/panic/cancel")
async def cancel_panic(body: CancelPanic, authorization: Optional[str] = Header(None)):
    """The owner's "I'm safe". Contacts end an emergency through the resolvePanic Cloud Function."""
    device = _owned_device(body.device_id, authorization)
    now = datetime.now(timezone.utc)
    result, acts = _deffee_step(db.transaction(), body.device_id,
                                lambda rec: deffee_link.cancel_panic(rec, device, now.timestamp(), body.pin))
    if result != "ok":
        raise HTTPException(status_code=400, detail="Wrong PIN" if result == "wrong_pin" else "PIN needed")
    d = acts.device
    if "app_panic" in d:
        d["app_panic"]["resolved_at"] = now
    if "device_panic" in d:
        d["device_panic"]["ended_at"] = now
        d["stand_down"]["at"] = now
    if not (d.get("deffee_panic") or {}).get("active"):
        d["last_resolution"] = {"by": "owner", "uid": device["owner_user_id"], "name": device.get("owner_name"), "at": now}
    _deffee_act(body.device_id, acts, device.get("owner_user_id"))
    return {"status": "ok"}          # the same for the duress PIN


class DeffeeSettings(BaseModel):
    device_id: str
    learning: Optional[bool] = None  # false: stop, and delete everything Deffee learned
    safe_pin: Optional[str] = None   # set both together
    duress_pin: Optional[str] = None
    pin: Optional[str] = None        # the current safe PIN, once PINs are set
    consent_version: Optional[str] = Field(None, max_length=20)  # which consent wording they agreed to


@app.post("/api/v1/deffee/settings")
async def deffee_settings(body: DeffeeSettings, authorization: Optional[str] = Header(None)):
    device = _owned_device(body.device_id, authorization)
    now = datetime.now(timezone.utc).timestamp()
    try:
        result, acts = _deffee_step(db.transaction(), body.device_id, lambda rec: deffee_link.change_settings(
            rec, device, now, body.learning, body.safe_pin, body.duress_pin, body.pin, body.consent_version))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _deffee_act(body.device_id, acts, device.get("owner_user_id"))
    return _settings_reply(result)


def _settings_reply(result: str) -> dict:
    refused = {"pin_needed": (400, "PIN needed"), "wrong_pin": (400, "Wrong PIN"),
               "busy": (409, "Finish the open check-in or alert first")}.get(result)
    if refused:
        raise HTTPException(status_code=refused[0], detail=refused[1])
    return {"status": "ok"}          # the same for the duress PIN


class PinReset(BaseModel):
    device_id: str
    cancel: bool = False


@app.post("/api/v1/deffee/pins/reset")
async def reset_pins(body: PinReset, authorization: Optional[str] = Header(None)):
    """Forgotten safe PIN: needs a sign-in from the last 5 minutes, tells the contacts, waits a day."""
    device = _owned_device(body.device_id, authorization, just_signed_in=not body.cancel)
    now = datetime.now(timezone.utc).timestamp()
    result, acts = _deffee_step(db.transaction(), body.device_id,
                                lambda rec: deffee_link.reset_pins(rec, device, now, body.cancel))
    _deffee_act(body.device_id, acts, device.get("owner_user_id"))
    return _settings_reply(result)


class ReleaseDevice(BaseModel):
    device_id: str
    pin: Optional[str] = None        # the safe PIN, once PINs are set


@app.post("/api/v1/device/release")
async def allow_release(body: ReleaseDevice, authorization: Optional[str] = Header(None)):
    """Checks the PIN before the app calls the releaseDevice Cloud Function, which does the removing.
    The note it leaves is backend-only: with the duress PIN the function only pretends."""
    device = _owned_device(body.device_id, authorization)
    now = datetime.now(timezone.utc).timestamp()
    result, acts = _deffee_step(db.transaction(), body.device_id,
                                lambda rec: deffee_link.allow_release(rec, device, now, body.pin))
    _deffee_act(body.device_id, acts, device.get("owner_user_id"))
    if result in ("changed", "ok"):
        db.document(f"devices/{body.device_id}/deffee/release").set({"forced": result == "ok", "until": now + 300})
    return _settings_reply(result)


@app.post("/internal/deffee/tick")
async def deffee_tick(authorization: Optional[str] = Header(None)):
    """Cloud Scheduler, every minute: units that went quiet, and check-ins nobody answered."""
    if not deffee_link.tick_secret_ok(authorization):
        raise HTTPException(status_code=403, detail="Forbidden")
    now = datetime.now(timezone.utc)
    devices = db.collection("devices")
    quiet = (devices.where(filter=FieldFilter("last_seen", "<=", now - timedelta(minutes=4)))
             .where(filter=FieldFilter("last_seen", ">=", now - timedelta(hours=6))))
    asking = devices.where(filter=FieldFilter("check_in.active", "==", True))
    seen, done = set(), 0
    for snap in list(quiet.stream()) + list(asking.stream()):
        device = snap.to_dict()
        if snap.id in seen or not device.get("owner_user_id"):
            continue
        seen.add(snap.id)
        try:
            acts = _deffee_step(db.transaction(), snap.id,
                                lambda rec: deffee_link.tick(rec, device, now.timestamp()))
            _deffee_act(snap.id, acts, device.get("owner_user_id"))
            done += 1
        except Exception:
            log.exception(json.dumps({"event": "deffee_tick_failed", "device_id": snap.id}))
    return {"checked": done}
