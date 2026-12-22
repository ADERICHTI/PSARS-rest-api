"""
Panic state machine for the telemetry endpoint, kept free of Firestore so it
can be tested on its own (test_panic_logic.py).

panic is a *state* the device holds until the wearer deliberately cancels it:

  - panic=true starts a panic, or keeps one going.
  - cancel=true is the only thing a device sends to end its panic. A plain
    panic=false never ends one: a unit that reboots or glitches and comes
    back reporting false must not tell everyone the person is safe.
  - press_id goes up by one on every real press of the panic control, so a
    new press can be told apart from a stuck unit that keeps repeating an
    old one.

A contact or the owner can also resolve a panic from the app (the
resolvePanic Cloud Function). That writes `stand_down` on the device doc.
While it's there, panic=true pings for the same press are ignored (the unit
is stuck, or the wearer is already safe) and the reply tells the device to
stand down. A higher press_id is a new press and starts a new panic; a
panic=false or cancel=true ping means the unit has let go, so the hold is
cleared. A device that sends no press_id is held until it lets go.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

# Two accepted pings closer together than this are throttled (429).
# Panic pings come every 10-15 s and heartbeats every 30-60 s, so only a
# faulty or misused unit gets near it.
MIN_PING_INTERVAL = timedelta(seconds=2)

# Faster than any vehicle a person could be in. A jump this fast between two
# pings is logged as a security event (a cloned key sending from elsewhere,
# or bad GPS) - the ping is still accepted.
MAX_PLAUSIBLE_SPEED_MPS = 250.0  # 900 km/h

# Failed-key attempts against one device_id before it's flagged.
FAILED_AUTH_LIMIT = 5
FAILED_AUTH_WINDOW = timedelta(minutes=15)


@dataclass
class Ping:
    panic: bool
    cancel: bool
    press_id: Optional[int]


@dataclass
class Outcome:
    active: bool                      # panic state after this ping
    started: bool = False             # this ping started a new panic
    ended: bool = False               # this ping ended the panic (cancel)
    ignored_stuck: bool = False       # panic=true ignored because of stand_down
    clear_stand_down: bool = False
    press_id: Optional[int] = None    # press_id to keep on device_panic
    command: Optional[str] = None     # "stand_down" or None
    warnings: list = field(default_factory=list)


def next_panic_state(device: dict, ping: Ping) -> Outcome:
    dp = device.get("device_panic") or {}
    was_active = bool(dp.get("active"))
    current_press = dp.get("press_id")
    stand_down = device.get("stand_down")

    if ping.cancel:
        return Outcome(
            active=False,
            ended=was_active,
            clear_stand_down=bool(stand_down),
            press_id=current_press,
        )

    if not ping.panic:
        # Not a cancel: the panic (if any) carries on. The unit has let go of
        # the button though, so any stand-down hold is over.
        out = Outcome(active=was_active, clear_stand_down=bool(stand_down), press_id=current_press)
        if was_active:
            out.warnings.append("panic=false without cancel during a panic (ignored)")
        return out

    # panic=true
    if stand_down:
        held = stand_down.get("press_id")
        new_press = ping.press_id is not None and held is not None and ping.press_id > held
        if not new_press:
            return Outcome(active=False, ignored_stuck=True, command="stand_down", press_id=current_press)
        # A new, real press after a resolve.
        return Outcome(active=True, started=True, clear_stand_down=True, press_id=ping.press_id)

    if was_active:
        # Still the same emergency, even if the wearer pressed again.
        ids = [p for p in (current_press, ping.press_id) if p is not None]
        return Outcome(active=True, press_id=max(ids) if ids else None)

    return Outcome(active=True, started=True, press_id=ping.press_id)


def alert_status(device: dict, active: bool) -> str:
    """What the reply tells the device about its alert."""
    if not active:
        return "none"
    acks = device.get("alert_acks") or {}
    return "acknowledged" if acks else "active"


def too_soon(last_ping_at: Optional[datetime], now: datetime) -> bool:
    return last_ping_at is not None and now - last_ping_at < MIN_PING_INTERVAL


def distance_m(lat1, lng1, lat2, lng2) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def implausible_jump(prev: Optional[dict], prev_at: Optional[datetime], lat: float, lng: float, now: datetime) -> Optional[float]:
    """Speed in m/s if the move since the last ping is impossible, else None."""
    if not prev or prev_at is None:
        return None
    plat, plng = prev.get("latitude"), prev.get("longitude")
    if not isinstance(plat, (int, float)) or not isinstance(plng, (int, float)):
        return None
    if (plat, plng) == (0, 0) or (lat, lng) == (0, 0):
        return None  # no GPS fix on one side
    seconds = max((now - prev_at).total_seconds(), 1.0)
    speed = distance_m(plat, plng, lat, lng) / seconds
    return speed if speed > MAX_PLAUSIBLE_SPEED_MPS else None


def failed_auth_update(secret: dict, now: datetime) -> tuple[dict, bool]:
    """New failed-attempt counters for secrets/auth, and whether to flag now."""
    start = secret.get("failed_auth_window_start")
    count = secret.get("failed_auth_count", 0)
    if start is None or now - start > FAILED_AUTH_WINDOW:
        start, count = now, 0
    count += 1
    flag = count == FAILED_AUTH_LIMIT
    return {"failed_auth_window_start": start, "failed_auth_count": count}, flag
