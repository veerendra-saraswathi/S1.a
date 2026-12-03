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
        # On the ground until 10:05, up to `peak_m` at 10:12, down at 10:20; one point every 30 s.
        self.height = []
        for i in range(0, 60):
            t = T0 + timedelta(seconds=30 * i)
            up = T0 + timedelta(minutes=5) < t < T0 + timedelta(minutes=20)
            self.height.append((t, peak_m * (1 - abs((t - T0).total_seconds() - 720) / 420) if up else 0.0))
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
        if path == f"{drone}/links/flights":
            return [self.flight]  # this flight only: nothing else holds a sortie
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


@pytest.fixture(scope="module")
def closer() -> Any:
    return load_closer()


def test_a_flight_inside_its_authorisation_is_closed(closer: Any) -> None:
    s2 = FakeS2(peak_m=100.0)
    closer.close(closer.ontology.Ontology(s2), "FLT-1")
    (track, params, key), (close, flown, close_key) = s2.actions
    assert (track, key) == ("recordTrack", "record-track:FLT-1")
    assert params["trackId"] == "TRK-FLT-1" and params["flightId"] == "FLT-1" and params["pointCount"] == 27
    assert params["path"]["type"] == "LineString" and params["firstAt"] == "2026-12-01T10:05:30Z"
    assert (close, close_key) == ("closeFlight", "close-flight:FLT-1")
    assert flown == {
        "flightId": "FLT-1",
        "droneId": "DRN-1",
        "trackId": "TRK-FLT-1",
        "takeoffAt": "2026-12-01T10:05:30.000Z",
        "landedAt": "2026-12-01T10:18:30.000Z",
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
