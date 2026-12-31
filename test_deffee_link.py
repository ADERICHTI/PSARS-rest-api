"""Deffee inside PSARS: python test_deffee_link.py  (no Firestore, no network)."""

import copy
import filecmp
import math
import unittest
from pathlib import Path

import deffee_link as dl
from deffee import engine as e

DAY = 86400
LAT, LNG = 7.39, 3.90
M = 1 / 111_195


def gemini(f):
    return {"message": "At 23:10 they went from walking to vehicle speed."}, 0, 0


def at(x, y):
    return LAT + y * M, LNG + x * M / math.cos(math.radians(LAT))


def day_pings(d, legs):
    """One day of 60 s pings. legs: (start hour, from (x, y), to (x, y), speed m/s)."""
    out, pos = [], (0, 0)
    for i in range(0, DAY, 60):
        h = i / 3600
        for s, a, b, v in legs:
            if h >= s:
                f = min(1, (h - s) * 3600 * v / max(math.dist(a, b), 1))
                pos = (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
        out.append(e.Ping(d * DAY - 3600 + i, *at(*pos), None, 80))
    return out


ROUTINE = [(10, (0, 0), (1500, 0), 1.3), (11, (1500, 0), (0, 0), 1.3)]   # walks to the market and back
TAKEN = [(23, (0, 0), (600, 0), 1.3), (23 + 600 / 1.3 / 3600, (600, 0), (-14000, 11000), 17)]


def trained():
    rec, dev = dl.new_record(), {"owner_user_id": "u1"}
    dl.change_settings(rec, dev, 1.0, learning=True)
    for d in range(20600, 20628):
        for p in day_pings(d, ROUTINE):
            dl.on_ping(rec, dev, p, gemini)
    return rec


BASE = trained()


def run(rec, pings, device=None):
    """All actions, in order, with the device doc kept up to date as main.py would."""
    device = {"deffee_settings": dl._shown(rec), **(device if device is not None else {"owner_user_id": "u1"})}
    out = []
    for p in pings:
        acts = dl.on_ping(rec, device, p, gemini)
        if acts.device or acts.push_owner:
            device.update(acts.device)
            out.append((p.at, acts))
    return out, device


class Link(unittest.TestCase):
    def setUp(self):
        self.rec = copy.deepcopy(BASE)
        night = day_pings(20629, TAKEN)
        self.start = night[0].at + 23 * 3600
        self.pings = [p for p in night if p.at < self.start + 3600]

    def until_check_in(self):
        device = {"owner_user_id": "u1"}
        for p in self.pings:
            if p.at > self.start + 900:
                break
            acts = dl.on_ping(self.rec, device, p, gemini)
            device.update(acts.device)
            if acts.device.get("check_in", {}).get("active"):
                return acts, device
        self.fail("no check-in within 15 minutes of being taken")

    def test_ordinary_day_is_quiet(self):
        events, _ = run(self.rec, day_pings(20629, ROUTINE))
        self.assertEqual(events, [])

    def test_taken_at_night_asks_the_owner(self):
        acts, _ = self.until_check_in()
        self.assertEqual(acts.push_owner["title"], "Are you okay?")
        self.assertEqual(acts.device["check_in"]["wait_s"], 180)
        self.assertIn("vehicle speed", self.rec["message"])

    def test_no_answer_alerts_contacts_through_the_panic_path(self):
        acts, device = self.until_check_in()
        asked = acts.device["check_in"]["asked_at"]
        alert = dl.tick(self.rec, device, asked + 179, gemini)
        self.assertNotIn("deffee_panic", alert.device)
        alert = dl.tick(self.rec, device, asked + 181, gemini)
        p = alert.device["deffee_panic"]
        self.assertTrue(p["active"])
        self.assertFalse(p["silent"])
        self.assertIn("no_answer", p["reasons"])
        self.assertIn("vehicle speed", p["message"])

    def test_safe_pin_ends_it_duress_pin_alerts_silently(self):
        dl.set_pins(self.rec, "2468", "1357")
        acts, _ = self.until_check_in()
        asked = acts.device["check_in"]["asked_at"]
        twin = copy.deepcopy(self.rec)
        r1, a1 = dl.answer(self.rec, asked + 20, "fine", "2468")
        r2, a2 = dl.answer(twin, asked + 20, "fine", "1357")
        self.assertEqual(r1, r2, "the phone must not be able to tell them apart")
        self.assertEqual(a1.device, {"check_in": {"active": False}})
        self.assertTrue(a2.device["deffee_panic"]["silent"])
        self.assertIn("duress", a2.device["deffee_panic"]["reasons"])

    def test_fine_needs_the_pin_and_guessing_counts_as_danger(self):
        dl.set_pins(self.rec, "2468", "1357")
        acts, _ = self.until_check_in()
        asked = acts.device["check_in"]["asked_at"]
        self.assertEqual(dl.answer(self.rec, asked + 5, "fine", "9999")[0], "wrong_pin")
        self.assertEqual(dl.answer(self.rec, asked + 9, "fine", "0000")[0], "wrong_pin")
        result, acts = dl.answer(self.rec, asked + 12, "fine", "1111")
        self.assertEqual(result, "ok")
        self.assertTrue(acts.device["deffee_panic"]["silent"])

    def test_help_alerts_at_once(self):
        acts, _ = self.until_check_in()
        _, acts = dl.answer(self.rec, acts.device["check_in"]["asked_at"] + 5, "help")
        self.assertIn("asked_for_help", acts.device["deffee_panic"]["reasons"])

    def test_contact_resolving_ends_the_episode(self):
        acts, device = self.until_check_in()
        _, acts = dl.answer(self.rec, acts.device["check_in"]["asked_at"] + 5, "help")
        device.update(acts.device)
        device["deffee_panic"] = {**device["deffee_panic"], "active": False}   # resolvePanic
        dl.tick(self.rec, device, acts.device["deffee_panic"]["started_at"] + 60, gemini)
        self.assertIsNone(self.rec["state"]["episode"])

    def test_nothing_runs_during_a_panic_or_when_learning_is_off(self):
        events, _ = run(self.rec, self.pings, {"owner_user_id": "u1", "device_panic": {"active": True}})
        self.assertEqual(events, [])
        rec = copy.deepcopy(BASE)
        rec["settings"]["off"] = True
        events, _ = run(rec, self.pings)
        self.assertEqual(events, [])

    def test_pins_are_checked(self):
        for safe, duress in (("12", "3456"), ("1234", "1234"), ("12ab", "3456")):
            with self.assertRaises(ValueError):
                dl.set_pins(self.rec, safe, duress)
        dl.set_pins(self.rec, "2468", "1357")
        self.assertNotIn("2468", str(self.rec["settings"]))

    def test_settings_need_the_safe_pin(self):
        dev = {"owner_user_id": "u1"}
        change = lambda **k: dl.change_settings(self.rec, dev, 1.0, **k)[0]
        self.assertEqual(change(safe_pin="2468", duress_pin="1357"), "changed")   # first time: no PIN yet
        old = self.rec["settings"]["safe"]
        self.assertEqual(change(learning=False), "pin_needed")
        self.assertEqual(change(safe_pin="1111", duress_pin="2222"), "pin_needed")
        self.assertEqual(change(learning=False, pin="0000"), "wrong_pin")
        self.assertEqual(self.rec["settings"]["safe"], old)
        self.assertGreater(self.rec["profile"]["days"], 0)
        self.assertEqual(change(safe_pin="8642", duress_pin="7531", pin="2468"), "changed")
        self.assertEqual(change(learning=False, pin="8642"), "changed")
        self.assertTrue(self.rec["settings"]["off"])
        self.assertEqual(self.rec["profile"]["days"], 0)

    def test_switching_off_in_a_check_in_cannot_hide_it(self):
        plain = copy.deepcopy(self.rec)
        dl.set_pins(self.rec, "2468", "1357")
        acts, device = self.until_check_in()
        now = acts.device["check_in"]["asked_at"] + 10
        result, acts = dl.change_settings(self.rec, device, now, learning=False, pin="1357")
        self.assertEqual(result, "ok")
        self.assertTrue(acts.device["deffee_panic"]["silent"])
        self.assertIn("forcing them", acts.device["deffee_panic"]["message"])
        self.assertFalse(self.rec["settings"]["off"])
        device.update(acts.device)
        result, acts = dl.change_settings(self.rec, device, now + 60, learning=False, pin="2468")
        self.assertEqual((result, self.rec["settings"]["off"]), ("ok", False))   # forced again: nothing changes
        device["deffee_panic"] = {**device["deffee_panic"], "active": False}      # a contact resolved it
        self.assertEqual(dl.change_settings(self.rec, device, now + 900, learning=False, pin="2468")[0], "changed")

        self.rec = plain                                                          # and with no PINs set
        _, device = self.until_check_in()
        self.assertEqual(dl.change_settings(self.rec, device, now, learning=False)[0], "busy")
        self.assertEqual(dl.change_settings(self.rec, device, now, safe_pin="1111", duress_pin="2222")[0], "busy")

    def test_duress_pin_works_before_the_first_ping(self):
        rec = dl.new_record()
        dl.set_pins(rec, "2468", "1357")
        _, acts = dl.change_settings(rec, {}, 1.0, learning=False, pin="1357")
        self.assertTrue(acts.device["deffee_panic"]["silent"])

    def test_guessing_a_pin_in_settings_counts_as_danger(self):
        dl.set_pins(self.rec, "2468", "1357")
        dev = {"owner_user_id": "u1"}
        r = [dl.change_settings(self.rec, dev, 1.0, learning=False, pin=p) for p in ("0000", "1111", "2222")]
        self.assertEqual([x[0] for x in r], ["wrong_pin", "wrong_pin", "ok"])
        self.assertTrue(r[2][1].device["deffee_panic"]["silent"])

    def test_fine_without_the_pin_is_not_a_wrong_try(self):
        dl.set_pins(self.rec, "2468", "1357")
        acts, _ = self.until_check_in()
        self.assertTrue(acts.device["check_in"]["pin"])
        now = acts.device["check_in"]["asked_at"] + 10
        for _ in range(5):
            self.assertEqual(dl.answer(self.rec, now, "fine")[0], "pin_needed")
        result, acts = dl.answer(self.rec, now, "fine", "2468")
        self.assertEqual((result, acts.device["check_in"]), ("ok", {"active": False}))
        self.assertNotIn("deffee_panic", acts.device)

    def test_a_late_fine_ends_the_alert(self):
        acts, device = self.until_check_in()
        self.assertFalse(acts.device["check_in"]["pin"])
        now = acts.device["check_in"]["asked_at"] + 20
        _, acts = dl.answer(self.rec, now, "help")
        self.assertTrue(acts.device["deffee_panic"]["active"])
        _, acts = dl.answer(self.rec, now + 60, "fine")
        self.assertEqual(acts.device["deffee_panic"], {"active": False})

    def panicking(self):
        return {"owner_user_id": "u", "owner_name": "Ada", "app_panic": {"active": True},
                "device_panic": {"active": True, "press_id": 7}}

    def test_cancel_without_pins(self):
        result, acts = dl.cancel_panic(self.rec, self.panicking(), 1000)
        self.assertEqual(result, "ok")
        self.assertFalse(acts.device["app_panic"]["active"])
        self.assertFalse(acts.device["device_panic"]["active"])
        self.assertEqual(acts.device["stand_down"]["press_id"], 7)
        self.assertNotIn("deffee_panic", acts.device)

    def test_cancel_needs_the_pin(self):
        dl.set_pins(self.rec, "2468", "1357")
        for pin, want in ((None, "pin_needed"), ("0000", "wrong_pin")):
            result, acts = dl.cancel_panic(self.rec, self.panicking(), 1000, pin)
            self.assertEqual((result, acts.device), (want, {}))
        result, acts = dl.cancel_panic(self.rec, self.panicking(), 1000, "2468")
        self.assertEqual(result, "ok")
        self.assertNotIn("deffee_panic", acts.device)

    def test_duress_cancel_looks_ended_but_alerts_silently(self):
        dl.set_pins(self.rec, "2468", "1357")
        device = self.panicking()
        result, acts = dl.cancel_panic(self.rec, device, 1000, "1357")
        self.assertEqual(result, "ok")
        self.assertFalse(acts.device["app_panic"]["active"])
        self.assertFalse(acts.device["device_panic"]["active"])
        self.assertTrue(acts.device["deffee_panic"]["active"] and acts.device["deffee_panic"]["silent"])
        # Whatever is typed next, the phone keeps saying it worked and the alert stays.
        device.update(acts.device, app_panic={"active": True})
        for pin in ("2468", "0000", "1111"):
            result, acts = dl.cancel_panic(self.rec, device, 1010, pin)
            self.assertEqual(result, "ok")
            self.assertTrue(acts.device.get("deffee_panic", {"active": True})["active"])
        # Until a contact ends it; then the safe PIN is needed again.
        device["deffee_panic"]["active"] = False
        self.assertEqual(dl.cancel_panic(self.rec, device, 1020, "0000")[0], "wrong_pin")

    def test_forced_settings_are_shown_then_put_back(self):
        dl.set_pins(self.rec, "2468", "1357")
        device = {"owner_user_id": "u"}
        result, forced = dl.change_settings(self.rec, device, 1000, learning=False, pin="1357")
        shown = forced.device["deffee_settings"]
        self.assertEqual((result, shown["pins"], shown["learning"], shown["days"]), ("ok", True, False, 0))
        self.assertFalse(self.rec["settings"]["off"])
        self.assertEqual(dl.change_settings(self.rec, device | forced.device, 1001, safe_pin="1111",
                                            duress_pin="2222", pin="9999")[0], "ok")
        device["deffee_panic"] = {"active": False}
        acts = dl.Actions()
        dl._resolved(self.rec, device, acts)
        shown = acts.device["deffee_settings"]
        self.assertEqual((shown["pins"], shown["learning"], shown["days"]), (True, True, 14))

    def test_off_until_the_owner_agrees(self):
        rec, dev = dl.new_record(), {"owner_user_id": "u1"}
        self.assertEqual(dl.on_ping(rec, dev, self.pings[0], gemini).device, {})
        self.assertEqual(rec["state"]["recent"], [])
        _, acts = dl.change_settings(rec, dev, 5.0, learning=True)
        self.assertTrue(acts.device["deffee_settings"]["learning"])
        self.assertEqual(rec["settings"]["agreed_at"], 5.0)

    def test_learning_days_are_published_once_a_day(self):
        rec, dev = dl.new_record(), {"owner_user_id": "u1"}
        dev.update(dl.change_settings(rec, dev, 1.0, learning=True)[1].device)
        days = []
        for d in range(20600, 20604):
            for p in day_pings(d, ROUTINE):
                acts = dl.on_ping(rec, dev, p, gemini)
                dev.update(acts.device)
                days += [acts.device["deffee_settings"]["days"]] if acts.device else []
        self.assertEqual(days, [1, 2, 3])

    def test_forced_off_then_on_looks_like_a_fresh_start(self):
        dl.set_pins(self.rec, "2468", "1357")
        dev = {"owner_user_id": "u"}
        dev.update(dl.change_settings(self.rec, dev, 1000, learning=False, pin="1357")[1].device)
        self.assertNotIn("deffee_settings", dl.on_ping(self.rec, dev, self.pings[0], gemini).device)
        shown = dl.change_settings(self.rec, dev, 1001, learning=True)[1].device["deffee_settings"]
        self.assertEqual((shown["learning"], shown["days"], self.rec["profile"]["days"] >= 14), (True, 0, True))

    def test_forgotten_pin_waits_a_day(self):
        dl.set_pins(self.rec, "2468", "1357")
        dev, day = {"owner_user_id": "u"}, 86400
        new = dict(safe_pin="1111", duress_pin="2222")
        result, acts = dl.reset_pins(self.rec, dev, 1000)
        self.assertEqual((result, acts.device["pin_reset_at"]), ("changed", 1000))
        self.assertEqual(acts.device["deffee_settings"]["reset"], {"from": 1000 + day, "until": 1000 + 4 * day})
        self.assertNotIn("pin_reset_at", dl.reset_pins(self.rec, dev, 2000)[1].device)     # asked twice: told once
        self.assertEqual(dl.change_settings(self.rec, dev, 999 + day, **new)[0], "pin_needed")
        late = copy.deepcopy(self.rec)
        self.assertEqual(dl.change_settings(late, dev, 1000 + 4 * day, **new)[0], "pin_needed")
        self.assertEqual(dl.change_settings(self.rec, dev, 1000 + day, learning=False)[0], "pin_needed")
        self.assertEqual(dl.change_settings(copy.deepcopy(self.rec), self.panicking(), 1000 + day, **new)[0], "busy")
        result, acts = dl.change_settings(self.rec, dev, 1000 + day, **new)
        self.assertEqual((result, acts.device["deffee_settings"]["reset"]), ("changed", None))
        self.assertEqual(dl.change_settings(self.rec, dev, 1001 + day, **new)[0], "pin_needed")   # used once
        self.assertEqual(dl.allow_release(self.rec, dev, 1002 + day, "1111")[0], "changed")

    def test_reset_can_be_cancelled_and_waits_for_an_emergency(self):
        dl.set_pins(self.rec, "2468", "1357")
        self.assertEqual(dl.reset_pins(self.rec, self.panicking(), 1000)[0], "busy")
        dl.reset_pins(self.rec, {}, 1000)
        self.assertIsNone(dl.reset_pins(self.rec, {}, 1001, cancel=True)[1].device["deffee_settings"]["reset"])
        self.assertEqual(dl.change_settings(self.rec, {}, 90000, safe_pin="1111", duress_pin="2222")[0], "pin_needed")

    def test_forced_reset_is_only_shown(self):
        dl.set_pins(self.rec, "2468", "1357")
        dev = {"owner_user_id": "u"}
        dev.update(dl.change_settings(self.rec, dev, 1000, learning=False, pin="1357")[1].device)
        result, acts = dl.reset_pins(self.rec, dev, 1001)
        self.assertEqual((result, acts.device["deffee_settings"]["reset"]["from"]), ("ok", 87401))
        self.assertNotIn("pin_reset_at", acts.device)
        dev.update(acts.device)
        old = self.rec["settings"]["safe"]
        self.assertEqual(dl.change_settings(self.rec, dev, 90000, safe_pin="1111", duress_pin="2222")[0], "ok")
        self.assertEqual((self.rec["settings"]["safe"], self.rec["settings"].get("reset")), (old, None))

    def test_removing_the_unit_needs_the_safe_pin(self):
        dev = {"owner_user_id": "u"}
        self.assertEqual(dl.allow_release(self.rec, dev, 1000)[0], "changed")
        dl.set_pins(self.rec, "2468", "1357")
        self.assertEqual([dl.allow_release(self.rec, d, 1000, p)[0] for d, p in
                          ((dev, None), (dev, "0000"), (self.panicking(), "2468"), (dev, "2468"))],
                         ["pin_needed", "wrong_pin", "busy", "changed"])
        result, acts = dl.allow_release(self.rec, dev, 1000, "1357")
        self.assertEqual((result, acts.device["deffee_panic"]["silent"]), ("ok", True))
        dev.update(acts.device)
        self.assertEqual(dl.allow_release(self.rec, dev, 1001, "2468")[0], "ok")      # still being forced

    def test_first_pins_wait_until_a_panic_is_over(self):
        self.assertEqual(dl.change_settings(self.rec, self.panicking(), 1000, safe_pin="1111", duress_pin="2222")[0], "busy")
        result, acts = dl.change_settings(self.rec, {}, 1000, safe_pin="1111", duress_pin="2222")
        self.assertEqual((result, acts.device["deffee_settings"]), ("changed", dl._shown(self.rec)))
        self.assertTrue(acts.device["deffee_settings"]["pins"])

    def test_saved_record_round_trips(self):
        class Doc:
            def __init__(self, store, key):
                self.store, self.key = store, key

            def get(self, transaction=None):
                d = self.store.get(self.key)
                return type("Snap", (), {"exists": d is not None, "to_dict": lambda s: dict(d)})()

        class Tx:
            def set(self, ref, data):
                ref.store[ref.key] = data

        class Db:
            def __init__(self):
                self.store = {}

            def collection(self, _):
                return self

            def document(self, key):
                return Doc(self.store, key) if key in ("state", "profile") else self

        db = Db()
        rec, s, p = dl.load(db, "dev1")
        rec.update(copy.deepcopy(BASE))
        dl.save(Tx(), "dev1", rec, s, p, dl.Actions())
        dl._profiles.clear()
        again, _, _ = dl.load(db, "dev1")
        again.pop("_version")
        self.assertEqual(again, BASE)
        self.assertLess(len(db.store["profile"]["data"]), 100_000)

    def test_vendored_deffee_matches_the_source(self):
        src = Path(__file__).parent.parent / "deffee" / "deffee"
        if not src.exists():
            self.skipTest("../deffee not here")
        for name in ("__init__.py", "engine.py", "second_opinion.py"):
            self.assertTrue(filecmp.cmp(src / name, Path(__file__).parent / "deffee" / name, shallow=False),
                            f"deffee/{name} differs from ../deffee: copy it again")


if __name__ == "__main__":
    unittest.main(verbosity=1)
