"""Checks for panic_logic.py. Run: python test_panic_logic.py"""

from datetime import datetime, timedelta, timezone

from panic_logic import (
    Ping,
    alert_status,
    failed_auth_update,
    implausible_jump,
    next_panic_state,
    too_soon,
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def ping(panic=False, cancel=False, press_id=None):
    return Ping(panic=panic, cancel=cancel, press_id=press_id)


def test_press_starts_panic():
    o = next_panic_state({}, ping(panic=True, press_id=1))
    assert o.active and o.started and o.press_id == 1 and o.command is None


def test_repeat_pings_keep_panic_without_restarting():
    dev = {"device_panic": {"active": True, "press_id": 1}}
    o = next_panic_state(dev, ping(panic=True, press_id=1))
    assert o.active and not o.started


def test_plain_false_never_ends_panic():
    # e.g. the unit rebooted and lost its latch
    dev = {"device_panic": {"active": True, "press_id": 1}}
    o = next_panic_state(dev, ping(panic=False))
    assert o.active and not o.ended and o.warnings


def test_cancel_ends_panic():
    dev = {"device_panic": {"active": True, "press_id": 1}}
    o = next_panic_state(dev, ping(cancel=True))
    assert not o.active and o.ended


def test_cancel_when_idle_is_harmless():
    o = next_panic_state({}, ping(cancel=True))
    assert not o.active and not o.ended


def test_stuck_unit_after_resolve_is_held():
    dev = {"device_panic": {"active": False, "press_id": 3}, "stand_down": {"press_id": 3}}
    o = next_panic_state(dev, ping(panic=True, press_id=3))
    assert not o.active and o.ignored_stuck and o.command == "stand_down"


def test_new_press_after_resolve_starts_new_panic():
    dev = {"device_panic": {"active": False, "press_id": 3}, "stand_down": {"press_id": 3}}
    o = next_panic_state(dev, ping(panic=True, press_id=4))
    assert o.active and o.started and o.clear_stand_down and o.press_id == 4


def test_unit_without_press_id_is_held_until_it_lets_go():
    dev = {"device_panic": {"active": False}, "stand_down": {"press_id": None}}
    assert next_panic_state(dev, ping(panic=True)).command == "stand_down"
    released = next_panic_state(dev, ping(panic=False))
    assert released.clear_stand_down and not released.active


def test_cancel_clears_stand_down():
    dev = {"stand_down": {"press_id": 2}}
    o = next_panic_state(dev, ping(cancel=True))
    assert o.clear_stand_down and not o.active


def test_alert_status():
    assert alert_status({}, False) == "none"
    assert alert_status({}, True) == "active"
    assert alert_status({"alert_acks": {"u1": {"name": "Ada"}}}, True) == "acknowledged"


def test_rate_limit():
    assert too_soon(NOW - timedelta(seconds=1), NOW)
    assert not too_soon(NOW - timedelta(seconds=10), NOW)
    assert not too_soon(None, NOW)


def test_implausible_jump():
    prev = {"latitude": 7.3775, "longitude": 3.947}
    # Ibadan to Lagos (~110 km) in 30 s
    assert implausible_jump(prev, NOW - timedelta(seconds=30), 6.5244, 3.3792, NOW)
    # 300 m in 30 s is a car
    assert implausible_jump(prev, NOW - timedelta(seconds=30), 7.3802, 3.947, NOW) is None
    # no fix on one side
    assert implausible_jump({"latitude": 0, "longitude": 0}, NOW - timedelta(seconds=5), 7.0, 3.0, NOW) is None


def test_failed_auth_flags_on_fifth_attempt_in_window():
    secret = {}
    flags = []
    for i in range(6):
        update, flag = failed_auth_update(secret, NOW + timedelta(minutes=i))
        secret.update(update)
        flags.append(flag)
    assert flags == [False, False, False, False, True, False]
    # window expired: counting restarts
    update, flag = failed_auth_update(secret, NOW + timedelta(hours=1))
    assert update["failed_auth_count"] == 1 and not flag


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"{len(tests)} checks passed")
