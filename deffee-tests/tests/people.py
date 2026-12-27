"""
Made-up people for testing Deffee. No real person's data.

A day is a list of legs: (start hour, kind, from, to, speed m/s). Between legs they stay put.
Positions are metres east/north of a centre point, turned into lat/lng with GPS noise.
"""

import math
import random

from deffee.engine import Ping

LAT0, LNG0 = 7.39, 3.90
DAY0 = 20605            # a Monday
TZ = 3600
M = 1 / 111_195

HOME, WORK, MARKET, SCHOOL, CHURCH = (0, 0), (7000, 4000), (1500, -900), (1100, 700), (-2500, 1800)
STOP = (-400, 300)


class Person:
    def __init__(self, kind, seed, every=60):
        self.kind, self.rng, self.every = kind, random.Random(f"{kind}-{seed}"), every

    def legs(self, day):
        r, wd = self.rng, (day + 3) % 7
        j = lambda h, s=0.25: h + r.gauss(0, s)
        car = lambda: max(8, r.gauss(13, 2))
        walk = lambda: r.uniform(1.1, 1.6)
        k = self.kind
        if k == "office":
            if wd < 5:
                legs = [(j(7.5), HOME, WORK, car()), (j(17.3, 0.4), WORK, HOME, car())]
                if r.random() < 0.3:
                    legs.append((j(19.5), HOME, MARKET, walk()))
                    legs.append((legs[-1][0] + 0.9, MARKET, HOME, walk()))
                return legs
            at, to = (9.5, CHURCH) if wd == 6 else (11, MARKET)
            return [(j(at), HOME, to, car()), (j(at + 3), to, HOME, car())]
        if k == "home":              # works from home, walks, hardly ever in a car
            legs = []
            if r.random() < 0.7:
                legs = [(j(10, 0.5), HOME, MARKET, walk()), (j(11.8), MARKET, HOME, walk())]
            if r.random() < 0.4:
                legs += [(j(17), HOME, SCHOOL, walk()), (j(18.2), SCHOOL, HOME, walk())]
            return legs
        if k == "student":
            return [] if wd == 6 else [(j(7.7), HOME, SCHOOL, walk()), (j(15, 0.5), SCHOOL, HOME, walk()),
                                       (j(18.5), HOME, MARKET, walk()), (j(19.8), MARKET, HOME, walk())]
        if k == "nurse":             # night shifts, four a week, all year
            return [(j(20.7), HOME, WORK, car()), (j(6.8), WORK, HOME, car())] if wd in (0, 1, 3, 4) else \
                   [(j(6.8), WORK, HOME, car())] if wd in (2, 5) else []
        if k == "bus":               # walks to a bus stop, rides, sometimes from somewhere else
            if wd == 6:
                return []
            stop = STOP if r.random() < 0.9 else (300, -500)
            t, u = j(7), j(17.5, 0.4)
            ride = max(8, r.gauss(11, 2))
            near = (WORK[0] - 300, WORK[1])
            return [(t, HOME, stop, 1.3), (t + 0.2, stop, near, ride), (t + 1, near, WORK, 1.3),
                    (u, WORK, near, 1.3), (u + 0.15, near, stop, ride), (u + 1, stop, HOME, 1.3)]
        if k == "rider":             # deliveries all over town, all day
            if wd == 6:
                return []
            legs, at, t = [], HOME, j(8.5)
            while t < 19:
                to = (r.randrange(-6, 7) * 1000, r.randrange(-6, 7) * 1000)
                v = max(8, r.gauss(11, 2))
                legs.append((t, at, to, v))
                t += math.dist(at, to) / v / 3600 + r.uniform(0.1, 0.5)
                at = to
            return legs + [(t, at, HOME, 11)]
        raise ValueError(k)

    def pings(self, first_day, days, extra=None, gaps=0.0):
        """extra: {day: function(legs) -> legs} to change one day. gaps: share of hours with
        a patch of no network."""
        out, at = [], None
        r = self.rng
        for d in range(first_day, first_day + days):
            day = DAY0 + d
            legs = self.legs(day)
            if extra and d in extra:
                legs = extra[d](legs)
            legs = sorted((l for l in legs), key=lambda l: l[0])
            if at is None:
                at = legs[0][1] if legs and legs[0][1] != HOME else HOME
            skip_until = 0
            for i in range(0, 86400, self.every):
                t = day * 86400 - TZ + i + r.uniform(-2, 2)
                h = i / 3600
                pos = at
                for s, a, b, v in legs:
                    if h < s:
                        break
                    dist = math.dist(a, b)
                    done = (h - s) * 3600 * v
                    f = 1 if dist == 0 else min(1, done / dist)
                    # Streets, not straight lines: along one axis, then the other.
                    x, y = b[0] - a[0], b[1] - a[1]
                    go = f * (abs(x) + abs(y))
                    gx = min(go, abs(x))
                    pos = (a[0] + math.copysign(gx, x), a[1] + math.copysign(go - gx, y))
                if gaps and i % 3600 == 0 and r.random() < gaps:
                    skip_until = i + r.uniform(300, 900)
                if i < skip_until:
                    continue
                n = 8 if r.random() > 0.004 else 600          # now and then, a wild GPS point
                out.append(Ping(t, LAT0 + (pos[1] + r.gauss(0, n)) * M,
                                LNG0 + (pos[0] + r.gauss(0, n)) * M / math.cos(math.radians(LAT0)), None, 80))
            at = legs[-1][2] if legs else at
        return out


KINDS = ("office", "home", "student", "nurse", "bus", "rider")
FAR = (-14000, 11000)        # a part of town none of them visit


def where(legs, hour):
    """(what they did earlier that day, where they are now)"""
    before = [l for l in legs if l[0] < hour - 1]
    return before, before[-1][2] if before else legs[0][1] if legs else HOME


def taken(hour, walked=600, v=17, to=FAR):
    """Walks off from wherever they are, then is driven somewhere far away and stays there."""
    def change(legs):
        before, at = where(legs, hour)
        mid = (at[0] + walked, at[1])
        return before + [(hour, at, mid, 1.3), (hour + walked / 1.3 / 3600, mid, to, v)]
    return change


def wrong_bus(to=FAR, v=14):
    """Walks to the usual stop at the usual time and gets into the wrong vehicle."""
    return lambda legs: [(7, HOME, STOP, 1.3), (7.2, STOP, to, v)]


def day_trip(legs):
    """A Saturday outing somewhere new, by car, and back home."""
    new = (9000, -8000)
    return [(11, HOME, new, 14), (15, new, HOME, 14)]


def late_home(legs):
    """Stuck at work: the same drive home, two hours late."""
    return [(s + 2 if a == WORK else s, a, b, v) for s, a, b, v in legs if b != MARKET and a != MARKET]


def taxi_out(hour, to, v=12):
    """Nothing wrong: walks to the road, takes a taxi somewhere new, and goes home later."""
    def change(legs):
        before, at = where(legs, hour)
        mid = (at[0] + 350, at[1] + 250)
        return before + [(hour, at, mid, 1.3), (hour + 0.12, mid, to, v), (hour + 4, to, HOME, v)]
    return change


def drive_out(hour, to, v=13):
    """Nothing wrong: drives somewhere new, and home later."""
    def change(legs):
        before, at = where(legs, hour)
        return before + [(hour, at, to, v), (hour + 4, to, HOME, v)]
    return change
