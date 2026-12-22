"""
Deffee's second layer: Gemini (Vertex AI) looks at a check-in, once per episode.

It only writes the message contacts get if the check-in becomes an alert. It never changes the
level (owner, 2026-12-21): a harmless taxi ride and an abduction give it the same facts, and in a
live test it raised 5 of 6 harmless trips. If it is slow or broken, a plain message is used. Gemini gets no name, no device id and no
coordinates, only what changed; PSARS adds the map link itself.
"""

import json
import os
import time
import urllib.request
from dataclasses import dataclass

from . import engine

MODEL = os.environ.get("DEFFEE_MODEL", "gemini-3.5-flash-lite")
# USD per million tokens (in, out). Same table as Dawn's pricing.js, read 2026-10-24.
PRICES = {"gemini-3.5-flash-lite": (0.30, 2.50), "gemini-3.6-flash": (0.75, 3.75)}
TIMEOUT_S = 8

WORDS = {
    "unusual_speed": "moving much faster than usual for this hour",
    "sudden_pickup": "was walking, then suddenly moving at vehicle speed",
    "unfamiliar_route": "travelling where they have not been seen before",
    "usual_stop_wrong_way": "got into a vehicle at a usual spot, but it left their usual routes",
    "far_from_usual": "now more than 3 km beyond anywhere they usually go",
    "long_stop_new_place": "stopped for over 20 minutes somewhere new",
    "quiet_hour": "this is an hour when they are normally still",
    "went_silent": "the device stopped reporting",
    "duress": "they answered with their secret danger code, so they may be with someone forcing them",
}

SYSTEM = """You are the second check in a personal safety system. A fast check has flagged a moment \
as unusual for this person, and the app is already asking them "Are you okay?".
If they ask for help or don't answer, their contacts are sent your message.
message: one or two short plain sentences for a worried family member, saying what changed and \
when. Use only the facts given. Do not guess at causes or crimes, and do not say the person is safe."""

SCHEMA = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
}


@dataclass
class Opinion:
    level: int
    message: str
    source: str            # "gemini" or "fallback"
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    error: str = ""

    @property
    def usd(self):
        a, b = PRICES.get(MODEL, PRICES["gemini-3.6-flash"])
        return (self.tokens_in * a + self.tokens_out * b) / 1e6


def facts(profile, state):
    ep, recent = state["episode"], state["recent"]
    t = time.gmtime(recent[-1]["at"] + profile["tz"] * 3600)
    _, how, _, _ = engine._local(profile, recent[-1]["at"])
    return {
        "local_time": time.strftime("%A %H:%M", t),
        "what_changed": [WORDS.get(r, r) for r in ep["reasons"]],
        "recent_speeds_kmh": [round(r["v"] * 3.6) for r in recent[-10:]],
        "usual_top_speed_this_hour_kmh": round(engine._normal_at(profile, how)[0] * 3.6),
        "minutes_since_it_started": round((recent[-1]["at"] - ep["from"]) / 60),
        "battery_percent": recent[-1]["bat"],
    }


def plain_message(f):
    return f"Something looks unusual ({f['local_time']}): " + "; ".join(f["what_changed"]) + "."


def _token():
    """DEFFEE_TOKEN when testing on a laptop; on Cloud Run, the service's own account."""
    if os.environ.get("DEFFEE_TOKEN"):
        return os.environ["DEFFEE_TOKEN"]
    import google.auth
    import google.auth.transport.requests
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def ask_gemini(f):
    """Returns (parsed answer, tokens in, tokens out). Raises on any trouble."""
    project = os.environ.get("DEFFEE_PROJECT") or os.environ["GOOGLE_CLOUD_PROJECT"]
    url = (f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global"
           f"/publishers/google/models/{MODEL}:generateContent")
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(f)}]}],
        "generationConfig": {"maxOutputTokens": 300, "responseMimeType": "application/json",
                             "responseJsonSchema": SCHEMA,
                             "thinkingConfig": {"thinkingLevel": "MINIMAL" if "lite" in MODEL else "LOW"}},
    }
    req = urllib.request.Request(url, json.dumps(body).encode(), {
        "Content-Type": "application/json", "Authorization": "Bearer " + _token()})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
        out = json.load(res)
    use = out.get("usageMetadata", {})
    text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
    return (json.loads(text), use.get("promptTokenCount", 0),
            use.get("candidatesTokenCount", 0) + use.get("thoughtsTokenCount", 0))


def second_opinion(profile, state, ask=ask_gemini) -> Opinion:
    """Call once when a check-in opens, beside it. Keep the message for an alert, if one comes."""
    ep = state["episode"]
    f = facts(profile, state)
    start = time.perf_counter()
    try:
        got, tin, tout = ask(f)
        message = str(got["message"]).strip()[:400] or plain_message(f)
        return Opinion(ep["level"], message, "gemini", time.perf_counter() - start, tin, tout)
    except Exception as e:
        return Opinion(ep["level"], plain_message(f), "fallback", time.perf_counter() - start,
                       error=f"{type(e).__name__}: {e}"[:200])
