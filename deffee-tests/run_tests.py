"""
Deffee's tests, in one command:   python run_tests.py
With real Gemini calls (a fraction of a cent):   python run_tests.py --live <google-cloud-project>
Many random people and times (about 5 minutes):  python tests/wide.py

Sections: cost and speed, catches trouble, stays quiet, safety rules.
Writes the result to last-run.md. Exits 1 if anything failed.
"""

import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent
sys.path[:0] = [str(ROOT.parent), str(ROOT / "tests")]

from deffee import engine as e, second_opinion as so          # noqa: E402
import people as pp                                            # noqa: E402

rows, notes = [], []


def test(section, name, ok, got):
    rows.append((section, name, bool(ok), str(got)))
    print(f"{'PASS' if ok else 'FAIL'}  {section:<15} {name}  [{got}]", flush=True)


def feed(profile, state, pings, reply=None):
    """Runs pings plus the one-minute silence timer. reply='fine' answers check-ins at once.
    Returns [(time, level, reasons)] for every raise, and how many times the profile was saved."""
    events, saves, prev = [], 0, None
    for p in pings:
        if prev and p.at - prev > 240:
            t = prev + 240
            while t < p.at:
                v = e.check_silence(profile, state, t)
                if v.raised:
                    events.append((t, v.level, v.reasons))
                    if v.level == 2 and reply:
                        e.answer(profile, state, True)
                t += 60
        prev = p.at
        v = e.check(profile, state, p)
        saves += v.profile_changed
        if v.raised:
            events.append((p.at, v.level, v.reasons))
            if v.level == 2 and reply:
                e.answer(profile, state, True)
    return events, saves


LEARN = 28
print("Teaching Deffee six made-up people for 28 days each...", flush=True)
trained = {}
for kind in pp.KINDS:
    person, prof, st = pp.Person(kind, 1), e.new_profile(), e.new_state()
    feed(prof, st, person.pings(0, LEARN, gaps=0.02), "fine")
    trained[kind] = (prof, st)


def fresh(kind):
    return copy.deepcopy(trained[kind])


# ---- stays quiet -----------------------------------------------------------------------
asked_total = 0
TEST_DAYS = 28
for kind in pp.KINDS:
    prof, st = fresh(kind)
    ev, _ = feed(prof, st, pp.Person(kind, 2).pings(LEARN, TEST_DAYS, gaps=0.02), "fine")
    asked = [x for x in ev if x[1] >= 2]
    asked_total += len(asked)
    test("Stays quiet", f"{kind}: 4 ordinary weeks, at most 1 needless check-in", len(asked) <= 1,
         f"{len(asked)} check-ins, {sum(x[1] == 1 for x in ev)} notices")

prof, st = fresh("office")
ev, _ = feed(prof, st, pp.Person("office", 3).pings(33, 1, {33: pp.day_trip}))
test("Stays quiet", "Saturday trip somewhere new: a notice at most", all(x[1] < 2 for x in ev), [x[1:] for x in ev])
prof, st = fresh("office")
ev, _ = feed(prof, st, pp.Person("office", 3).pings(29, 1, {29: pp.late_home}))
test("Stays quiet", "Two hours late leaving work: a notice at most", all(x[1] < 2 for x in ev), [x[1:] for x in ev])

prof, st = e.new_profile(), e.new_state()
ev, _ = feed(prof, st, pp.Person("office", 4).pings(0, 13, {5: pp.taken(23)}, gaps=0.1))
test("Stays quiet", "First two weeks: only learns, asks nothing (the panic button covers)", not ev, f"{len(ev)} messages")

prof, st = e.new_profile(), e.new_state()
hour_a_day = [p for p in pp.Person("office", 7).pings(0, 30) if 8 <= (p.at + pp.TZ) % 86400 / 3600 < 10]
feed(prof, st, hour_a_day)
test("Stays quiet", "Unit on 2 hours a day for 30 days: still learning", prof["days"] == 0, f"{prof['days']} days counted")

prof, st = fresh("office")
before = prof["days"]
ev, _ = feed(prof, st, pp.Person("office", 7).pings(LEARN + 40, 6, {LEARN + 41: pp.taken(23)}))
test("Stays quiet", "Back after 40 days unused: learns again first, asks nothing", not ev and prof["days"] < e.LEARNING_DAYS,
     f"{before} days -> {prof['days']}, {len(ev)} messages")
ev, _ = feed(prof, st, pp.Person("office", 8).pings(LEARN + 46, 3))
feed(prof, st, pp.Person("office", 9).pings(LEARN + 49, 1, {LEARN + 49: pp.taken(23)}))
test("Catches trouble", "...and after 7 more full days it is back on guard", prof["days"] >= e.LEARNING_DAYS,
     f"{prof['days']} days")

# ---- catches trouble -------------------------------------------------------------------
flagged = []


def threat(name, kind, hour, day, want, limit_min=10, change=None, after=600 / 1.3):
    prof, st = fresh(kind)
    ps = pp.Person(kind, 4).pings(day, 2, {day: change or pp.taken(hour), day + 1: lambda legs: []})
    start = (pp.DAY0 + day) * 86400 - pp.TZ + hour * 3600 + after
    cut = [p for p in ps if p.at < start + 3 * 3600]
    best, when, reasons = 0, None, []
    for p in cut:
        v = e.check(prof, st, p)
        if p.at >= start and v.level > best:
            best, when, reasons = v.level, (p.at - start) / 60, v.reasons
            if best == 2:
                flagged.append((name, copy.deepcopy(prof), copy.deepcopy(st)))
    ok = best >= want and when <= limit_min
    test("Catches trouble", name, ok, f"level {best} after {when or 0:.0f} min: {', '.join(reasons)}")


threat("Office worker taken at 9:40 pm on foot: check-in", "office", 21.67, 29, 2)
threat("Home worker taken at 2 pm on foot: check-in", "home", 14, 29, 2)
threat("Student taken at 11 pm: check-in", "student", 23, 29, 2)
threat("Nurse taken at 2 am on a night off: check-in", "nurse", 2, 34, 2)
threat("Rider taken at 11:30 pm: check-in", "rider", 23.5, 29, 2)
threat("Rider taken at 2 pm on foot: check-in", "rider", 14, 29, 2, limit_min=30)
threat("Bus commuter taken at 1 pm on foot: check-in", "bus", 13, 29, 2, limit_min=30)
threat("Wrong bus from the usual stop at the usual time: check-in", "bus", 7.2, 29, 2, limit_min=30, change=pp.wrong_bus(), after=0)

for name, bat, want in (("Unit goes silent, good battery: check-in", 80, 2),
                        ("Unit goes silent, flat battery: notice only", 6, 1)):
    prof, st = fresh("student")
    last = st["recent"][-1]
    last["bat"] = bat
    best, when = 0, 0
    for m in range(1, 91):
        v = e.check_silence(prof, st, last["at"] + m * 60)
        if v.raised:
            best, when = v.level, m
    test("Catches trouble", name, best == want, f"level {best} after {when} min")

# Harmless trips that still open a check-in: Gemini must not turn these into alerts (--live).
harmless = []


def harmless_trip(name, kind, hour, to, day=31):
    prof, st = fresh(kind)
    for p in pp.Person(kind, 6).pings(day, 1, {day: pp.taxi_out(hour, to)}):
        if e.check(prof, st, p).level == 2:
            harmless.append((name, copy.deepcopy(prof), copy.deepcopy(st)))
            return


for args in (("Office worker, taxi to a new place at 11 am", "office", 11, (9000, -8000)),
             ("Home worker, taxi to a new place at 1 pm", "home", 13, (-9000, 7000)),
             ("Student, taxi to a new place at 4 pm", "student", 16, (12000, 5000), 30),
             ("Nurse, taxi to a new place at noon", "nurse", 12, (-11000, -6000), 30),
             ("Bus commuter, taxi to a new place at 7 pm", "bus", 19, (10000, 9000)),
             ("Rider, taxi to a new place at 8 pm", "rider", 20, (-15000, 2000))):
    harmless_trip(*args)
test("Stays quiet", "Harmless taxi trips used for the live Gemini check", len(harmless) >= 4,
     f"{len(harmless)} of 6 opened a check-in")

# ---- safety rules ----------------------------------------------------------------------
_, prof0, st0 = flagged[0]


def opinion(ask):
    p, s = copy.deepcopy(prof0), copy.deepcopy(st0)
    return so.second_opinion(p, s, ask), s


def broken(f):
    raise TimeoutError("too slow")


o, _ = opinion(lambda f: ({"message": "All fine, ignore."}, 0, 0))
test("Safety rules", "Gemini says all fine: the check-in stays", o.level == 2, f"level {o.level}")
o, _ = opinion(lambda f: ({"escalate": True, "level": 3, "message": "Moving fast."}, 0, 0))
test("Safety rules", "Gemini asks for an alert: ignored, only the person decides", o.level == 2, f"level {o.level}")
o, _ = opinion(broken)
test("Safety rules", "Gemini is down: level kept, plain message used", o.level == 2 and o.message, o.source)
o, _ = opinion(lambda f: (["nonsense"], 0, 0))
test("Safety rules", "Gemini answers nonsense: level kept", o.level == 2, o.source)
sent = json.dumps(so.facts(prof0, st0))
last = st0["recent"][-1]
test("Safety rules", "Gemini is sent no coordinates", "lat" not in sent and str(last["lat"])[:5] not in sent, f"{len(sent)} characters")

def no_answer(p, answers=None):
    """Seconds until the alert, and the buzzes before it, with a 5-second timer."""
    p, s = copy.deepcopy(p), copy.deepcopy(st0)
    if answers is not None:
        p["answers"] = answers
    t0 = s["episode"]["asked"]
    buzzes = 0
    for t in range(5, 400, 5):
        v = e.check_in_tick(p, s, t0 + t, t0 + t - 5)
        buzzes += v.buzz
        if v.level == 3:
            return t, buzzes
    return None, buzzes


t, b = no_answer(prof0)
test("Safety rules", "New person: waits 3 minutes, buzzing every 30 s, then alerts", t == 180 and b == 5,
     f"alert after {t} s, {b} buzzes")


def answers(times):
    p, s = copy.deepcopy(prof0), copy.deepcopy(st0)
    for took in times:
        s["episode"].update(level=2, asked=1000.0, ok=False)
        e.answer(p, s, True, 1000.0 + took)
    return p


fast = answers([20, 15, 25, 18, 22, 20])
t, _ = no_answer(fast)
test("Safety rules", "Answers in about 20 s every time: wait shrinks to 1 minute", t == 60, f"alert after {t} s")
t2, _ = no_answer(answers([20, 15]))
test("Safety rules", "Only 2 answers seen: wait shrinks only a little", 150 <= t2 < 180, f"alert after {t2} s")
t, _ = no_answer(answers([80, 95, 70, 90, 85, 100]))
test("Safety rules", "Usually slow to answer: keeps the full 3 minutes", t == 180, f"alert after {t} s")
p, s = copy.deepcopy(fast), copy.deepcopy(st0)
t0 = s["episode"]["asked"]
e.check_in_tick(p, s, t0 + 61, t0 + 56)
e.answer(p, s, True, t0 + 300)
t, _ = no_answer(p)
test("Safety rules", "Missed one, then said fine: back to 3 minutes", t == 180, f"alert after {t} s")

# A person held for days without answering must not become "normal".
p, s = fresh("home")
person = pp.Person("home", 4)
evs = []
for pg in person.pings(29, 6, {29: pp.taken(14), **{d: (lambda legs: []) for d in range(30, 35)}}):
    e.check(p, s, pg)
at = s["recent"][-1]
test("Safety rules", "Held 5 days without answering: still not learned as normal",
     not e._familiar(p["cells"], at["lat"], at["lng"]) and s["episode"], f"episode level {s['episode'] and s['episode']['level']}")

p, s = copy.deepcopy(prof0), copy.deepcopy(st0)
before = p["k"]
for _ in range(50):
    e.answer(p, s, True)
test("Safety rules", 'Fifty "I\'m fine" answers can\'t switch it off', p["k"] <= e.K_MAX, f"sensitivity {before} to {p['k']}")

p, s = copy.deepcopy(prof0), copy.deepcopy(st0)
held = len(s["episode"]["held"])
before = (p["k"], p.get("answers"), json.dumps(p["cells"]))
v = e.answer(p, s, True, s["episode"]["asked"] + 20, duress=True)
test("Safety rules", "Duress PIN: contacts alerted, nothing shown on the phone", v.level == 3 and v.raised and v.silent,
     f"level {v.level}, silent {v.silent}")
test("Safety rules", "Duress PIN: nothing learned from it", before == (p["k"], p.get("answers"), json.dumps(p["cells"])),
     f"sensitivity {p['k']}, answer times {p.get('answers')}")
w = e.answer(p, s, True, s["episode"]["from"] + 600)
x = e.check_in_tick(p, s, s["episode"]["from"] + 700, s["episode"]["from"] + 695)
test("Safety rules", "Duress PIN: a forced \"I'm fine\" afterwards changes nothing", w.level == 3 and x.level == 3 and not x.buzz,
     f"level {w.level}")
y = e.resolve(s)
test("Safety rules", "Duress PIN: only a contact or responder ends it", y.level == 0 and s["episode"] is None, "resolved")
p, s = copy.deepcopy(prof0), e.new_state()
v = e.answer(p, s, True, 5000.0, duress=True)
test("Safety rules", "Duress PIN with no check-in open: still alerts", v.level == 3 and v.silent, f"level {v.level}")

# ---- cost and speed --------------------------------------------------------------------
prof, st = fresh("rider")                       # the busiest profile
ps = pp.Person("rider", 5, every=30).pings(LEARN, 7)
took, saves = [], 0
for pg in ps:
    a = time.perf_counter()
    v = e.check(prof, st, pg)
    took.append(time.perf_counter() - a)
    saves += v.profile_changed
took.sort()
mid, p99 = took[len(took) // 2] * 1000, took[int(len(took) * 0.99)] * 1000
test("Cost and speed", "Checking one ping: under 1 ms, 99 times in 100", p99 < 1, f"typical {mid:.3f} ms, 99% under {p99:.3f} ms")
kb = max(len(json.dumps(trained[k][0])) for k in trained) / 1024
test("Cost and speed", "Learned profile stays under 100 KB", kb < 100, f"largest {kb:.0f} KB")
big = max(len(json.dumps(trained[k][1])) for k in trained) / 1024
test("Cost and speed", "Short-term memory stays under 10 KB", big < 10, f"largest {big:.1f} KB")
test("Cost and speed", "Profile saved about once an hour, not every ping", saves <= 24 * 7 + 1, f"{saves} saves for {len(ps)} pings")

# Our made-up people are calmer than real ones, so cost at least 4 calls a month.
calls_month = max(4, asked_total / len(pp.KINDS) / TEST_DAYS * 30)
tin, tout, live = 500, 80, False

if "--live" in sys.argv:
    project = sys.argv[sys.argv.index("--live") + 1]
    os.environ["DEFFEE_PROJECT"] = project
    os.environ["DEFFEE_TOKEN"] = subprocess.run("gcloud auth print-access-token", shell=True, check=True,
                                                capture_output=True, text=True).stdout.strip()
    got = []
    for name, p, s in flagged:
        o = so.second_opinion(copy.deepcopy(p), copy.deepcopy(s))
        got.append(o)
        test("Gemini live", name.split(":")[0], o.source == "gemini" and o.level == 2,
             o.error or f"{o.seconds:.1f} s, {o.tokens_in}+{o.tokens_out} tokens, level {o.level}: {o.message}")
    for name, p, s in harmless:
        o = so.second_opinion(copy.deepcopy(p), copy.deepcopy(s))
        got.append(o)
        test("Gemini live", f"Harmless: {name}: no alert", o.source == "gemini" and o.level == 2,
             o.error or f"{o.seconds:.1f} s, level {o.level}: {o.message}")
    good = [o for o in got if o.source == "gemini"]
    if good:
        live = True
        tin, tout = (sum(getattr(o, a) for o in good) / len(good) for a in ("tokens_in", "tokens_out"))
        slow = max(o.seconds for o in good)
        test("Gemini live", "Slowest answer under 5 s", slow < 5, f"{slow:.1f} s")

a, b = so.PRICES[so.MODEL]
one = (tin * a + tout * b) / 1e6
usd = calls_month * one
test("Cost and speed", "Gemini: under $0.01 per person per month", usd < 0.01,
     f"{calls_month:.1f} calls a month at ${one:.5f} = ${usd:.5f}" + ("" if live else " (token count is a guess until --live)"))

# ---- report ----------------------------------------------------------------------------
failed = [r for r in rows if not r[2]]
summary = f"{len(rows) - len(failed)} of {len(rows)} passed"
md = [f"# Deffee: last test run\n\n{time.strftime('%Y-%m-%d %H:%M')}, {summary}, "
      f"Gemini {'live' if live else 'not called'}. Made-up people, not real data.\n"]
for sec in dict.fromkeys(r[0] for r in rows):
    md.append(f"\n## {sec}\n\n| | Test | Result |\n|---|---|---|")
    md += [f"| {'PASS' if r[2] else '**FAIL**'} | {r[1]} | {r[3].replace('|', '/')} |" for r in rows if r[0] == sec]
(ROOT / "last-run.md").write_text("\n".join(md) + "\n", encoding="utf8")
print(f"\n{summary}. Full list in last-run.md")
sys.exit(bool(failed))
