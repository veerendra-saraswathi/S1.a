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
without the motors ever armed, or fewer than two positions while airborne. Nor does it
guess across missing telemetry. More than 5 s without a reading (GAP) ends a sortie as
surely as a reading on the ground, but it cannot say what the drone did then, so the
closer refuses when:

  the take-off was not observed   the first reading of the sortie is already above 1 m
  the landing was not observed    the last one is still above 1 m (or the drone is still up)
  telemetry breaks off            sorties on either side of a gap overlap the window: one
                                  flight with a hole in it, or two back to back, is unknown

S2's policy refuses the same cases from its own telemetry (series gaps).

It also reads the alerts S1.a's flight monitor recorded on the flight while it was in the
air (FlightAlert, linked by alertOn) and names them: in the Occurrence's summary, after
what the closer found, and on its output. They do not choose the action; a breach the
monitor saw that S2's policy does not find is printed as a disagreement (alerts.py).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent))

from alerts import breaches, cite, describe, during  # noqa: E402


def _load_ontology() -> Any:
    """The typed S2 client the connectors use (connectors/src/s2_connectors/ontology.py,
    generated from the packs: `make ontology-client`). Loaded from its file, because it
    needs only the standard library and this script does not install the connectors."""
    path = Path(__file__).resolve().parents[2] / "connectors/src/s2_connectors/ontology.py"
    spec = importlib.util.spec_from_file_location("s1a_ontology", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ontology = _load_ontology()

AIRBORNE_M = 1.0
GAP = timedelta(seconds=5)  # longer without a reading is telemetry lost (S2's policy: gap_limit_s)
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


def connect(api: str, token_url: str, client_id: str, secret: str) -> Any:
    """The ontology, as the closer's own service account (client credentials), not a person:
    it holds flight-closer, which alone may record a track and close a flight, and no
    operator role, so it can request nothing else."""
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
    return ontology.Ontology.connect(api, response.json()["access_token"])


def when(value: datetime | str) -> datetime:
    """A timestamp the client read: a datetime (a string only if one was written)."""
    return value if isinstance(value, datetime) else parse(value)


def exact(t: datetime) -> str:
    """A time S2 reported, sent back at its full precision."""
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def positions(onto: Any, drone: str, start: datetime, end: datetime) -> list[Any]:
    """Every reported position in [start, end], read in chunks like the series."""
    points: list[Any] = []
    t = start
    while t <= end:
        upto = min(t + CHUNK, end + timedelta(milliseconds=1))
        chunk = onto.commercial_drone.positions(drone, start=iso(t), end=iso(upto), limit=10000)
        if len(chunk) == 10000:
            sys.exit(f"more than 10,000 positions in five minutes from {iso(t)}: lower the gateway's rate")
        points += chunk
        t = upto
    return points


def series(read: Callable[..., Any], name: str, drone: str, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
    """Every point in [start, end), read in chunks so none is cut off by the per-read limit."""
    points: list[tuple[datetime, float]] = []
    t = start
    while t < end:
        upto = min(t + CHUNK, end)
        chunk = read(drone, start=iso(t), end=iso(upto), limit=10000).points
        if len(chunk) == 10000:
            sys.exit(f"more than 10,000 {name} points in five minutes from {iso(t)}: lower the gateway's rate")
        points += [(p.time, p.value) for p in chunk]
        t = upto
    return points


@dataclass
class Sortie:
    """A run of readings above AIRBORNE_M, ended by a reading on the ground or by a gap."""

    stretch: int  # which stretch of unbroken telemetry (no gap over GAP) it lies in
    seen_up: bool  # a reading on the ground came just before it: the take-off was observed
    seen_down: bool = False  # and one just after it: the landing was observed
    points: list[tuple[datetime, float]] = field(default_factory=list)


def sorties(height: list[tuple[datetime, float]]) -> tuple[list[Sortie], list[tuple[datetime, datetime]]]:
    """The sorties in a height series, and the gaps (more than GAP without a reading) in it."""
    out: list[Sortie] = []
    gaps: list[tuple[datetime, datetime]] = []
    current: Sortie | None = None
    stretch = 0
    previous: datetime | None = None
    for t, h in height:
        if previous is not None and t - previous > GAP:
            gaps.append((previous, t))
            stretch += 1
            current = None  # ended by the gap: its landing was not seen
        if h <= AIRBORNE_M:
            if current is not None:
                current.seen_down = True
                current = None
        else:
            if current is None:
                # The reading before, if any in this stretch, was on the ground.
                current = Sortie(stretch, seen_up=previous is not None and t - previous <= GAP)
                out.append(current)
            current.points.append((t, h))
        previous = t
    return out, gaps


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
    onto = connect(args.api, args.token_url, args.client_id, secret)
    try:
        close(onto, args.flight)
    except ontology.S2Error as e:
        sys.exit(str(e))
    except ontology.ContractError as e:
        sys.exit(f"S2's answer does not match the packs this closer was built from: {e}")


def close(onto: Any, flight: str) -> None:
    plan = onto.flight.get(flight)
    if plan.status != "AUTHORISED":
        sys.exit(f"{flight} is {plan.status}: only an AUTHORISED flight is closed")
    drones = onto.flight.flown_by(flight)
    if len(drones) != 1:
        sys.exit(f"{flight} is linked to {len(drones)} aircraft; expected one")
    drone = drones[0].drone_id

    start, end = when(plan.planned_start), when(plan.planned_end)
    ceiling = plan.planned_ceiling_m  # required by the pack, so always on record
    lo, hi = start - MARGIN, min(end + MARGIN, datetime.now(UTC))
    height = series(onto.commercial_drone.relative_altitude, "relativeAltitude", drone, lo, hi)
    armed = series(onto.commercial_drone.armed, "armed", drone, lo, hi)
    print(f"{flight}: {drone}, planned {iso(start)} to {iso(end)}, ceiling {ceiling} m")
    print(f"  read {len(height)} height and {len(armed)} armed points from {iso(lo)} to {iso(hi)}")

    # The same drone may fly other sorties in the margins, before or after this flight.
    # Keep the sorties that overlap this flight's window. One that began before the window
    # opened is still this flight, taking off early; one that ended before it opened is
    # another flight's.
    found_sorties, gaps = sorties(height)
    in_window = [s for s in found_sorties if s.points[-1][0] >= start and s.points[0][0] <= end]

    # One sortie, one flight: leave out any the drone's other closed flights already hold.
    held = [
        (when(o.takeoff_at), when(o.landed_at))
        for o in onto.commercial_drone.flights(drone)
        if o.flight_id != flight and o.takeoff_at and o.landed_at
    ]
    kept = [s for s in in_window if not any(a <= s.points[-1][0] and s.points[0][0] <= b for a, b in held)]
    if len(kept) < len(in_window):
        print(f"  {len(in_window) - len(kept)} sortie(s) in the window already closed under another flight; left out")
    if not kept:
        sys.exit(f"no height above {AIRBORNE_M} m overlapping the planned window: no flight to close")

    # Telemetry lost between them: one flight with a hole in it, or two back to back. The
    # closer cannot tell, and S2 would refuse the gap, so it does not guess.
    if len({s.stretch for s in kept}) > 1:
        lost = [
            f"nothing from {iso(a)} to {iso(b)} ({(b - a).total_seconds():g} s)"
            for a, b in gaps
            if kept[0].points[0][0] < b and a < kept[-1].points[-1][0]
        ]
        sys.exit(
            "the drone's telemetry over the window breaks off: " + "; ".join(lost) + ". Whether that is one "
            "flight or several is unknown, so refusing to close. If a sortie is another flight's, close that "
            "flight first."
        )
    first, last = kept[0], kept[-1]
    if not first.seen_up:
        t, h = first.points[0]
        sys.exit(
            f"the telemetry begins at {iso(t)} with the drone already {h:g} m up: the take-off was not "
            "observed, so refusing to close"
        )
    if not last.seen_down:
        t, h = last.points[-1]
        sys.exit(
            f"the telemetry stops at {iso(t)} with the drone still {h:g} m up: the landing was not "
            "observed, so refusing to close"
        )
    if len(kept) > 1:
        print(f"  {len(kept)} sorties overlap the window, with the drone on the ground between; closing them as one flight")
    up = [point for s in kept for point in s.points]
    takeoff, landed = up[0][0], up[-1][0]
    if not any(v >= 1 for t, v in armed if takeoff - timedelta(minutes=1) <= t <= landed):
        sys.exit("height without the motors ever armed: not a flight, refusing to close")
    peak = round(max(h for _, h in up), 1)
    print(f"  airborne {iso(takeoff)} to {iso(landed)}, most height gained {peak} m")

    # The track: every position reported while airborne, thinned evenly if there are many.
    track = positions(onto, drone, takeoff, landed)
    if len(track) < 2:
        sys.exit(f"{len(track)} positions reported while airborne: no track, refusing to close")
    step = max(1, -(-len(track) // MAX_TRACK_POINTS))
    kept_points = track[::step]
    if kept_points[-1] is not track[-1]:
        kept_points.append(track[-1])
    track_id = f"TRK-{flight}"
    try:
        onto.actions.record_track(
            track_id=track_id,
            flight_id=flight,
            path={"type": "LineString", "coordinates": [[p.lon, p.lat] for p in kept_points]},
            point_count=len(track),
            first_at=exact(track[0].time),
            last_at=exact(track[-1].time),
            idempotency_key=f"record-track:{flight}",
        )
    except ontology.S2Error as e:
        if e.status != 409:  # 409: already recorded, which a re-run expects
            raise
    print(f"  track {track_id}: {len(track)} positions, {len(kept_points)} in the path")

    flown = {
        "flight_id": flight,
        "drone_id": drone,  # S2 reads this drone's telemetry to check the figures below
        "track_id": track_id,
        "takeoff_at": iso(takeoff),
        "landed_at": iso(landed),
        "max_altitude_m": peak,
    }
    found: list[tuple[datetime, str]] = []
    area = plan.planned_area
    if isinstance(area, dict):
        outside = [p for p in track if not area_contains(area, p.lon, p.lat)]
        if outside:
            found.append(
                (
                    outside[0].time,
                    f"its track left its planned area: {len(outside)} of {len(track)} positions outside",
                )
            )
    if peak > ceiling:
        first_above = next(t for t, h in up if h > ceiling)
        found.append((first_above, f"it reached {peak} m against an authorised ceiling of {ceiling} m"))
    if takeoff < start:
        found.append((takeoff, f"it took off at {iso(takeoff)}, before its window opened at {iso(start)}"))
    if landed > end:
        found.append((end, f"it was still airborne at {iso(end)}, when its window closed"))

    # What the flight monitor recorded while it flew: cited in the occurrence, and printed.
    # They do not choose the action; S2's policy judges on its own telemetry.
    alerts = during(onto.flight.alerts(flight), takeoff, landed)

    key = f"close-flight:{flight}"
    occurrence: dict[str, Any] = {}
    try:
        if found:
            action = "closeFlightWithExceedance"
            occurrence = {
                "occurrence_id": f"OCC-{flight}-1",
                "occurred_at": iso(min(t for t, _ in found)),
                "summary": " ".join(
                    part
                    for part in ("Outside its authorisation: " + "; ".join(why for _, why in found) + ".", cite(alerts))
                    if part
                ),
                "severity": "INCIDENT",
            }
            onto.actions.close_flight_with_exceedance(**flown, **occurrence, idempotency_key=key)
        else:
            action = "closeFlight"
            onto.actions.close_flight(**flown, idempotency_key=key)
    except ontology.S2Error as e:
        if e.status == 403:
            reasons = e.reasons or [e.message]
            sys.exit(f"{action} refused:\n" + "\n".join(f"  - {r}" for r in reasons))
        sys.exit(f"{action} -> {e}")
    print(f"  {action}: {flight} FLOWN")
    if found:
        print(f"  {occurrence['occurrence_id']} recorded: {occurrence['summary']}")
    if alerts:
        print(f"  the flight monitor's alerts while it flew ({len(alerts)}):")
        for a in alerts:
            print(f"    {describe(a)}: {a.message}")
    else:
        print("  the flight monitor recorded no alerts while it flew")
    if not found and breaches(alerts):
        print(
            "  NOTE: the monitor recorded a breach that the closer and S2's policy did not find in the"
            " telemetry and track; the flight closed clean. Look at the alerts above."
        )


if __name__ == "__main__":
    main()
