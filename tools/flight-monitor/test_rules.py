"""The monitor's rules, held to the operations map's own cases (S2 apps/workshop-ui/src/lib/alerts.test.ts).

make test-monitor
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from rules import (
    Context,
    Fix,
    contains,
    current_flight,
    flight_alerts,
    reporting_alerts,
)

NOW = datetime(2026, 12, 5, 15, 0).astimezone()  # local time, as the map's tests


def at(h: int, m: int = 0) -> str:
    return datetime(2026, 12, 5, h, m).astimezone().isoformat()


# A 0.01° square around (78.35, 17.44).
SQUARE = {
    "type": "Polygon",
    "coordinates": [
        [
            [78.345, 17.435],
            [78.355, 17.435],
            [78.355, 17.445],
            [78.345, 17.445],
            [78.345, 17.435],
        ]
    ],
}
INSIDE = (78.35, 17.44)
OUTSIDE = (78.36, 17.44)


def drone(point: tuple[float, float] = INSIDE, **extra: Any) -> Fix:
    fields: dict[str, Any] = {
        "key": "DRN-1",
        "lon": point[0],
        "lat": point[1],
        "age_s": 1,
        "speed_mps": 8,
    } | extra
    return Fix(**fields)


def flight(key: str = "FLT-1", **props: Any) -> dict[str, Any]:
    base = {
        "status": "AUTHORISED",
        "plannedStart": at(14),
        "plannedEnd": at(16),
        "plannedCeilingM": 120,
        "plannedArea": SQUARE,
    }
    return {"object_type": "Flight", "primary_key": key, "properties": base | props}


def permit(**props: Any) -> dict[str, Any]:
    base = {
        "status": "GRANTED",
        "windowStart": at(13),
        "windowEnd": at(17),
        "ceilingM": 100,
        "area": SQUARE,
    }
    return {
        "object_type": "FlightAuthorisation",
        "primary_key": "AUTH-1",
        "properties": base | props,
    }


def ctx(**over: Any) -> Context:
    fields: dict[str, Any] = {
        "height_m": 50,
        "flights": [flight()],
        "permits": {"FLT-1": permit()},
    } | over
    return Context(**fields)


def codes(fix: Fix, context: Context) -> list[str]:
    return [a.code for a in flight_alerts(fix, context, NOW)]


def test_point_in_polygon_knows_inside_from_outside_and_holes() -> None:
    assert contains(SQUARE, INSIDE) is True
    assert contains(SQUARE, OUTSIDE) is False
    hole = [
        [78.349, 17.439],
        [78.351, 17.439],
        [78.351, 17.441],
        [78.349, 17.441],
        [78.349, 17.439],
    ]
    holed = {"type": "Polygon", "coordinates": [*SQUARE["coordinates"], hole]}
    assert contains(holed, INSIDE) is False
    assert (
        contains(
            {"type": "MultiPolygon", "coordinates": [SQUARE["coordinates"]]}, INSIDE
        )
        is True
    )
    assert contains({"type": "LineString", "coordinates": []}, INSIDE) is None


def test_nothing_for_a_drone_flying_its_authorised_flight_inside_its_plan_and_permit() -> (
    None
):
    assert codes(drone(), ctx()) == []


def test_nothing_for_a_drone_on_the_ground() -> None:
    assert codes(drone(), ctx(height_m=0.5, flights=[])) == []
    # No height reading: speed decides.
    assert codes(drone(speed_mps=0), ctx(height_m=None, flights=[])) == []
    assert codes(drone(speed_mps=5), ctx(height_m=None, flights=[])) == ["NO_FLIGHT"]


def test_flying_with_no_flight_and_outside_todays_planned_time() -> None:
    assert codes(drone(), ctx(flights=[])) == ["NO_FLIGHT"]
    [late] = flight_alerts(
        drone(), ctx(flights=[flight(plannedStart=at(9), plannedEnd=at(10))]), NOW
    )
    assert (late.code, late.severity, late.flight) == (
        "OUTSIDE_TIME",
        "BREACH",
        "FLT-1",
    )
    # A refused flight does not count as a plan.
    assert codes(drone(), ctx(flights=[flight(status="REFUSED")])) == ["NO_FLIGHT"]


def test_judges_against_the_flight_that_started_last_when_several_cover_now() -> None:
    # An earlier, lower flight still covers now; the newer one, with a higher ceiling, is flown.
    older = flight("FLT-OLD", plannedStart=at(13), plannedCeilingM=40)
    newer = flight("FLT-NEW", plannedStart=at(14, 30))
    permits = {"FLT-OLD": permit(), "FLT-NEW": permit()}
    assert codes(drone(), ctx(flights=[older, newer], permits=permits)) == []
    assert codes(drone(), ctx(flights=[newer, older], permits=permits)) == []
    # A newer flight that has not started yet does not replace the one flying now.
    later = flight("FLT-LATER", plannedStart=at(15, 30))
    [alert] = flight_alerts(drone(), ctx(flights=[older, later], permits=permits), NOW)
    assert (alert.code, alert.flight) == ("ABOVE_CEILING", "FLT-OLD")


def test_a_flight_that_is_only_planned() -> None:
    assert codes(drone(), ctx(flights=[flight(status="PLANNED")])) == ["NOT_AUTHORISED"]


def test_warns_outside_the_planned_area_but_inside_the_permit() -> None:
    small = {
        "type": "Polygon",
        "coordinates": [
            [
                [78.349, 17.439],
                [78.3495, 17.439],
                [78.3495, 17.4395],
                [78.349, 17.4395],
                [78.349, 17.439],
            ]
        ],
    }
    alerts = flight_alerts(drone(), ctx(flights=[flight(plannedArea=small)]), NOW)
    assert [(a.code, a.severity) for a in alerts] == [
        ("OUTSIDE_PLANNED_AREA", "WARNING")
    ]


def test_leaving_the_permits_area_window_or_grant() -> None:
    assert codes(drone(OUTSIDE), ctx()) == [
        "OUTSIDE_PLANNED_AREA",
        "OUTSIDE_PERMIT_AREA",
    ]
    assert codes(drone(), ctx(permits={"FLT-1": permit(windowEnd=at(14, 30))})) == [
        "OUTSIDE_PERMIT_WINDOW"
    ]
    assert codes(drone(), ctx(permits={"FLT-1": permit(status="REVOKED")})) == [
        "PERMIT_NOT_GRANTED"
    ]


def test_height_above_the_lower_of_the_planned_and_permitted_ceilings() -> None:
    assert codes(drone(), ctx(height_m=99)) == []
    [high] = flight_alerts(drone(), ctx(height_m=110), NOW)
    assert high.code == "ABOVE_CEILING"
    assert high.message == "110 m above take-off, ceiling 100 m"
    assert high.value == 110
    # Without a permit, the plan's ceiling applies.
    assert codes(drone(), ctx(height_m=110, permits={})) == []
    assert codes(drone(), ctx(height_m=130, permits={})) == ["ABOVE_CEILING"]


def test_judges_only_fresh_fixes() -> None:
    assert codes(drone(age_s=20), ctx(flights=[])) == []


def test_warns_when_a_live_drone_stops_reporting() -> None:
    [silent] = reporting_alerts(drone(age_s=42.4))
    assert (silent.code, silent.severity, silent.message) == (
        "NOT_REPORTING",
        "WARNING",
        "No position for 42 s",
    )
    assert reporting_alerts(drone()) == []


@pytest.mark.parametrize(("height", "shown"), [(110.5, "111"), (109.4, "109")])
def test_heights_round_as_the_map_rounds(height: float, shown: str) -> None:
    [high] = flight_alerts(drone(), ctx(height_m=height), NOW)
    assert high.message.startswith(f"{shown} m above take-off")


def test_the_flight_planned_for_now() -> None:
    assert current_flight(ctx(), NOW)["primary_key"] == "FLT-1"  # type: ignore[index]
    assert current_flight(ctx(flights=[flight(status="REFUSED")]), NOW) is None
    assert current_flight(ctx(flights=[flight(plannedEnd=at(14, 59))]), NOW) is None
