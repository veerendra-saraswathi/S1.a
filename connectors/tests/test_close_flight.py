"""tools/close-flight/close.py against an S2 stand-in, through the typed client.

The closer is a script, not part of the connectors, but it builds its requests with the
same generated client, so its tests run here, where CI runs the connectors' tests.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

CLOSE = Path(__file__).resolve().parents[2] / "tools/close-flight/close.py"
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
AREA = {
    "type": "Polygon",
    "coordinates": [[[77.0, 12.0], [78.0, 12.0], [78.0, 13.0], [77.0, 13.0], [77.0, 12.0]]],
}


def load_closer() -> Any:
    spec = importlib.util.spec_from_file_location("close_flight_under_test", CLOSE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def iso(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def obj(object_type: str, key: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "object_type": object_type,
        "primary_key": key,
        "properties": properties,
        "version": 1,
        "created_at": iso(T0),
        "updated_at": iso(T0),
    }


class FakeS2:
    """Serves one authorised flight, its drone's telemetry, and records the actions asked for."""

    def __init__(self, peak_m: float) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.actions: list[tuple[str, dict[str, Any], str | None]] = []
        self.others: list[dict[str, Any]] = []  # the drone's other flights
        self.alerts: list[dict[str, Any]] = []  # FlightAlerts the monitor recorded on FLT-1
        # One point every 2 s for an hour. On the ground until 10:05, up to `peak_m` at
        # 10:12, down by 10:19; above 1 m (at 100 m peak) from 10:05:06 to 10:18:54.
        self.height = [(T0 + timedelta(seconds=2 * i), 0.0) for i in range(1800)]
        self.sortie(720, 420, peak_m)
        self.flight = obj(
            "Flight",
            "FLT-1",
            {
                "flightId": "FLT-1",
                "purpose": "Substation survey",
                "commercial": True,
                "status": "AUTHORISED",
                "plannedStart": iso(T0),
                "plannedEnd": iso(T0 + timedelta(minutes=30)),
                "plannedCeilingM": 120.0,
                "plannedArea": AREA,
            },
        )

    def sortie(self, at_s: float, half_s: float, peak_m: float) -> None:
        """A climb to `peak_m` at T0 + at_s and back, over half_s either side."""
        self.height = [
            (t, max(h, peak_m * (1 - abs((t - T0).total_seconds() - at_s) / half_s))) for t, h in self.height
        ]

    def lose(self, from_s: float, to_s: float) -> None:
        """No telemetry from T0 + from_s to T0 + to_s: the drone off, or the link lost."""
        self.height = [(t, h) for t, h in self.height if not from_s <= (t - T0).total_seconds() < to_s]

    def _window(self, query: dict[str, Any]) -> tuple[datetime, datetime]:
        return datetime.fromisoformat(query["start"]), datetime.fromisoformat(query["end"])

    def request(self, method: str, path: str, *, query=None, body=None, headers=None) -> Any:
        self.calls.append((method, path, query))
        drone = "/v1/objects/CommercialDrone/DRN-1"
        if method == "POST" and path.startswith("/v1/actions/"):
            action = path.split("/")[3]
            self.actions.append((action, body["parameters"], (headers or {}).get("Idempotency-Key")))
            return {
                "id": f"ex-{len(self.actions)}",
                "action": action,
                "status": "succeeded",
                "parameters": body["parameters"],
                "actor_type": "service",
                "actor_id": "s1a-closer",
                "created_at": iso(T0),
                "completed_at": iso(T0),
                "writebacks": [],
            }
        if path == "/v1/objects/Flight/FLT-1":
            return self.flight
        if path == "/v1/objects/Flight/FLT-1/links/flownBy":
            return [
                obj(
                    "CommercialDrone", "DRN-1", {"droneId": "DRN-1", "callSign": "Kestrel", "status": "READY"}
                )
            ]
        if path == "/v1/objects/Flight/FLT-1/links/alerts":
            return self.alerts
        if path == f"{drone}/links/flights":
            return [self.flight, *self.others]
        if path in (f"{drone}/timeseries/relativeAltitude", f"{drone}/timeseries/armed"):
            lo, hi = self._window(query)
            armed = path.endswith("armed")
            points = [
                {"time": iso(t), "value": (1.0 if h > 0 else 0.0) if armed else h}
                for t, h in self.height
                if lo <= t < hi
            ]
            return {
                "object_type": "CommercialDrone",
                "primary_key": "DRN-1",
                "property": path.rsplit("/", 1)[1],
                "metric": "m",
                "unit": None,
                "points": points,
            }
        if path == f"{drone}/positions":
            lo, hi = self._window(query)
            return {
                "object_type": "CommercialDrone",
                "primary_key": "DRN-1",
                "points": [
                    {
                        "time": iso(t),
                        "lon": 77.5,
                        "lat": 12.5,
                        "alt_m": h,
                        "heading_deg": None,
                        "speed_mps": None,
                    }
                    for t, h in self.height
                    if lo <= t < hi
                ],
            }
        raise AssertionError(f"unexpected {method} {path}")


def alert(key: str, code: str, severity: str, first_s: float, last_s: float | None) -> dict[str, Any]:
    """A FlightAlert on FLT-1, first seen T0 + first_s, last seen T0 + last_s (None: still open)."""
    props: dict[str, Any] = {
        "alertId": key,
        "message": f"{code} on FLT-1",
        "code": code,
        "severity": severity,
        "status": "OPEN" if last_s is None else "CLOSED",
        "droneId": "DRN-1",
        "flightId": "FLT-1",
        "firstAt": iso(T0 + timedelta(seconds=first_s)),
    }
    if last_s is not None:
        props["lastAt"] = iso(T0 + timedelta(seconds=last_s))
    return obj("FlightAlert", key, props)


@pytest.fixture(scope="module")
def closer() -> Any:
    return load_closer()


def test_a_flight_inside_its_authorisation_is_closed(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    (track, params, key), (close, flown, close_key) = s2.actions
    assert (track, key) == ("recordTrack", "record-track:FLT-1")
    assert params["trackId"] == "TRK-FLT-1" and params["flightId"] == "FLT-1" and params["pointCount"] == 415
    assert params["path"]["type"] == "LineString" and params["firstAt"] == "2026-12-01T10:05:06Z"
    assert (close, close_key) == ("closeFlight", "close-flight:FLT-1")
    assert flown == {
        "flightId": "FLT-1",
        "droneId": "DRN-1",
        "trackId": "TRK-FLT-1",
        "takeoffAt": "2026-12-01T10:05:06.000Z",
        "landedAt": "2026-12-01T10:18:54.000Z",
        "maxAltitudeM": 100.0,
    }


def test_a_flight_above_its_ceiling_is_closed_with_an_occurrence(closer: Any) -> None:
    s2 = FakeS2(peak_m=130.0)
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    action, params, _ = s2.actions[-1]
    assert action == "closeFlightWithExceedance"
    assert params["occurrenceId"] == "OCC-FLT-1-1" and params["severity"] == "INCIDENT"
    assert "it reached 130.0 m against an authorised ceiling of 120.0 m" in params["summary"]


def test_a_flight_not_authorised_is_refused(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    s2.flight["properties"]["status"] = "FLOWN"
    with pytest.raises(SystemExit, match="FLT-1 is FLOWN: only an AUTHORISED flight is closed"):
        closer.close(closer.ontology.Ontology(s2), "FLT-1")
    assert s2.actions == []


# --- gaps: the closer does not guess across missing telemetry ---------------------------


def refused(closer: Any, s2: FakeS2, match: str) -> None:
    with pytest.raises(SystemExit, match=match):
        closer.close(closer.ontology.Ontology(s2), "FLT-1")
    assert s2.actions == []


def test_back_to_back_flights_are_not_merged(closer: Any) -> None:
    # Landed by 10:19 and switched off; on again at 10:24 for a second flight to 10:28.
    s2 = FakeS2(peak_m=100.0)
    s2.lose(20 * 60, 24 * 60)
    s2.sortie(26 * 60, 120, 50.0)
    lost = r"breaks off: nothing from 2026-12-01T10:19:58.000Z to 2026-12-01T10:24:00.000Z \(242 s\)"
    refused(closer, s2, lost)

    # Once the second flight is closed under its own record, this one closes alone.
    second = s2.flight["properties"] | {
        "flightId": "FLT-2",
        "status": "FLOWN",
        "takeoffAt": iso(T0 + timedelta(seconds=1442)),
        "landedAt": iso(T0 + timedelta(seconds=1678)),
    }
    s2.others.append(obj("Flight", "FLT-2", second))
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    _, (close, flown, _) = s2.actions
    assert close == "closeFlight" and flown["landedAt"] == "2026-12-01T10:18:54.000Z"
    assert flown["maxAltitudeM"] == 100.0


def test_a_gap_during_the_flight_is_refused(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    s2.lose(600, 640)  # 42 s between readings, about 70 m up
    refused(closer, s2, r"nothing from 2026-12-01T10:09:58.000Z to 2026-12-01T10:10:40.000Z \(42 s\)")


def test_a_gap_of_up_to_five_seconds_is_tolerated(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    s2.lose(600, 604)  # 6 s between readings: too long
    refused(closer, s2, "breaks off")
    s2 = FakeS2(peak_m=100.0)
    s2.lose(700, 702)  # 4 s: one reading missed
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    assert s2.actions[-1][0] == "closeFlight"


def test_an_unobserved_take_off_is_refused(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    s2.lose(0, 480)  # the link came up at 10:08, with the drone already in the air
    refused(closer, s2, r"begins at 2026-12-01T10:08:00.000Z with the drone already .* m up: the take-off")


def test_an_unobserved_landing_is_refused(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    s2.lose(900, 3600)  # nothing after 10:15
    refused(closer, s2, r"stops at 2026-12-01T10:14:58.000Z with the drone still .* m up: the landing")


def test_the_occurrence_cites_the_monitors_alerts_while_it_flew(closer: Any) -> None:
    # Airborne from 10:05:06 to 10:18:54. One alert inside that, one long after landing.
    s2 = FakeS2(peak_m=130.0)
    s2.alerts = [
        alert("ALT-CEIL", "ABOVE_CEILING", "BREACH", 700, 760),
        alert("ALT-LATE", "NOT_REPORTING", "WARNING", 1300, None),
    ]
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    (_, _, _), (close, params, _) = s2.actions
    assert close == "closeFlightWithExceedance"
    assert params["summary"].endswith(
        "The flight monitor recorded 1 alert: ALT-CEIL (ABOVE_CEILING, breach, 10:11:40Z to 10:12:40Z)"
    )
    assert "ALT-LATE" not in params["summary"]


def test_a_breach_the_close_does_not_find_is_reported_not_acted_on(closer: Any, capsys: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    s2.alerts = [alert("ALT-CEIL", "ABOVE_CEILING", "BREACH", 700, 760)]
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    assert [a for a, _, _ in s2.actions] == ["recordTrack", "closeFlight"]
    out = capsys.readouterr().out
    assert "ALT-CEIL (ABOVE_CEILING, breach" in out and "NOTE: the monitor recorded a breach" in out
