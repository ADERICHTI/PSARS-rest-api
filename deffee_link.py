"""
Connects Deffee (the anomaly engine, vendored in ./deffee from ../deffee) to PSARS.

Storage, all backend-only (no firestore.rules match, so no app can read or write it):
  devices/{id}/deffee/state     short-term memory + settings (PIN hashes, learning on/off), every ping
  devices/{id}/deffee/profile   what Deffee has learned, saved about once an hour
Both hold JSON strings, so Firestore doesn't index thousands of keys.

What the app sees, on the device document:
  check_in      {active, asked_at, wait_s}       "Are you okay?" is open; the app buzzes every 30 s
  deffee_panic  {active, reasons, message, silent, started_at}
                a Deffee alert. dispatchPanicAlerts sends it to contacts like any panic. silent=true
                (duress PIN or wrong PINs) means the person's own app and unit must show nothing.
  deffee_notice {at, reasons}                    a quiet note for the person
  deffee_settings {pins, learning, days, days_needed, reset}   what the settings screens show
  pin_reset_at  when a forgotten-PIN reset was asked for: dispatchPanicAlerts tells the contacts
Deffee is off until the owner agrees to it in the app (consent). It never runs during a panic, and learns nothing from one.

The logic is plain functions over dicts (tested in test_deffee_link.py); Firestore is only touched
by load() / save() and the endpoints in main.py.
"""

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from deffee import engine
from deffee import second_opinion as so

PIN_TRIES = 3
PIN_ROUNDS = 100_000
RESET_WAIT_S = 86400         # forgotten safe PIN: contacts are told, and new PINs wait this long...
RESET_OPEN_S = 3 * 86400     # ...then can be set without the old one for this long
DURESS_NOTE = ("They entered their danger PIN, or a wrong PIN three times, so someone may be forcing them. "
               "Their phone does not show this alert.")


# ---- what to do after a decision -------------------------------------------------------

@dataclass
class Actions:
    device: dict = field(default_factory=dict)     # merge into devices/{id}
    push_owner: Optional[dict] = None              # {title, body, data} to the owner's phone
    save_profile: bool = False


def new_record() -> dict:
    return {"profile": engine.new_profile(), "state": engine.new_state(), "settings": {"off": True},
            "message": None, "tick": None}


def _apply(rec, v, now, acts, ask=so.ask_gemini):
    acts.save_profile |= v.profile_changed
    if not v.raised:
        return
    if v.level == engine.NOTICE:
        acts.device["deffee_notice"] = {"at": now, "reasons": v.reasons}
    elif v.level == engine.CHECK_IN:
        wait = engine.check_in_wait(rec["profile"])
        acts.device["check_in"] = {"active": True, "asked_at": now, "wait_s": wait,
                                   "pin": bool(rec["settings"].get("safe"))}   # the app asks for it
        acts.push_owner = {"title": "Are you okay?",
                           "body": "PSARS noticed something unusual. Tap to answer.",
                           "data": {"type": "check_in", "wait_s": str(wait)}}
        # Gemini writes the contacts' message now, so an alert never waits for it.
        rec["message"] = so.second_opinion(rec["profile"], rec["state"], ask).message
    elif v.level == engine.ALERT:
        if not rec["message"]:
            # A unit that has never sent a position has nothing to describe yet.
            rec["message"] = (so.plain_message(so.facts(rec["profile"], rec["state"]))
                              if rec["state"]["recent"] else "Please check on them now.")
        message = f"{DURESS_NOTE} {rec['message']}" if v.silent else rec["message"]
        acts.device["check_in"] = {"active": False}
        acts.device["deffee_panic"] = {"active": True, "reasons": v.reasons, "message": message,
                                       "silent": bool(v.silent), "started_at": now}


def _resolved(rec, device, acts):
    """A contact or responder ended a Deffee alert (resolvePanic): forget the episode."""
    ep = rec["state"]["episode"]
    if ep and ep["level"] == engine.ALERT and not (device.get("deffee_panic") or {}).get("active"):
        engine.resolve(rec["state"])
        rec["message"] = None
        if ep.get("duress"):                 # a forced change was only shown, never made
            acts.device["deffee_settings"] = _shown(rec)


def _shown(rec) -> dict:
    """What the owner's app shows on its settings screens (devices/{id}.deffee_settings)."""
    st = rec["settings"]
    return {"pins": bool(st.get("safe")), "learning": not st.get("off"), "days_needed": engine.LEARNING_DAYS,
            "days": min(rec["profile"]["days"], engine.LEARNING_DAYS), "reset": st.get("reset")}


def _shown_forced(rec, device, **changes) -> dict:
    """The same while someone is forcing the owner: what they asked for looks done, and isn't."""
    return {**_shown(rec), **(device.get("deffee_settings") or {}), **changes}


def _forced(rec) -> bool:
    ep = rec["state"]["episode"]
    return bool(ep and ep.get("duress"))


def _open_emergency(rec, device) -> bool:
    ep = rec["state"]["episode"]
    return bool(ep and ep["level"] >= engine.CHECK_IN) or _busy(device)


def _reset_open(reset, now) -> bool:
    return bool(reset and reset["from"] <= now < reset["until"])


def _busy(device):
    return bool((device.get("device_panic") or {}).get("active") or (device.get("app_panic") or {}).get("active"))


def on_ping(rec, device, ping: engine.Ping, ask=so.ask_gemini) -> Actions:
    """After each accepted ping. `device` is the device document as it was before this ping."""
    acts = Actions()
    if _busy(device):
        return acts
    _resolved(rec, device, acts)
    if rec["settings"].get("off"):
        return acts
    _apply(rec, engine.check(rec["profile"], rec["state"], ping), ping.at, acts, ask)
    _tick(rec, ping.at, acts, ask)
    if not _forced(rec) and (device.get("deffee_settings") or {}).get("days") != _shown(rec)["days"]:
        acts.device["deffee_settings"] = _shown(rec)       # "Learning: day N of 14", once a day
    return acts


def tick(rec, device, now, ask=so.ask_gemini) -> Actions:
    """Once a minute (Cloud Scheduler) for units gone quiet or with a check-in open."""
    acts = Actions()
    if _busy(device):
        return acts
    _resolved(rec, device, acts)
    if rec["settings"].get("off"):
        return acts
    _apply(rec, engine.check_silence(rec["profile"], rec["state"], now), now, acts, ask)
    _tick(rec, now, acts, ask)
    return acts


def _tick(rec, now, acts, ask):
    last = rec.get("tick") or now
    rec["tick"] = now
    _apply(rec, engine.check_in_tick(rec["profile"], rec["state"], now, last), now, acts, ask)


# ---- the person's answer ---------------------------------------------------------------

def _hash(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), PIN_ROUNDS).hex()


def set_pins(rec, safe_pin: str, duress_pin: str):
    """Both 4-8 digits and different. Stored only as salted hashes."""
    for p in (safe_pin, duress_pin):
        if not (p.isdigit() and 4 <= len(p) <= 8):
            raise ValueError("PINs are 4 to 8 digits.")
    if safe_pin == duress_pin:
        raise ValueError("The two PINs must be different.")
    salt = secrets.token_hex(16)
    rec["settings"].update(salt=salt, safe=_hash(safe_pin, salt), duress=_hash(duress_pin, salt), tries=0)
    rec["settings"].pop("reset", None)


def _check_pin(st: dict, pin: Optional[str]) -> str:
    """"safe", "duress" or "wrong". The 3rd wrong one in a row counts as duress: someone is guessing."""
    given = _hash(pin or "", st["salt"])
    if hmac.compare_digest(given, st["duress"]):
        kind = "duress"
    elif hmac.compare_digest(given, st["safe"]):
        kind = "safe"
    else:
        st["tries"] = st.get("tries", 0) + 1
        if st["tries"] < PIN_TRIES:
            return "wrong"
        kind = "duress"
    st["tries"] = 0
    return kind


def change_settings(rec, device, now, learning: Optional[bool] = None, safe_pin: Optional[str] = None,
                    duress_pin: Optional[str] = None, pin: Optional[str] = None,
                    consent_version: Optional[str] = None) -> tuple:
    """Once PINs are set, changing them or turning learning off needs the safe PIN (new PINs don't,
    once a forgotten-PIN reset has waited its day). learning=True is the owner's consent. The duress PIN
    looks as if it worked, changes nothing, and alerts contacts silently. Returns (result, Actions);
    result: "changed", "ok" (tell the app it worked, though nothing changed), "pin_needed",
    "wrong_pin", or "busy" (no PINs yet and a check-in or alert is open: answer it first)."""
    acts, st = Actions(), rec["settings"]
    _resolved(rec, device, acts)
    new_pins = safe_pin is not None or duress_pin is not None
    looks = {} if learning is None else {"learning": learning} if learning else {"learning": False, "days": 0}
    if new_pins:
        looks["reset"] = None
    forced = _forced(rec)                    # still being forced, whichever PIN comes next
    reset = (device.get("deffee_settings") or {}).get("reset") if forced else st.get("reset")
    by_reset = pin is None and learning is None and _reset_open(reset, now)
    if learning is False or new_pins:
        if st.get("safe") and not by_reset:
            if pin is None:
                return "pin_needed", acts
            if not forced:
                kind = _check_pin(st, pin)
                if kind == "wrong":
                    return "wrong_pin", acts
                if kind == "duress":
                    _duress(rec, now, acts)
                    forced = True
        elif not forced and _open_emergency(rec, device):
            return "busy", acts
    if forced:
        acts.device["deffee_settings"] = _shown_forced(rec, device, **looks)
        return "ok", acts
    if new_pins:
        set_pins(rec, safe_pin or "", duress_pin or "")
    if learning is False:
        version = rec.get("_version", 0)
        settings = {**rec["settings"], "off": True}
        rec.clear()
        rec.update(new_record(), settings=settings, _version=version)
        acts.save_profile = True
        acts.device["check_in"] = {"active": False}
    elif learning is True and rec["settings"].get("off"):
        rec["settings"].update(off=False, agreed_at=now, agreed_to=consent_version)
    acts.device["deffee_settings"] = _shown(rec)
    return "changed", acts


def _duress(rec, now, acts):
    _apply(rec, engine.answer(rec["profile"], rec["state"], True, now, duress=True), now, acts)


def reset_pins(rec, device, now, cancel=False) -> tuple:
    """Forgotten safe PIN. The owner has just signed in again (main.py checks); their contacts are
    told, and a day later new PINs can be set without the old one. Cancelling needs no PIN: it only
    keeps the PINs as they are. Returns (result, Actions), as change_settings does."""
    acts, st = Actions(), rec["settings"]
    _resolved(rec, device, acts)
    reset = None if cancel else {"from": round(now + RESET_WAIT_S), "until": round(now + RESET_WAIT_S + RESET_OPEN_S)}
    if _forced(rec):
        acts.device["deffee_settings"] = _shown_forced(rec, device, reset=reset)
        return "ok", acts
    if cancel:
        st.pop("reset", None)
    elif st.get("safe") and not (st.get("reset") and now < st["reset"]["until"]):
        if _open_emergency(rec, device):
            return "busy", acts
        st["reset"] = reset
        acts.device["pin_reset_at"] = now
    acts.device["deffee_settings"] = _shown(rec)
    return "changed", acts


def allow_release(rec, device, now, pin: Optional[str] = None) -> tuple:
    """Removing the unit from the account. Returns (result, Actions): "changed" (the releaseDevice
    Cloud Function may go ahead), "ok" (being forced: it must only look removed), or a refusal."""
    acts, st = Actions(), rec["settings"]
    _resolved(rec, device, acts)
    if _forced(rec):
        return "ok", acts
    if st.get("safe"):
        if pin is None:
            return "pin_needed", acts
        kind = _check_pin(st, pin)
        if kind == "wrong":
            return "wrong_pin", acts
        if kind == "duress":
            _duress(rec, now, acts)
            return "ok", acts
    return ("busy" if _open_emergency(rec, device) else "changed"), acts


def cancel_panic(rec, device, now, pin: Optional[str] = None) -> tuple:
    """The owner's "I'm safe": ends every panic they can see (app, unit, Deffee). With PINs set it
    needs one. The duress PIN ends them on their phone and unit just the same, but turns them into
    a silent alert that only a contact can end. Returns (answer for the app, Actions)."""
    before = Actions()
    _resolved(rec, device, before)
    result, acts = answer(rec, now, "fine", pin)
    acts.device = {**before.device, **acts.device}
    if result != "ok":
        return result, acts
    ep = rec["state"]["episode"]
    deffee, unit = device.get("deffee_panic") or {}, device.get("device_panic") or {}
    if deffee.get("active") and not deffee.get("silent") and not (ep and ep.get("duress")):
        acts.device["deffee_panic"] = {"active": False}
    if (device.get("app_panic") or {}).get("active"):
        acts.device["app_panic"] = {"active": False}
    if unit.get("active"):
        acts.device["device_panic"] = {"active": False}
        acts.device["stand_down"] = {"press_id": unit.get("press_id"), "by_name": device.get("owner_name")}
    return "ok", acts


def answer(rec, now, reply: str, pin: Optional[str] = None) -> tuple:
    """reply is "fine" or "help". With PINs set, "fine" needs a PIN: the safe one ends the
    check-in; the duress one (or 3 wrong ones) looks the same to whoever holds the phone, but
    alerts contacts silently. Returns (answer for the app, Actions)."""
    acts, st = Actions(), rec["settings"]
    if reply == "help":
        _apply(rec, engine.answer(rec["profile"], rec["state"], False, now), now, acts)
        return "ok", acts
    if reply != "fine":
        raise ValueError("reply is fine or help.")
    duress = False
    ep = rec["state"]["episode"]
    alerted = bool(ep and ep["level"] == engine.ALERT)
    if st.get("safe"):
        if not pin:
            return "pin_needed", acts        # not a wrong guess: the app just has to ask for it
        kind = _check_pin(st, pin)
        if kind == "wrong" and not (ep and ep.get("duress")):    # already forced: never say "wrong"
            return "wrong_pin", acts
        st["tries"] = 0
        duress = kind == "duress"
    v = engine.answer(rec["profile"], rec["state"], True, now, duress=duress)
    _apply(rec, v, now, acts)
    if v.level == engine.NORMAL:
        acts.device["check_in"] = {"active": False}
        if alerted:                          # answered late: contacts get "marked safe"
            acts.device["deffee_panic"] = {"active": False}
        rec["message"] = None
    return "ok", acts                        # same reply for the safe and duress PIN


# ---- Firestore -------------------------------------------------------------------------

_profiles = {}                                # device_id -> (version, profile): saves a read per ping


def load(db, device_id, transaction=None) -> tuple:
    """(record, state doc ref, profile doc ref)."""
    base = db.collection("devices").document(device_id).collection("deffee")
    sref, pref = base.document("state"), base.document("profile")
    snap = sref.get(transaction=transaction)
    if not snap.exists:
        return new_record(), sref, pref
    doc = snap.to_dict()
    rec = json.loads(doc["data"])
    version = doc.get("profile_version", 0)
    cached = _profiles.get(device_id)
    if cached and cached[0] == version:
        rec["profile"] = json.loads(json.dumps(cached[1]))
    else:
        p = pref.get(transaction=transaction)
        rec["profile"] = json.loads(p.to_dict()["data"]) if p.exists else engine.new_profile()
        _profiles[device_id] = (version, json.loads(json.dumps(rec["profile"])))
    rec["_version"] = version
    return rec, sref, pref


def save(transaction, device_id, rec, sref, pref, acts: Actions):
    version = rec.pop("_version", 0)
    profile = rec.pop("profile")
    if acts.save_profile or version == 0:
        version += 1
        transaction.set(pref, {"data": json.dumps(profile, separators=(",", ":")), "version": version})
        _profiles[device_id] = (version, json.loads(json.dumps(profile)))
    transaction.set(sref, {"data": json.dumps(rec, separators=(",", ":")), "profile_version": version,
                           "updated_at": time.time()})
    rec["profile"], rec["_version"] = profile, version


def tick_secret_ok(authorization: Optional[str]) -> bool:
    """Cloud Scheduler calls the tick with an OIDC token for DEFFEE_TICK_SA, aimed at DEFFEE_TICK_AUDIENCE."""
    audience, who = os.environ.get("DEFFEE_TICK_AUDIENCE"), os.environ.get("DEFFEE_TICK_SA")
    if not (audience and who and authorization and authorization.startswith("Bearer ")):
        return False
    from google.auth.transport import requests as greq
    from google.oauth2 import id_token
    try:
        info = id_token.verify_oauth2_token(authorization.removeprefix("Bearer ").strip(), greq.Request(), audience)
    except ValueError:
        return False
    return info.get("email") == who and info.get("email_verified", False)
