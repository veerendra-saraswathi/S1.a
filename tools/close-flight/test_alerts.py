"""Which of the monitor's alerts the closer cites, and how.

make test-closer
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from alerts import breaches, cite, describe, during

TAKEOFF = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
LANDED = TAKEOFF + timedelta(minutes=10)


@dataclass
class A:
    alert_id: str
    code: str = "ABOVE_CEILING"
    severity: str = "BREACH"
    status: str = "CLOSED"
    first_at: datetime | str = TAKEOFF + timedelta(minutes=2)
    last_at: datetime | str | None = TAKEOFF + timedelta(minutes=3)


def at(minutes: float) -> datetime:
    return TAKEOFF + timedelta(minutes=minutes)


def ids(alerts: list[A]) -> list[str]:
    return [a.alert_id for a in alerts]


def test_alerts_during_the_flight_are_kept_oldest_first() -> None:
    later = A("ALT-2", first_at=at(5), last_at=at(6))
    earlier = A("ALT-1", first_at=at(1), last_at=at(2))
    assert ids(during([later, earlier], TAKEOFF, LANDED)) == ["ALT-1", "ALT-2"]


def test_alerts_from_another_sortie_are_left_out() -> None:
    before = A("ALT-B", first_at=at(-30), last_at=at(-20))
    after = A("ALT-C", first_at=at(40), last_at=at(45))
    assert during([before, after], TAKEOFF, LANDED) == []


def test_the_monitors_clock_is_allowed_two_checks_either_side() -> None:
    just_before = A("ALT-1", first_at=at(-1), last_at=TAKEOFF - timedelta(seconds=8))
    just_after = A("ALT-2", first_at=LANDED + timedelta(seconds=8), last_at=None)
    assert ids(during([just_before, just_after], TAKEOFF, LANDED)) == ["ALT-1", "ALT-2"]


def test_not_reporting_after_landing_is_not_the_flights() -> None:
    # Seen live: the simulator stopped 40 s after touchdown, and the monitor warned.
    after = A("ALT-N", code="NOT_REPORTING", severity="WARNING", status="OPEN",
              first_at=LANDED + timedelta(seconds=43), last_at=None)
    assert during([after], TAKEOFF, LANDED) == []


def test_an_alert_still_open_counts_as_open_until_now() -> None:
    opened_before = A("ALT-1", status="OPEN", first_at=at(-5), last_at=None)
    assert ids(during([opened_before], TAKEOFF, LANDED)) == ["ALT-1"]


def test_timestamps_as_strings_are_read() -> None:
    a = A("ALT-1", first_at="2026-12-07T05:02:00Z", last_at="2026-12-07T05:03:00.500Z")
    assert ids(during([a], TAKEOFF, LANDED)) == ["ALT-1"]
    assert describe(a) == "ALT-1 (ABOVE_CEILING, breach, 05:02:00Z to 05:03:00Z)"


def test_only_breaches_are_breaches() -> None:
    warning = A("ALT-W", code="OUTSIDE_PLANNED_AREA", severity="WARNING")
    breach = A("ALT-B")
    assert ids(breaches([warning, breach])) == ["ALT-B"]


def test_cite_names_each_alert() -> None:
    open_one = A("ALT-2", code="OUTSIDE_PLANNED_AREA", severity="WARNING", status="OPEN", first_at=at(4), last_at=None)
    text = cite([A("ALT-1"), open_one])
    assert text == (
        "The flight monitor recorded 2 alerts: ALT-1 (ABOVE_CEILING, breach, 05:02:00Z to 05:03:00Z); "
        "ALT-2 (OUTSIDE_PLANNED_AREA, warning, from 05:04:00Z, still open)"
    )


def test_cite_of_none_is_empty() -> None:
    assert cite([]) == ""


def test_enums_from_the_typed_client_are_read_by_value() -> None:
    class Code:
        value = "ABOVE_CEILING"

    assert "(ABOVE_CEILING," in describe(A("ALT-1", code=Code()))  # type: ignore[arg-type]
