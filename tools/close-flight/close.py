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

It refuses to close a flight it cannot see: no telemetry above 1 m in the window, or
height without the motors ever armed.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

AIRBORNE_M = 1.0
MARGIN = timedelta(minutes=30)
CHUNK = timedelta(minutes=5)  # at 10 Hz, 3,000 points: inside S2's 10,000 per read


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class S2:
    def __init__(self, api: str, token_url: str, client_id: str, user: str) -> None:
        response = httpx.post(
            token_url,
            data={"grant_type": "password", "client_id": client_id, "username": user, "password": f"{user}-dev"},
            timeout=10,
        )
        if response.status_code != 200:
            sys.exit(f"no token for '{user}' from {token_url}: {response.status_code} {response.text[:200]}")
        self.client = httpx.Client(
            base_url=api, timeout=30, headers={"Authorization": f"Bearer {response.json()['access_token']}"}
        )

    def get(self, path: str, **params: Any) -> Any:
        response = self.client.get(path, params=params)
        if response.status_code != 200:
            sys.exit(f"GET {path} -> {response.status_code}\n{response.text[:300]}")
        return response.json()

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
    parser.add_argument("--client-id", default="s2-cli")
    parser.add_argument("--user", default="operator")
    args = parser.parse_args()
    s2 = S2(args.api, args.token_url, args.client_id, args.user)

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

    flown = {"flightId": args.flight, "takeoffAt": iso(takeoff), "landedAt": iso(landed), "maxAltitudeM": peak}
    found: list[tuple[datetime, str]] = []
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
