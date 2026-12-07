"""The flight monitor's alerts on a flight, as the closer cites them.

S1.a's flight monitor (tools/flight-monitor) records a FlightAlert while the flight is in
the air, linked to the flight (alertOn). The closer reads them back when it closes the
flight and names them: in the Occurrence's summary when the flight went outside its
authorisation, and on its own output either way.

The alerts do not decide how the flight closes. S2's policy (close.rego) judges the
flight on S2's telemetry and the track, and refuses closeFlightWithExceedance for a
flight it finds inside its authorisation. A breach the monitor saw that the closer does
not find is printed as a disagreement, for a person to look at.

Pure functions only, so they are tested without S2: make test-closer.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

# The monitor stamps an alert with its own clock, at its checks every 5 s; the flight's span
# comes from the telemetry's. Allow two checks either side, and no more: a drone that stops
# reporting after it lands (NOT_REPORTING) is not something that happened in the air.
SLACK = timedelta(seconds=10)


class AlertLike(Protocol):
    alert_id: str
    code: Any
    severity: Any
    status: Any
    first_at: datetime | str
    last_at: datetime | str | None


def _when(value: datetime | str) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))


def _clock(t: datetime) -> str:
    return f"{t.astimezone(UTC):%H:%M:%S}Z"


def _text(value: Any) -> str:
    """An enum the typed client read, or a plain string."""
    return str(getattr(value, "value", value))


def during(alerts: Iterable[AlertLike], takeoff: datetime, landed: datetime) -> list[AlertLike]:
    """The alerts that were open at some time while the drone was airborne, oldest first.

    One still open (no lastAt) counts as open until now.
    """
    lo, hi = takeoff - SLACK, landed + SLACK
    kept = [a for a in alerts if _when(a.first_at) <= hi and (a.last_at is None or _when(a.last_at) >= lo)]
    return sorted(kept, key=lambda a: (_when(a.first_at), a.alert_id))


def breaches(alerts: Iterable[AlertLike]) -> list[AlertLike]:
    return [a for a in alerts if _text(a.severity) == "BREACH"]


def describe(alert: AlertLike) -> str:
    """One alert, short: its ID, code, severity and when."""
    first = _when(alert.first_at)
    if alert.last_at is None or _text(alert.status) == "OPEN":
        span = f"from {_clock(first)}, still open"
    else:
        span = f"{_clock(first)} to {_clock(_when(alert.last_at))}"
    return f"{alert.alert_id} ({_text(alert.code)}, {_text(alert.severity).lower()}, {span})"


def cite(alerts: list[AlertLike]) -> str:
    """The sentence the Occurrence's summary ends with, or "" when there are none."""
    if not alerts:
        return ""
    noun = "alert" if len(alerts) == 1 else "alerts"
    return f"The flight monitor recorded {len(alerts)} {noun}: " + "; ".join(describe(a) for a in alerts)
