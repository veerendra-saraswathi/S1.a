"""The flight monitor's rules: what a live drone is doing that its flight record does not allow.

These began as the operations map's display checks in S2's Workshop; since the monitor
records its findings as FlightAlert objects, the map shows those and runs none of these
itself, so this is the one place they live. test_rules.py keeps the map's original cases.
Standard library only. Nothing here sends anything to a vehicle.

    reporting_alerts(fix)               a live drone that has stopped reporting
    flight_alerts(fix, context, now)    a flying drone against its flight, plan and permit
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from typing import Any, Literal

Severity = Literal["BREACH", "WARNING"]

# Above this height (m above take-off) a drone counts as flying.
AIRBORNE_ABOVE_M = 2.0
# Without a height reading, moving faster than this (m/s) counts as flying.
AIRBORNE_FASTER_THAN_MPS = 1.0
# A fix older than this means the drone may have stopped reporting (the map's STALE_AFTER_S).
STALE_AFTER_S = 15.0

WARNING_CODES = frozenset({"NOT_REPORTING", "OUTSIDE_PLANNED_AREA"})


@dataclass(frozen=True)
class Fix:
    """A drone's newest position, as S2's /v1/positions/{type}/latest gives it."""

    key: str
    lon: float
    lat: float
    age_s: float
    speed_mps: float | None = None

    @property
    def stale(self) -> bool:
        return self.age_s > STALE_AFTER_S


@dataclass(frozen=True)
class Alert:
    key: str
    code: str
    severity: Severity
    message: str
    flight: str | None = None  # the flight the alert is about, when there is one
    value: float | None = (
        None  # the figure behind it: metres above take-off, seconds silent
    )


@dataclass
class Context:
    """What the monitor read about one live drone: its flights, their permits, its height."""

    height_m: float | None
    flights: list[dict[str, Any]] = field(default_factory=list)
    permits: dict[str, dict[str, Any] | None] = field(
        default_factory=dict
    )  # by flight key


# --------------------------------------------------------------------------- geometry


def _in_ring(lon: float, lat: float, ring: list[list[float]]) -> bool:
    inside = False
    for (xj, yj), (xi, yi) in pairwise([ring[-1], *ring]):
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
    return inside


def _in_polygon(lon: float, lat: float, rings: list[list[list[float]]]) -> bool:
    if not rings or not _in_ring(lon, lat, rings[0]):
        return False
    return not any(_in_ring(lon, lat, hole) for hole in rings[1:])


def contains(geometry: dict[str, Any], point: tuple[float, float]) -> bool | None:
    """Whether a (lon, lat) lies inside a Polygon or MultiPolygon. None for other geometries."""
    lon, lat = point
    if geometry.get("type") == "Polygon":
        return _in_polygon(lon, lat, geometry["coordinates"])
    if geometry.get("type") == "MultiPolygon":
        return any(_in_polygon(lon, lat, rings) for rings in geometry["coordinates"])
    return None


# --------------------------------------------------------------------------- rules


def _time(value: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


def _within(start: Any, end: Any, now: datetime) -> bool | None:
    since, until = _time(start), _time(end)
    if since is None or until is None:
        return None
    return since <= now <= until


def same_day(value: Any, now: datetime) -> bool:
    """Whether a time falls on now's local calendar day."""
    t = _time(value)
    return t is not None and t.astimezone().date() == now.astimezone().date()


def latest_started(flights: list[dict[str, Any]]) -> dict[str, Any]:
    """The flight with the latest planned start; the first on record among equals."""
    best = flights[0]
    for f in flights[1:]:
        start, top = (
            _time(f["properties"].get("plannedStart")),
            _time(best["properties"].get("plannedStart")),
        )
        if start and top and start > top:  # as the map: an unreadable start never wins
            best = f
    return best


def _clock(value: Any) -> str:
    t = _time(value)
    return "?" if t is None else t.astimezone().strftime("%H:%M")


def _num(value: Any) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    )


def _is_shape(value: Any) -> bool:
    return isinstance(value, dict) and "type" in value and "coordinates" in value


def _round(x: float) -> int:
    """Math.round: halves up, as the map rounds."""
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def reporting_alerts(fix: Fix) -> list[Alert]:
    """A live drone that has stopped reporting. Needs nothing but the fix."""
    if not fix.stale:
        return []
    return [
        Alert(
            fix.key,
            "NOT_REPORTING",
            "WARNING",
            f"No position for {_round(fix.age_s)} s",
            value=fix.age_s,
        )
    ]


def current_flight(context: Context, now: datetime) -> dict[str, Any] | None:
    """The flight planned for now, if any: of those not refused, the one that started last."""
    live = [
        f
        for f in context.flights
        if f["properties"].get("status") != "REFUSED"
        and _within(
            f["properties"].get("plannedStart"), f["properties"].get("plannedEnd"), now
        )
        is True
    ]
    return latest_started(live) if live else None


def flight_alerts(fix: Fix, context: Context, now: datetime) -> list[Alert]:
    """A flying drone against the flight it should be on, that flight's plan and its permit."""
    if fix.stale:
        return []
    if context.height_m is not None:
        flying = context.height_m > AIRBORNE_ABOVE_M
    else:
        flying = (fix.speed_mps or 0) > AIRBORNE_FASTER_THAN_MPS
    if not flying:
        return []

    point = (fix.lon, fix.lat)
    alerts: list[Alert] = []

    def raise_(
        severity: Severity,
        code: str,
        message: str,
        flight: str | None = None,
        value: float | None = None,
    ) -> None:
        alerts.append(Alert(fix.key, code, severity, message, flight, value))

    flight = current_flight(context, now)
    if flight is None:
        todays = [
            f
            for f in context.flights
            if f["properties"].get("status") != "REFUSED"
            and same_day(f["properties"].get("plannedStart"), now)
        ]
        if todays:
            f = todays[0]
            p = f["properties"]
            raise_(
                "BREACH",
                "OUTSIDE_TIME",
                f"Flying outside its planned time: {f['primary_key']} is planned "
                f"{_clock(p.get('plannedStart'))}–{_clock(p.get('plannedEnd'))}",
                f["primary_key"],
            )
        else:
            raise_("BREACH", "NO_FLIGHT", "Flying with no flight planned for now")
        return alerts

    f = flight["properties"]
    fid = flight["primary_key"]
    if f.get("status") == "PLANNED":
        raise_("BREACH", "NOT_AUTHORISED", f"{fid} is planned but not authorised", fid)

    if _is_shape(f.get("plannedArea")) and contains(f["plannedArea"], point) is False:
        raise_(
            "WARNING", "OUTSIDE_PLANNED_AREA", f"Outside the planned area of {fid}", fid
        )

    permit = context.permits.get(fid)
    ceilings: list[float] = []
    planned = _num(f.get("plannedCeilingM"))
    if planned is not None:
        ceilings.append(planned)
    if permit:
        a = permit["properties"]
        pid = permit["primary_key"]
        if a.get("status") != "GRANTED":
            raise_(
                "BREACH",
                "PERMIT_NOT_GRANTED",
                f"Permit {pid} is {a['status'] if a.get('status') is not None else 'not granted'}",
                fid,
            )
        if _within(a.get("windowStart"), a.get("windowEnd"), now) is False:
            raise_(
                "BREACH",
                "OUTSIDE_PERMIT_WINDOW",
                f"Outside the window of permit {pid} ({_clock(a.get('windowStart'))}–{_clock(a.get('windowEnd'))})",
                fid,
            )
        if _is_shape(a.get("area")) and contains(a["area"], point) is False:
            raise_(
                "BREACH",
                "OUTSIDE_PERMIT_AREA",
                f"Outside the area of permit {pid}",
                fid,
            )
        granted = _num(a.get("ceilingM"))
        if granted is not None:
            ceilings.append(granted)
    if context.height_m is not None and ceilings:
        ceiling = min(ceilings)
        if context.height_m > ceiling:
            raise_(
                "BREACH",
                "ABOVE_CEILING",
                f"{_round(context.height_m)} m above take-off, ceiling {ceiling:g} m",
                fid,
                context.height_m,
            )
    return alerts
