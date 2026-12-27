"""Many random people, times, places and network quality (a few minutes):  python tests/wide.py
run_tests.py checks single stories; this shows how often Deffee is right. Exits 1 below target.
--days 56   teach each person for longer first (default 28), to see whether it improves."""

import collections
import copy
import math
import multiprocessing
import random
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parents[2]), str(Path(__file__).parent)]

from deffee import engine as e      # noqa: E402
import people as pp                   # noqa: E402

LEARN = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 28
LEARN -= LEARN % 7


def feed(prof, st, pings):
    asks = notes = 0
    prev = None

    def count(v):
        nonlocal asks, notes
        if v.raised:
            asks += v.level == 2
            notes += v.level == 1
            if v.level == 2:
                e.answer(prof, st, True)
    for p in pings:
        t = (prev or p.at) + 240
        while t < p.at:
            count(e.check_silence(prof, st, t))
            t += 60
        prev = p.at
        count(e.check(prof, st, p))
    return asks, notes


def somewhere(rng):
    """A random place 8 to 20 km out: some of it ground the rider knows."""
    d, a = rng.uniform(8000, 20000), rng.uniform(0, 2 * math.pi)
    return d * math.cos(a), d * math.sin(a)


def one_day(rng, prof, st, kind, seed, change, start_hour, after):
    """Highest level in the two hours after `start_hour + after` on one changed day."""
    day = LEARN + rng.randrange(1, 7)
    P, S = copy.deepcopy(prof), copy.deepcopy(st)
    start = (pp.DAY0 + day) * 86400 - pp.TZ + start_hour * 3600 + after
    best = 0
    for p in pp.Person(kind, seed + 200).pings(LEARN, day - LEARN + 2, {day: change, day + 1: lambda l: []}):
        if p.at > start + 7200:
            break
        v = e.check(P, S, p)
        if p.at < start - 600 and v.level >= 2:
            e.answer(P, S, True)
        if p.at >= start:
            best = max(best, v.level)
    return best


def tally(box, best):
    box[0] += 1
    box[1] += best >= 1
    box[2] += best >= 2


def one_person(job):
    gaps, kind, seed = job
    rng = random.Random(f"{job}")
    prof, st, out = e.new_profile(), e.new_state(), []
    a, _ = feed(prof, st, pp.Person(kind, seed).pings(0, LEARN, gaps=gaps))
    b, n = feed(copy.deepcopy(prof), copy.deepcopy(st), pp.Person(kind, seed + 100).pings(LEARN, 28, gaps=gaps))
    for _ in range(8):
        hour = rng.choice([9, 11, 13, 15, 17, 19, 21, 22, 23, 1, 3])
        when = ("night, everyone" if hour >= 21 or hour < 5 else
                f"day, {kind if kind in ('rider', 'bus') else 'others'}")
        out.append((when, one_day(rng, prof, st, kind, seed, pp.taken(hour, to=somewhere(rng)), hour, 600 / 1.3)))
    if kind == "bus":
        for _ in range(4):
            out.append(("wrong bus", one_day(rng, prof, st, kind, seed, pp.wrong_bus(somewhere(rng)), 7.2, 0)))
    for name, trip in (("own car", pp.drive_out), ("taxi", pp.taxi_out)):
        hour = rng.choice([10, 12, 14, 16])
        out.append((name, one_day(rng, prof, st, kind, seed, trip(hour, somewhere(rng)), hour, 0)))
    return a + b, n, out


if __name__ == "__main__":
    boxes = collections.defaultdict(lambda: [0, 0, 0])     # times, noticed, check-in
    jobs = [(g, k, s) for g in (0.02, 0.1) for k in pp.KINDS for s in range(10, 16)]
    false_asks = notices = 0
    with multiprocessing.Pool() as pool:
        for asks, notes, out in pool.imap_unordered(one_person, jobs):
            false_asks += asks
            notices += notes
            for key, best in out:
                tally(boxes[key], best)
    weeks = len(jobs) * (LEARN // 7 + 4)

    print(f"\nAfter {LEARN} days of learning")
    bad = False
    # Targets sit a little under today's level, so a change that makes it worse shows up.
    for key, target in (("night, everyone", 0.95), ("day, others", 0.90), ("day, bus", 0.85), ("day, rider", 0.85), ("wrong bus", 0.85)):
        n, seen, asked = boxes[key]
        ok = asked / n >= target
        bad |= not ok
        print(f"{'PASS' if ok else 'FAIL'}  Taken ({key}): check-in {asked} of {n}, at least a notice {seen} of {n}")
    rate = false_asks / weeks
    ok = rate <= 0.05
    bad |= not ok
    print(f"{'PASS' if ok else 'FAIL'}  Ordinary life: {false_asks} needless check-ins in {weeks} person-weeks")
    for name in ("own car", "taxi"):
        n, seen, asked = boxes[name]
        print(f"      Harmless trip somewhere new by {name}: check-in {asked} of {n}, at least a notice {seen} of {n}")
    print(f"      Quiet notices: {notices / (len(jobs) * 4):.1f} a week per person")
    sys.exit(bad)
