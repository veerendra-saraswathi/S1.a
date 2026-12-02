# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Close an authorised flight from its drone's telemetry.

    uv run tools/close-flight/close.py FLT-DEMO-0002
    make close-flight FLIGHT=FLT-DEMO-0002

It reads the flight's plan, then the drone's height above take-off (relativeAltitude)
and armed state from S2, from half an hour before the planned window to half an hour
after it. The flight is the span the drone spent more than 1 m up. From that it takes
the take-off and landing times and the most height gained, and asks S2 to close the
flight: with closeFlight if it stayed inside its ceiling and window, with
closeFlightWithExceedance, which records an Occurrence, if it did not. S2's policy
(policies/s2/compliance/close.rego) makes the same comparison and refuses the wrong one.
S2 does not take the closer's word for the figures: it reads the drone's height from its
own telemetry over the claimed flight and the two minutes either side, judges on that,
and refuses a close whose take-off, landing or height differ from what it holds.

Before closing it records the flight's track: the drone's reported positions from
take-off to landing, as a FlightTrack. If the flight has a planned area, the closer
checks the track against it to choose the action and describe the occurrence; S2's
policy asks PostGIS the same question and refuses the wrong action.

It signs in as its own service account (Keycloak client s1a-closer, secret from
S1A_CLOSER_SECRET), not as a person: only that account holds flight-closer, the one role
S2's policy lets record a track or close a flight. The audit chain shows the closer, a
service, as the one who closed it.

It refuses to close a flight it cannot see: no telemetry above 1 m in the window, height
without the motors ever armed, or fewer than two positions while airborne.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import httpx

AIRBORNE_M = 1.0
MARGIN = timedelta(minutes=30)
CHUNK = timedelta(minutes=5)  # at 10 Hz, 3,000 points: inside S2's 10,000 per read


MAX_TRACK_POINTS = 2000


def ring_contains(ring: list[list[float]], lon: float, lat: float) -> bool:
    """Ray casting: whether a point lies inside a closed ring of [lon, lat] pairs."""
    inside = False
    for (x1, y1), (x2, y2) in pairwise(ring):
        if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def area_contains(area: dict[str, Any], lon: float, lat: float) -> bool:
    """Whether a point lies inside a GeoJSON Polygon or MultiPolygon (holes excluded)."""
    polygons = [area["coordinates"]] if area["type"] == "Polygon" else area["coordinates"]
    return any(
        ring_contains(rings[0], lon, lat) and not any(ring_contains(hole, lon, lat) for hole in rings[1:])
        for rings in polygons
    )


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class S2:
    def __init__(self, api: str, token_url: str, client_id: str, secret: str) -> None:
        # The closer's own service account (client credentials), not a person's: it holds
        # flight-closer, which alone may record a track and close a flight, and no
        # operator role, so it can request nothing else.
        response = httpx.post(
            token_url,
            data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
            timeout=10,
        )
        if response.status_code != 200:
            sys.exit(
                f"no token for client '{client_id}' from {token_url}: {response.status_code} {response.text[:200]}\n"
                "On a stack created before the closer had its own identity, run `make dev-closer-client` in S2."
            )
        self.client = httpx.Client(
            base_url=api, timeout=30, headers={"Authorization": f"Bearer {response.json()['access_token']}"}
        )

    def get(self, path: str, **params: Any) -> Any:
        response = self.client.get(path, params=params)
        if response.status_code != 200:
            sys.exit(f"GET {path} -> {response.status_code}\n{response.text[:300]}")
        return response.json()

    def positions(self, drone: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Every reported position in [start, end], read in chunks like the series."""
        points: list[dict[str, Any]] = []
        t = start
        while t <= end:
            upto = min(t + CHUNK, end + timedelta(milliseconds=1))
            body = self.get(
                f"/v1/objects/CommercialDrone/{drone}/positions", start=iso(t), end=iso(upto), limit=10000
            )
            if len(body["points"]) == 10000:
                sys.exit(f"more than 10,000 positions in five minutes from {iso(t)}: lower the gateway's rate")
            points += body["points"]
            t = upto
        return points

    def series(self, drone: str, prop: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        """Every point in [start, end), read in chunks so none is cut off by the per-read limit."""
        points: list[tuple[datetime, float]] = []
        t = start
        while t < end:
            upto = min(t + CHUNK, end)
            body = self.get(
                f"/v1/objects/CommercialDrone/{drone}/timeseries/{prop}", start=iso(t), end=iso(upto), limit=10000
            )
            if len(body["points"]) == 10000:
                sys.exit(f"more than 10,000 {prop} points in five minutes from {iso(t)}: lower the gateway's rate")
            points += [(parse(p["time"]), float(p["value"])) for p in body["points"] if p["value"] is not None]
            t = upto
        return points


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("flight")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--token-url", default="http://localhost:8080/realms/s2/protocol/openid-connect/token")
    parser.add_argument("--client-id", default="s1a-closer", help="the closer's Keycloak client (service account)")
    args = parser.parse_args()
    # The secret comes from the environment, never the command line; the default is the
    # Compose stack's (S2's keycloak-clients/s1a-closer.json).
    secret = os.environ.get("S1A_CLOSER_SECRET", "s1a-closer-dev-secret")
    s2 = S2(args.api, args.token_url, args.client_id, secret)

    plan = s2.get(f"/v1/objects/Flight/{args.flight}")["properties"]
    if plan.get("status") != "AUTHORISED":
        sys.exit(f"{args.flight} is {plan.get('status')}: only an AUTHORISED flight is closed")
    drones = s2.get(f"/v1/objects/Flight/{args.flight}/links/flownBy")
    drones = drones.get("items", drones) if isinstance(drones, dict) else drones
    if len(drones) != 1:
        sys.exit(f"{args.flight} is linked to {len(drones)} aircraft; expected one")
    drone = drones[0]["primary_key"]

    start, end = parse(plan["plannedStart"]), parse(plan["plannedEnd"])
    ceiling = plan.get("plannedCeilingM")
    lo, hi = start - MARGIN, min(end + MARGIN, datetime.now(UTC))
    height = s2.series(drone, "relativeAltitude", lo, hi)
    armed = s2.series(drone, "armed", lo, hi)
    print(f"{args.flight}: {drone}, planned {iso(start)} to {iso(end)}, ceiling {ceiling} m")
    print(f"  read {len(height)} height and {len(armed)} armed points from {iso(lo)} to {iso(hi)}")

    # The same drone may fly other sorties in the margins, before or after this flight.
    # Split the telemetry into sorties wherever it was back on the ground, and keep those
    # that overlap this flight's window. One that began before the window opened is still
    # this flight, taking off early; one that ended before it opened is another flight's.
    sorties: list[list[tuple[datetime, float]]] = []
    for t, h in height:
        if h <= AIRBORNE_M:
            if sorties and sorties[-1]:
                sorties.append([])
            continue
        if not sorties:
            sorties.append([])
        sorties[-1].append((t, h))
    sorties = [s for s in sorties if s and s[-1][0] >= start and s[0][0] <= end]

    # One sortie, one flight: leave out any the drone's other closed flights already hold.
    others = s2.get(f"/v1/objects/CommercialDrone/{drone}/links/flights")
    others = others.get("items", others) if isinstance(others, dict) else others
    held = [
        (parse(o["properties"]["takeoffAt"]), parse(o["properties"]["landedAt"]))
        for o in others
        if o["primary_key"] != args.flight and o["properties"].get("takeoffAt") and o["properties"].get("landedAt")
    ]
    kept = [s for s in sorties if not any(a <= s[-1][0] and s[0][0] <= b for a, b in held)]
    if len(kept) < len(sorties):
        print(f"  {len(sorties) - len(kept)} sortie(s) in the window already closed under another flight; left out")
    sorties = kept
    up = [point for s in sorties for point in s]
    if not up:
        sys.exit(f"no height above {AIRBORNE_M} m overlapping the planned window: no flight to close")
    if len(sorties) > 1:
        print(f"  {len(sorties)} separate sorties overlap the window; closing them as one flight")
    takeoff, landed = up[0][0], up[-1][0]
    if not any(v >= 1 for t, v in armed if takeoff - timedelta(minutes=1) <= t <= landed):
        sys.exit("height without the motors ever armed: not a flight, refusing to close")
    peak = round(max(h for _, h in up), 1)
    print(f"  airborne {iso(takeoff)} to {iso(landed)}, most height gained {peak} m")

    # The track: every position reported while airborne, thinned evenly if there are many.
    positions = s2.positions(drone, takeoff, landed)
    if len(positions) < 2:
        sys.exit(f"{len(positions)} positions reported while airborne: no track, refusing to close")
    step = max(1, -(-len(positions) // MAX_TRACK_POINTS))
    kept_points = positions[::step]
    if kept_points[-1] is not positions[-1]:
        kept_points.append(positions[-1])
    track_id = f"TRK-{args.flight}"
    record = s2.client.post(
        "/v1/actions/recordTrack/apply",
        json={
            "parameters": {
                "trackId": track_id,
                "flightId": args.flight,
                "path": {"type": "LineString", "coordinates": [[p["lon"], p["lat"]] for p in kept_points]},
                "pointCount": len(positions),
                "firstAt": positions[0]["time"],
                "lastAt": positions[-1]["time"],
            }
        },
        headers={"Idempotency-Key": f"record-track:{args.flight}"},
    )
    if record.status_code not in (200, 409):
        sys.exit(f"recordTrack -> {record.status_code}\n{record.text}")
    print(f"  track {track_id}: {len(positions)} positions, {len(kept_points)} in the path")

    flown = {
        "flightId": args.flight,
        "droneId": drone,  # S2 reads this drone's telemetry to check the figures below
        "trackId": track_id,
        "takeoffAt": iso(takeoff),
        "landedAt": iso(landed),
        "maxAltitudeM": peak,
    }
    found: list[tuple[datetime, str]] = []
    area = plan.get("plannedArea")
    if isinstance(area, dict):
        outside = [p for p in positions if not area_contains(area, p["lon"], p["lat"])]
        if outside:
            found.append(
                (
                    parse(outside[0]["time"]),
                    f"its track left its planned area: {len(outside)} of {len(positions)} positions outside",
                )
            )
    if not isinstance(ceiling, (int, float)):
        found.append((takeoff, "no ceiling is on record for it"))
    elif peak > ceiling:
        first_above = next(t for t, h in up if h > ceiling)
        found.append((first_above, f"it reached {peak} m against an authorised ceiling of {ceiling} m"))
    if takeoff < start:
        found.append((takeoff, f"it took off at {iso(takeoff)}, before its window opened at {iso(start)}"))
    if landed > end:
        found.append((end, f"it was still airborne at {iso(end)}, when its window closed"))

    if found:
        action = "closeFlightWithExceedance"
        params = {
            **flown,
            "occurrenceId": f"OCC-{args.flight}-1",
            "occurredAt": iso(min(t for t, _ in found)),
            "summary": "Outside its authorisation: " + "; ".join(why for _, why in found),
            "severity": "INCIDENT",
        }
    else:
        action, params = "closeFlight", flown

    response = s2.client.post(
        f"/v1/actions/{action}/apply",
        json={"parameters": params},
        headers={"Idempotency-Key": f"close-flight:{args.flight}"},
    )
    if response.status_code == 403:
        detail = response.json().get("detail", {})
        reasons = (detail.get("reasons") if isinstance(detail, dict) else None) or [response.text[:200]]
        sys.exit(f"{action} refused:\n" + "\n".join(f"  - {r}" for r in reasons))
    if response.status_code != 200:
        sys.exit(f"{action} -> {response.status_code}\n{response.text}")
    print(f"  {action}: {args.flight} FLOWN")
    if found:
        print(f"  {params['occurrenceId']} recorded: {params['summary']}")


if __name__ == "__main__":
    main()
