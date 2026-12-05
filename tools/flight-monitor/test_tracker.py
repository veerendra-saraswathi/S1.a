"""When an alert opens and closes: two failing checks to open, three clear ones to close.

make test-monitor
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from rules import Alert
from tracker import Close, Open, Tracker

T0 = datetime(2026, 12, 15, 4, 42, tzinfo=UTC)
HERE = (78.3489, 17.4401)


def tick(n: int) -> datetime:
    return T0 + timedelta(seconds=5 * n)


def high(m: float = 95.0) -> Alert:
    return Alert(
        "DRN-2",
        "ABOVE_CEILING",
        "BREACH",
        f"{m:g} m above take-off, ceiling 90 m",
        "FLT-2",
        m,
    )


NO_FLIGHT = Alert(
    "DRN-1", "NO_FLIGHT", "BREACH", "Flying with no flight planned for now"
)


def take(tracker: Tracker, actions: list[Open | Close]) -> list[Open | Close]:
    for action in actions:
        tracker.recorded(action)
    return actions


def test_one_failing_check_is_not_an_alert() -> None:
    t = Tracker()
    assert t.check([(high(), HERE)], tick(0)) == []
    assert t.check([], tick(1)) == []
    assert t.check([(high(), HERE)], tick(2)) == []  # the count starts again


def test_it_opens_on_the_second_failing_check_from_the_first() -> None:
    t = Tracker()
    t.check([(high(95), HERE)], tick(0))
    [opened] = take(t, t.check([(high(97), (78.35, 17.44))], tick(1)))
    assert isinstance(opened, Open)
    assert opened.alert_id == "ALT-DRN-2-ABOVE_CEILING-20261215T044200Z"
    assert (opened.first_at, opened.where) == (tick(0), HERE)  # as first seen
    assert t.check([(high(), HERE)], tick(2)) == []  # open already: nothing new
    assert t.open_count() == 1


def test_it_closes_after_three_clear_checks_with_the_worst_and_last_failing_time() -> (
    None
):
    t = Tracker()
    t.check([(high(95), HERE)], tick(0))
    take(t, t.check([(high(98.5), HERE)], tick(1)))
    t.check([(high(96), HERE)], tick(2))
    assert t.check([], tick(3)) == []
    assert t.check([], tick(4)) == []
    [closed] = take(t, t.check([], tick(5)))
    assert closed == Close("ALT-DRN-2-ABOVE_CEILING-20261215T044200Z", tick(2), 98.5)
    assert t.open_count() == 0
    assert t.check([], tick(6)) == []


def test_a_return_before_the_third_clear_check_keeps_it_open() -> None:
    t = Tracker()
    t.check([(NO_FLIGHT, HERE)], tick(0))
    take(t, t.check([(NO_FLIGHT, HERE)], tick(1)))
    t.check([], tick(2))
    t.check([], tick(3))
    assert t.check([(NO_FLIGHT, HERE)], tick(4)) == []
    assert t.check([], tick(5)) == [] and t.check([], tick(6)) == []
    [closed] = t.check([], tick(7))
    assert isinstance(closed, Close) and closed.last_at == tick(4)


def test_what_s2_has_not_taken_is_offered_again() -> None:
    t = Tracker()
    t.check([(high(), HERE)], tick(0))
    first = t.check([(high(), HERE)], tick(1))
    again = t.check([(high(), HERE)], tick(2))  # not recorded: S2 was unreachable
    assert [a.alert_id for a in again] == [a.alert_id for a in first]
    take(t, again)
    for n in (3, 4):
        t.check([], tick(n))
    closing = t.check([], tick(5))
    assert t.check([], tick(6)) == closing  # until S2 takes the close
    take(t, closing)
    assert t.check([], tick(7)) == []


def test_an_alert_never_recorded_is_not_closed() -> None:
    t = Tracker()
    t.check([(high(), HERE)], tick(0))
    t.check([(high(), HERE)], tick(1))  # S2 did not take it
    for n in (2, 3):
        t.check([], tick(n))
    assert t.check([], tick(4)) == []


def test_conditions_are_told_apart_by_drone_code_and_flight() -> None:
    t = Tracker()
    other_flight = Alert("DRN-2", "ABOVE_CEILING", "BREACH", "x", "FLT-3", 95)
    for n in (0, 1):
        opened = t.check(
            [(high(), HERE), (other_flight, HERE), (NO_FLIGHT, HERE)], tick(n)
        )
    assert len(opened) == 3


def test_an_alert_open_before_a_restart_closes_if_its_condition_has_gone() -> None:
    t = Tracker()
    t.restore("ALT-OLD", high(96), tick(0), tick(100))
    assert t.open_count() == 1
    assert (
        t.check([(high(99), HERE)], tick(101)) == []
    )  # still holds: stays open, no new alert
    for n in (102, 103):
        t.check([], tick(n))
    [closed] = t.check([], tick(104))
    assert closed == Close("ALT-OLD", tick(101), 99)
