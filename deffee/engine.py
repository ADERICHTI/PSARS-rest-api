"""
Deffee's fast layer: learns one person's routine and checks every ping against it.

Pure functions over two plain dicts, with no network and no database:

  profile  what has been learned (hours, places, sensitivity). Changes about once an hour.
  state    short-term memory (last few pings, the open episode). Changes on every ping, and is
           small enough to ride on the device document PSARS already reads and writes.

Levels: 0 normal, 1 notice (quiet note to the person), 2 check-in ("Are you okay?"),
3 alert (contacts are told). check() never goes above 2: an alert needs "help", no answer, or
the second opinion raising a check-in. The panic button does not pass through Deffee at all.
"""

import math
from dataclasses import dataclass, field
from typing import Optional

NORMAL, NOTICE, CHECK_IN, ALERT = 0, 1, 2, 3

LEARNING_DAYS = 14          # head start: it only learns and asks nothing; the panic button covers
FULL_DAY_HOURS = 12         # a day counts towards learning only if the unit was on this many hours
WORN_PINGS = 20             # pings in an hour for it to count as worn (20 min at 60 s pings)
BREAK_DAYS = 30             # unused this long: their routine may have changed, so learn again...
RELEARN_DAYS = 7            # ...for this many full days
ALPHA = 0.1                 # how fast an hour's normal follows a changing life
K_START, K_MIN, K_MAX = 3.0, 2.5, 4.0
SPREAD_MIN, SPREAD_MAX = 1.5, 5.0   # m/s; the cap stops a varied life from hiding everything

WALK_MIN, WALK_MAX = 0.7, 2.5       # m/s
VEHICLE = 7.0                       # m/s, about 25 km/h
IMPOSSIBLE = 70.0                   # m/s; a jump this fast is bad GPS
WANDER_M = 35.0                     # GPS drift of a unit that isn't moving

CELL = 0.0025               # degrees, about 280 m
SPOT = CELL / 2             # finer, for where someone gets into a vehicle
CELL_DAYS = 2               # days seen before a place counts as familiar
MAX_CELLS = 3000
FORGET_CELLS_DAYS = 90

WALKED_S = 150              # this long on foot just before
PICKUP_S = 30 * 60          # how long a pickup stays part of the picture
ROAMER = 0.15               # one-off pickup spots per day; above this they say less about a person
FAR_M = 3000                # this far past the last familiar ground

NEW_STOP_S = 20 * 60
EPISODE_QUIET_S = 30 * 60   # this long with nothing odd closes an episode
# "Are you okay?" waits 3 minutes, buzzing every 30 s (owner, 2026-12-21). Once it has seen how
# fast this person really answers, it waits 3 times that, never under 1 minute. A missed check-in
# (no answer, then "I'm fine") puts it back to 3 minutes.
WAIT_MAX_S, WAIT_MIN_S, BUZZ_EVERY_S = 180, 60, 30
ANSWERS_TO_TRUST = 6         # answers seen before the wait fully follows them
GAP_MIN_S, GAP_MAX_S = 10 * 60, 30 * 60
LOW_BATTERY = 10


@dataclass
class Ping:
    at: float                        # unix seconds
    lat: float
    lng: float
    speed: Optional[float] = None    # m/s, if the unit reports it
    battery: Optional[float] = None


@dataclass
class Verdict:
    level: int = NORMAL
    reasons: list = field(default_factory=list)
    raised: bool = False             # the level just went up: act on this one
    profile_changed: bool = False    # save the profile (about once an hour)
    buzz: bool = False               # check-in still waiting: buzz the phone again
    silent: bool = False             # duress: alert contacts, but show nothing on the person's phone


def new_profile(tz_hours: float = 1.0) -> dict:
    return {"v": 1, "tz": tz_hours, "k": K_START, "days": 0, "last_day": None,
            "week": {}, "day": {}, "cells": {}, "pickups": {}, "gap": 120.0}


def new_state() -> dict:
    return {"recent": [], "odd_place": 0, "known_at": None, "pickup": None, "still": None, "hour": None,
            "episode": None, "silence": 0}


# ---- time and distance -----------------------------------------------------------------

def _local(profile, at):
    """(day number, hour of week 0-167, hour of day, weekend?) in the person's own time."""
    t = at + profile["tz"] * 3600
    day = int(t // 86400)
    hour = int(t % 86400 // 3600)
    weekday = (day + 3) % 7          # 1 Jan 1970 was a Thursday
    return day, weekday * 24 + hour, hour, weekday >= 5


def metres(a_lat, a_lng, b_lat, b_lng):
    y = (b_lat - a_lat) * 111_195
    x = (b_lng - a_lng) * 111_195 * math.cos(math.radians((a_lat + b_lat) / 2))
    return math.hypot(x, y)


def _cell(lat, lng, size=CELL):
    return math.floor(lat / size), math.floor(lng / size)


def _familiar(cells, lat, lng, size=CELL):
    a, b = _cell(lat, lng, size)
    for i in (a, a - 1, a + 1):
        for j in (b, b - 1, b + 1):
            c = cells.get(f"{i},{j}")
            if c and c[0] >= CELL_DAYS:
                return True
    return False


# ---- what is normal at this hour -------------------------------------------------------

def _normal_at(profile, how):
    """(usual top speed, spread) for an hour of the week, falling back while data is thin."""
    hour, weekend = how % 24, how // 24 >= 5
    s = profile["week"].get(str(how))
    if not s or s[0] < 4:
        s = profile["day"].get(f"{int(weekend)}-{hour}")
        if not s or s[0] < 3:
            return (1.0, 2.0) if hour >= 22 or hour < 5 else (8.0, 5.0)
    return s[1], min(SPREAD_MAX, max(SPREAD_MIN, math.sqrt(s[2])))


def _speed_z(profile, how, speed):
    """How far above normal. Neighbouring hours count too: leaving early is not an emergency."""
    z = math.inf
    for h in (how - 1, how, how + 1):
        mean, spread = _normal_at(profile, h % 168)
        z = min(z, (speed - mean) / spread)
    return z


def _add_sample(table, key, x):
    n, mean, var = table.get(key, (0, 0.0, 0.0))
    a = max(ALPHA, 1 / (n + 1))
    d = x - mean
    table[key] = [min(n + 1, 999), round(mean + a * d, 3), round((1 - a) * (var + a * d * d), 3)]


# ---- learning --------------------------------------------------------------------------

def _learn_hour(profile, hour):
    """Fold one finished hour into the profile."""
    if hour["n"] >= 3:
        how = hour["how"]
        if hour["n"] >= WORN_PINGS:
            profile["day_hours"] = profile.get("day_hours", 0) + (profile["last_day"] == hour["day"])
        _add_sample(profile["week"], str(how), hour["top"])
        _add_sample(profile["day"], f"{int(how // 24 >= 5)}-{how % 24}", hour["top"])
    day, cells, pickups = hour["day"], profile["cells"], profile["pickups"]
    for table, keys in ((cells, hour["cells"]), (pickups, hour["pickups"])):
        for key in keys:
            c = table.get(key)
            if c is None:
                table[key] = [1, day]
            elif c[1] != day:
                table[key] = [min(c[0] + 1, 99), day]
    if profile["last_day"] != day:
        # The day before is finished: it counts only if the unit was worn for most of it.
        if profile.get("day_hours", 0) >= FULL_DAY_HOURS:
            profile["days"] += 1
        profile["last_day"] = day
        profile["day_hours"] = int(hour["n"] >= WORN_PINGS)
        for table in (cells, pickups):
            for key in [k for k, c in table.items() if day - c[1] > FORGET_CELLS_DAYS]:
                del table[key]
        if len(cells) > MAX_CELLS:
            for key in sorted(cells, key=lambda k: cells[k][1])[:len(cells) - MAX_CELLS]:
                del cells[key]


def _remember(profile, state, at, speed, path):
    """Collect this ping into the current hour. True when a finished hour was learned."""
    day, how, _, _ = _local(profile, at)
    hour, changed = state["hour"], False
    if hour and (hour["how"] != how or hour["day"] != day):
        ep = state["episode"]
        if ep and ep["level"] >= CHECK_IN and not ep["ok"]:
            ep["held"] = (ep["held"] + [hour])[-12:]    # learned only if the person says they're fine
        else:
            _learn_hour(profile, hour)
            changed = True
        hour = None
    if hour is None:
        hour = state["hour"] = {"day": day, "how": how, "n": 0, "top": 0.0, "cells": [], "pickups": []}
    hour["n"] += 1
    hour["top"] = round(max(hour["top"], speed), 2)
    up = state["pickup"]
    if up and up["seen"] and up["at"] == at and up["cell"] not in hour["pickups"]:
        hour["pickups"].append(up["cell"])
    for key in path:
        if key not in hour["cells"] and len(hour["cells"]) < 400:
            hour["cells"].append(key)
    return changed


# ---- the check, once per ping ----------------------------------------------------------

def _speed_now(recent, ping):
    """Raw speed for this ping. With no unit speed, work it out and ignore GPS wander:
    a stray point jumps out and straight back, so the two-step distance stays small."""
    if ping.speed is not None:
        return max(0.0, ping.speed)
    if not recent:
        return 0.0
    out = None
    for old in recent[-2:]:
        d = metres(old["lat"], old["lng"], ping.lat, ping.lng)
        v = 0.0 if d < WANDER_M else d / max(ping.at - old["at"], 1)
        out = v if out is None else min(out, v)
    return out


def check(profile: dict, state: dict, ping: Ping) -> Verdict:
    """Compare one ping with the person's normal, then learn from it. Updates both dicts."""
    recent = state["recent"]
    back = profile["last_day"] is not None and _local(profile, ping.at)[0] - profile["last_day"] > BREAK_DAYS
    if back and profile["days"] > LEARNING_DAYS - RELEARN_DAYS:
        profile["days"] = LEARNING_DAYS - RELEARN_DAYS      # back after a long break: learn again first
    if recent:
        gap = ping.at - recent[-1]["at"]
        if gap <= 0:
            return Verdict(state["episode"]["level"] if state["episode"] else NORMAL)
        if state["silence"] < CHECK_IN and gap > 60:
            # Rises quickly, fades slowly: the longest silences this unit usually has.
            gap = min(gap, GAP_MAX_S)
            g = profile["gap"]
            profile["gap"] = round(g + (gap - g) * (0.2 if gap > g else 0.002), 1)
    state["silence"] = 0

    if ping.lat == 0 and ping.lng == 0:          # no GPS fix: the unit is alive, nothing to compare
        if recent:
            recent[-1]["at"], recent[-1]["bat"] = ping.at, ping.battery
        return Verdict(state["episode"]["level"] if state["episode"] else NORMAL)

    raw = _speed_now(recent, ping)
    if raw > IMPOSSIBLE:
        raw = 0.0
    last = recent[-1] if recent else None
    recent.append({"at": ping.at, "lat": ping.lat, "lng": ping.lng, "v": round(raw, 2), "bat": ping.battery})
    del recent[:-14]
    speed = sorted(r["v"] for r in recent[-3:])[len(recent[-3:]) // 2]
    if last and ping.at - last["at"] > 150 and raw >= VEHICLE / 2 and metres(
            last["lat"], last["lng"], ping.lat, ping.lng) > 1500:
        speed = max(speed, raw, VEHICLE)     # covered real distance while out of signal: they were driven

    # The places passed since the last ping (a car covers several between two pings).
    here = _cell(ping.lat, ping.lng)
    path = [f"{here[0]},{here[1]}"]
    if last and ping.at - last["at"] <= 150 and raw > WALK_MAX:
        steps = min(12, int(metres(last["lat"], last["lng"], ping.lat, ping.lng) / 200))
        for i in range(1, steps):
            f = i / steps
            a, b = _cell(last["lat"] + (ping.lat - last["lat"]) * f, last["lng"] + (ping.lng - last["lng"]) * f)
            path.append(f"{a},{b}")

    points, reasons = _signals(profile, state, ping, speed)
    if profile["days"] < LEARNING_DAYS:
        points, reasons = 0, []
    verdict = _episode(profile, state, ping, points, reasons)
    verdict.profile_changed |= _remember(profile, state, ping.at, speed, path) or back
    return verdict


def _pickup(profile, state, ping, speed):
    """Was walking, now at vehicle speed. Worth 2 points where this person never gets into a
    vehicle, 0 at their usual bus stop, 1 for someone who hops into taxis all over town."""
    up = state["pickup"]
    if up and ping.at - up["at"] <= PICKUP_S:
        return up["points"]
    state["pickup"] = None
    if speed < VEHICLE:
        return 0
    # Counted in time, not pings, so a network gap during the walk or the ride doesn't hide it.
    recent = state["recent"]
    until = recent[-2]["at"] if len(recent) > 1 else ping.at
    walked, seen, at = 0, 0, None
    for a, b in zip(recent, recent[1:-1]):
        if WALK_MIN <= b["v"] <= WALK_MAX and until - b["at"] <= 600:
            step = b["at"] - a["at"]
            walked, at = walked + step, b
            seen += step if step <= 150 else 0
    if walked < WALKED_S:
        return 0
    spots = profile["pickups"]
    if _familiar(spots, at["lat"], at["lng"], SPOT):
        points = 0
    else:
        one_offs = sum(1 for c in spots.values() if c[0] < CELL_DAYS)
        points = 1 if one_offs / min(max(profile["days"], 1), FORGET_CELLS_DAYS) >= ROAMER else 2
    a, b = _cell(at["lat"], at["lng"], SPOT)
    state["pickup"] = {"at": ping.at, "cell": f"{a},{b}", "points": points,
                       "seen": seen >= WALKED_S}     # a guess across a gap is checked, but not learned
    return points


def _signals(profile, state, ping, speed):
    _, how, hod, _ = _local(profile, ping.at)
    points, reasons = 0, []

    pickup = _pickup(profile, state, ping, speed)
    if speed >= VEHICLE:
        z = _speed_z(profile, how, speed)
        if z > profile["k"]:
            points += 2 if z > 2 * profile["k"] else 1
            reasons.append("unusual_speed")

    new_place = far = False
    if _familiar(profile["cells"], ping.lat, ping.lng):
        state["odd_place"] = 0
        state["known_at"] = {"lat": ping.lat, "lng": ping.lng}
    else:
        state["odd_place"] += 1
        known = state["known_at"]
        far = bool(known) and metres(known["lat"], known["lng"], ping.lat, ping.lng) > FAR_M
        if speed >= VEHICLE and state["odd_place"] >= 3:
            new_place = True
            reasons.append("unfamiliar_route")

    still = state["still"]
    if still and metres(still["lat"], still["lng"], ping.lat, ping.lng) < 120:
        if state["odd_place"] and ping.at - still["at"] >= NEW_STOP_S:
            new_place = True
            reasons.append("long_stop_new_place")
    else:
        state["still"] = {"at": ping.at, "lat": ping.lat, "lng": ping.lng}
    points += new_place

    # A pickup only adds up with something else. On its own it is just someone getting a lift.
    # The usual bus stop is fine until the ride leaves the usual ground: then it may be the wrong bus.
    if state["pickup"] and far:
        points += max(pickup, 2 if pickup == 0 else 1) + 1
        reasons += ["sudden_pickup" if pickup else "usual_stop_wrong_way", "far_from_usual"]
    elif pickup and points:
        points += pickup
        reasons.append("sudden_pickup")

    # Night only counts for someone who is normally still at this hour (not a night worker).
    if points and (hod >= 22 or hod < 5) and _normal_at(profile, how)[0] < 2.0:
        points += 1
        reasons.append("quiet_hour")
    return points, reasons


def _level(points):
    return CHECK_IN if points >= 4 else NOTICE if points >= 2 else NORMAL


def _episode(profile, state, ping, points, reasons):
    """One event from start to finish is one episode, so a person is asked once, not every ping."""
    ep = state["episode"]
    if ep and points == 0 and ping.at - ep["seen"] > EPISODE_QUIET_S:
        if ep["level"] < CHECK_IN or ep["ok"]:
            ep = state["episode"] = None
    if points < 2 and not ep:
        return Verdict()
    if ep is None:
        ep = state["episode"] = {"from": ping.at, "seen": ping.at, "level": NORMAL, "reasons": [],
                                 "ok": False, "ok_for": [], "asked": None, "held": []}
    if points:
        ep["seen"] = ping.at
    for r in reasons:
        if r not in ep["reasons"]:
            ep["reasons"].append(r)

    level = _level(points)
    if ep["ok"]:
        # They said they're fine. Ask again only about something that wasn't there before.
        if level < CHECK_IN or set(reasons) <= set(ep["ok_for"]):
            return Verdict(NORMAL, list(ep["reasons"]))
        ep["ok"] = False
        ep["level"] = NORMAL
    raised = level > ep["level"]
    if raised:
        ep["level"] = level
        if level == CHECK_IN:
            ep["asked"] = ping.at
    return Verdict(ep["level"], list(ep["reasons"]), raised)


# ---- things that happen without a ping -------------------------------------------------

def check_silence(profile: dict, state: dict, now: float) -> Verdict:
    """Run on a timer: a unit that stops calling can't be noticed by code it calls."""
    if not state["recent"] or profile["days"] < LEARNING_DAYS:
        return Verdict()
    last, ep = state["recent"][-1], state["episode"]
    quiet = now - last["at"]
    limit = min(GAP_MAX_S, max(GAP_MIN_S, 2.5 * profile["gap"]))
    worried = ep and ep["level"] >= NOTICE and not ep["ok"]
    if worried:
        level = CHECK_IN if quiet >= 5 * 60 else NORMAL      # already odd, and now gone quiet
    elif quiet < limit:
        level = NORMAL
    elif last["bat"] is not None and last["bat"] <= LOW_BATTERY:
        level = NOTICE                                       # most likely a flat battery
    else:
        level = CHECK_IN if quiet >= 2 * limit else NORMAL   # short network gaps are nobody's news
    raised = level > state["silence"]
    if raised:
        state["silence"] = level
        if level == CHECK_IN:
            if not ep or ep["ok"]:
                ep = state["episode"] = {"from": last["at"], "seen": now, "level": CHECK_IN, "reasons": [],
                                         "ok": False, "ok_for": [], "asked": now, "held": []}
            elif ep["level"] < CHECK_IN:
                ep["level"], ep["asked"] = CHECK_IN, now
            ep["reasons"].append("went_silent")
    return Verdict(state["silence"], ["went_silent"] if level else [], raised)


def check_in_wait(profile: dict) -> float:
    """Seconds to wait for an answer, shorter as Deffee learns how quickly this person replies."""
    n, mean = profile.get("answers", (0, 0.0))
    if n < 2:
        return WAIT_MAX_S
    trust = min(1.0, (n - 1) / (ANSWERS_TO_TRUST - 1))
    target = min(WAIT_MAX_S, max(WAIT_MIN_S, 3 * mean))
    return round(WAIT_MAX_S - (WAIT_MAX_S - target) * trust)


def check_in_tick(profile: dict, state: dict, now: float, last_tick: float) -> Verdict:
    """Run every few seconds while a check-in is open: buzz again, then alert if still no answer."""
    ep = state["episode"]
    if not (ep and ep["level"] == CHECK_IN and ep["asked"]):
        return Verdict(ep["level"] if ep else NORMAL)
    waited = now - ep["asked"]
    if waited >= check_in_wait(profile):
        ep["level"], ep["missed"] = ALERT, True
        return Verdict(ALERT, ep["reasons"] + ["no_answer"], True)
    buzz = waited // BUZZ_EVERY_S > max(0, last_tick - ep["asked"]) // BUZZ_EVERY_S
    return Verdict(CHECK_IN, list(ep["reasons"]), buzz=bool(buzz))


def answer(profile: dict, state: dict, fine: bool, now: float = None, duress: bool = False) -> Verdict:
    """The person's own reply. The only thing that can stand a check-in or alert down.

    duress=True: they entered their duress PIN (owner, 2026-12-21). Their phone shows the same as
    "I'm fine", but contacts are alerted silently, nothing is learned, and later "I'm fine" answers
    are ignored: only a contact or responder can end it (resolve()). Deffee never sees the PIN; the
    app or backend checks it and passes the flag."""
    ep = state["episode"]
    if duress:
        if not ep:
            ep = state["episode"] = {"from": now, "seen": now, "level": NORMAL, "reasons": [], "ok": False,
                                     "ok_for": [], "asked": None, "held": []}
        ep.update(level=ALERT, duress=True, ok=False, held=[])    # held hours are never learned
        if "duress" not in ep["reasons"]:
            ep["reasons"].append("duress")
        return Verdict(ALERT, list(ep["reasons"]), True, silent=True)
    if not ep:
        return Verdict()
    if ep.get("duress"):
        return Verdict(ALERT, list(ep["reasons"]), silent=True)   # a forced "I'm fine" changes nothing
    if now is not None and ep.get("asked"):
        took = now - ep["asked"]
        if fine and ep.get("missed"):
            profile["answers"] = [0, 0.0]     # they were fine but didn't answer in time: wait longer
        elif took <= WAIT_MAX_S:
            n, mean = profile.get("answers", (0, 0.0))
            a = max(0.2, 1 / (n + 1))
            profile["answers"] = [min(n + 1, 99), round(mean + a * (took - mean), 1)]
    if not fine:
        ep["level"] = ALERT
        profile["k"] = round(max(K_MIN, profile["k"] - 0.3), 2)
        return Verdict(ALERT, ep["reasons"] + ["asked_for_help"], True, True)
    for hour in ep["held"]:
        _learn_hour(profile, hour)
    ep.update(held=[], ok=True, ok_for=list(ep["reasons"]), level=NORMAL, asked=None, missed=False)
    profile["k"] = round(min(K_MAX, profile["k"] + 0.1), 2)
    return Verdict(NORMAL, list(ep["reasons"]), False, True)


def resolve(state: dict) -> Verdict:
    """A contact or responder ended the alert in the app. Nothing from the episode is learned."""
    state["episode"] = None
    state["silence"] = 0
    return Verdict()
