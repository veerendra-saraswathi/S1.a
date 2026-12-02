# /// script
# requires-python = ">=3.10"
# dependencies = ["httpx>=0.27"]
# ///
"""Plan a flight, see the pre-flight gate refuse it, complete its record, see it authorised.

    make flight-demo                     # against the local S2 Compose stack
    uv run tools/flight-demo/flight.py   # the same

A commercial bridge survey in a green zone, flown by DRN-0002 with build
BLD-FC-2026.11.4. The first authoriseFlight is refused, with every unmet rule named:
the aircraft has no registration, type certificate or insurance on record, the pilot no
certificate, there is no recent inspection, and the build is not cleared for flight.
The script then enters that evidence the way a compliance officer would, each
certificate entry approved by a second person (`approver`), clears the build through
S1.a's build gate, and asks again. The second authoriseFlight succeeds. Both decisions
are in S2's audit chain.

Everything here is demonstration data for a dev stack: the numbers are made up. It
needs core-fleet (`make seed` in S2), drone-engineering (`make seed` here), the
flight-compliance pack (`make apply-compliance`) and the policies (`make install-policy`).
Running it again skips what exists; a flight already authorised is refused as such.

    uv run tools/flight-demo/flight.py --flight FLT-DEMO-0002 --ceiling 25

plans another flight for DRN-0002 with the same record, starting now, for an hour, with
the ceiling given, and authorises it: ready to fly in SITL (`make sitl-gw
SITL_VEHICLE=DRN-0002`, `make sitl-fly`) and close from telemetry (`make close-flight`).
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

FLIGHT = "FLT-DEMO-0001"
DRONE = "DRN-0002"
MODEL = "X8-Inspector"
PILOT = "PLT-DEMO-1"
BUILD = "BLD-FC-2026.11.4"

PLAN = {
    "flightId": FLIGHT,
    "purpose": "Bridge deck survey",
    "commercial": True,
    "plannedStart": "2026-12-15T04:30:00Z",
    "plannedEnd": "2026-12-15T06:00:00Z",
    "plannedCeilingM": 100,
    "plannedZone": "GREEN",
    "droneId": DRONE,
    "pilotId": PILOT,
    "buildId": BUILD,
}

# The evidence, in the order a compliance officer would enter it.
EVIDENCE: list[tuple[str, dict[str, Any]]] = [
    ("registerPilot", {"pilotId": PILOT, "name": "Demo Pilot"}),
    (
        "recordPilotCertificate",
        {
            "pilotCertificateId": "PC-DEMO-1",
            "pilotId": PILOT,
            "certificateNo": "RPC-DEMO-0001",
            "categories": ["MICRO", "SMALL"],
            "issuedBy": "Demo Remote Pilot Training Organisation",
            "validUntil": "2030-02-01",
        },
    ),
    (
        "recordRegistration",
        {
            "registrationId": "REG-DRN-0002",
            "droneId": DRONE,
            "uin": "UA-DEMO-0002",
            "category": "SMALL",
            "issuedOn": "2026-03-01",
        },
    ),
    (
        "recordTypeCertificate",
        {"certificateNo": "TC-DEMO-X8", "model": MODEL, "issuedBy": "Demo certification body", "validUntil": "2028-06-30"},
    ),
    ("certifyAircraft", {"certificateNo": "TC-DEMO-X8", "droneId": DRONE}),
    (
        "recordInsurance",
        {"policyNo": "POL-DEMO-11", "insurer": "Demo Insurer", "validFrom": "2026-04-01", "validUntil": "2027-03-31"},
    ),
    ("coverAircraft", {"policyNo": "POL-DEMO-11", "droneId": DRONE}),
    (
        "recordMaintenance",
        {
            "maintenanceId": "MX-DEMO-0002-1",
            "droneId": DRONE,
            "kind": "INSPECTION",
            "summary": "Pre-season airframe, propulsion and link inspection",
            "doneOn": "2026-11-30",
            "doneBy": "Maintenance bay 1",
        },
    ),
    ("clearBuildForFlight", {"buildId": BUILD, "justification": "Simulation and bench gates passed."}),
]

AUTHORISE = {"flightId": FLIGHT, "droneId": DRONE, "pilotId": PILOT}

# The record actions that take a document, and the markings each document carries: the
# pilot's certificate is personal data, as its property is marked in the pack.
DOCUMENTED: dict[str, list[str]] = {
    "recordPilotCertificate": ["pii"],
    "recordRegistration": [],
    "recordTypeCertificate": [],
    "recordInsurance": [],
    "recordPermissionGranted": [],
}


def demo_document(action: str, params: dict[str, Any]) -> bytes:
    """A plain-text stand-in for the certificate or permit, labelled as what it is."""
    lines = [
        "SAMANVAYA DEMO DOCUMENT",
        "Not issued by any authority. Made by tools/flight-demo to test the record; it certifies nothing.",
        "",
        f"Record: {action}",
        *(f"{name}: {value}" for name, value in params.items() if name != "document"),
    ]
    return ("\n".join(lines) + "\n").encode()

# tools/sitl/fly.py flies a 100 m square north and east of SITL's home; its centre.
SITL_HOME = (17.4401, 78.3489)  # lat, lon
SORTIE_CENTRE = (SITL_HOME[0] + 50 / 111_320, SITL_HOME[1] + 50 / (111_320 * math.cos(math.radians(SITL_HOME[0]))))


def square(half_m: float) -> dict[str, Any]:
    """A GeoJSON square, half_m from the sortie's centre to each side."""
    lat, lon = SORTIE_CENTRE
    dlat, dlon = half_m / 111_320, half_m / (111_320 * math.cos(math.radians(lat)))
    ring = [
        [lon - dlon, lat - dlat],
        [lon + dlon, lat - dlat],
        [lon + dlon, lat + dlat],
        [lon - dlon, lat + dlat],
        [lon - dlon, lat - dlat],
    ]
    return {"type": "Polygon", "coordinates": [[[round(x, 7), round(y, 7)] for x, y in ring]]}


class Stack:
    def __init__(self, api: str, token_url: str, client_id: str) -> None:
        self.client = httpx.Client(base_url=api, timeout=30)
        self.token_url, self.client_id = token_url, client_id
        self.tokens: dict[str, str] = {}

    def headers(self, user: str) -> dict[str, str]:
        if user not in self.tokens:
            response = httpx.post(
                self.token_url,
                data={"grant_type": "password", "client_id": self.client_id, "username": user, "password": f"{user}-dev"},
                timeout=10,
            )
            if response.status_code != 200:
                sys.exit(f"no token for '{user}' from {self.token_url}: {response.status_code} {response.text[:200]}")
            self.tokens[user] = response.json()["access_token"]
        return {"Authorization": f"Bearer {self.tokens[user]}"}

    def store_document(self, body: bytes, markings: list[str], filename: str) -> str:
        """Keep a document in S2 under its SHA-256; its reference for the record.

        A document marked pii is stored by `admin`: the dev operator is not cleared for
        personal data, and whoever stores a document must be cleared to read it back.
        """
        user = "admin" if markings else "operator"
        response = self.client.post(
            "/v1/documents",
            content=body,
            params={"marking": markings, "filename": filename},
            headers={**self.headers(user), "Content-Type": "text/plain; charset=utf-8"},
        )
        if response.status_code not in (200, 201):
            sys.exit(f"storing {filename} -> {response.status_code}\n{response.text}")
        return response.json()["ref"]

    def act(self, action: str, params: dict[str, Any]) -> httpx.Response:
        """Request as `operator`; approve as `approver` if it waits for a second person.

        A record that takes a document gets one: stored in S2 first, then named by its
        SHA-256, so the audit chain commits to the file."""
        subject = next(iter(params.values()))
        if action in DOCUMENTED and "document" not in params:
            ref = self.store_document(demo_document(action, params), DOCUMENTED[action], f"{subject}.txt")
            params = {**params, "document": ref}
        response = self.client.post(
            f"/v1/actions/{action}/apply",
            json={"parameters": params},
            headers={**self.headers("operator"), "Idempotency-Key": f"flight-demo:{action}:{subject}"},
        )
        if response.status_code == 202 or (
            response.status_code == 200 and response.json().get("status") == "pending_approval"
        ):
            execution = response.json()["id"]
            response = self.client.post(f"/v1/action-executions/{execution}/approve", headers=self.headers("approver"))
            if response.status_code == 200:
                print(f"  {action:24} approved by a second person")
                return response
        if response.status_code == 200:
            print(f"  {action:24} done")
        elif response.status_code == 409:
            print(f"  {action:24} already on record")
        elif response.status_code != 403:
            sys.exit(f"{action} -> {response.status_code}\n{response.text}")
        return response


def reasons(response: httpx.Response) -> list[str]:
    detail = response.json().get("detail", {})
    return (detail.get("reasons") if isinstance(detail, dict) else None) or [response.text[:200]]


def authorise(stack: Stack, attempt: str, flight: str = FLIGHT, permit: str | None = None) -> bool:
    params = {**AUTHORISE, "flightId": flight, **({"authorisationId": permit} if permit else {})}
    response = stack.client.post(
        "/v1/actions/authoriseFlight/apply",
        json={"parameters": params},
        headers=stack.headers("operator"),
    )
    if response.status_code == 200:
        print(f"\n{attempt}: {flight} AUTHORISED")
        return True
    if response.status_code != 403:
        sys.exit(f"authoriseFlight -> {response.status_code}\n{response.text}")
    print(f"\n{attempt}: {flight} refused")
    for reason in reasons(response):
        print(f"  - {reason}")
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--token-url", default="http://localhost:8080/realms/s2/protocol/openid-connect/token")
    parser.add_argument("--client-id", default="s2-cli")
    parser.add_argument("--flight", help="plan and authorise another flight for DRN-0002, starting now")
    parser.add_argument("--ceiling", type=float, default=60, help="its ceiling, m above take-off (default 60)")
    parser.add_argument("--zone", choices=["GREEN", "YELLOW", "RED"], default="GREEN")
    parser.add_argument(
        "--area-half-m", type=float, help="plan an area: a square this far from the sortie's centre to each side"
    )
    parser.add_argument(
        "--permit-half-m", type=float, default=300, help="yellow/red: the permit's square (default 300 m)"
    )
    args = parser.parse_args()
    stack = Stack(args.api, args.token_url, args.client_id)

    if args.flight:
        # From now: a sortie launched straight after takes at least half a minute to arm.
        # Back-dating the window would reach into a sortie the drone just flew.
        now = datetime.now(UTC).replace(microsecond=0)
        def ts(t: datetime) -> str:
            return t.isoformat().replace("+00:00", "Z")

        plan = {
            **PLAN,
            "flightId": args.flight,
            "purpose": "SITL sortie",
            "plannedStart": ts(now),
            "plannedEnd": ts(now + timedelta(hours=1)),
            "plannedCeilingM": args.ceiling,
            "plannedZone": args.zone,
        }
        if args.area_half_m:
            plan["plannedArea"] = square(args.area_half_m)
        area = f", area +/-{args.area_half_m:g} m" if args.area_half_m else ""
        print(f"Plan {args.flight}: {DRONE}, {args.zone.lower()} zone, ceiling {args.ceiling:g} m{area}")
        permit = None
        if args.zone != "GREEN":
            # The permit, as the official portal would grant it: asked for, then recorded as
            # granted with its reference, which a second person checks.
            permit = f"AUTH-{args.flight}"
            print(f"  permit {permit}: {args.zone.lower()} zone, +/-{args.permit_half_m:g} m, ceiling 120 m")
            stack.act(
                "requestFlightAuthorisation",
                {
                    "authorisationId": permit,
                    "zone": args.zone,
                    "area": square(args.permit_half_m),
                    "ceilingM": 120,
                    "windowStart": ts(now - timedelta(minutes=5)),
                    "windowEnd": ts(now + timedelta(hours=2)),
                },
            )
            stack.act("recordPermissionGranted", {"authorisationId": permit, "permissionRef": f"DEMO-{permit}"})
        stack.act("planFlight", plan)
        if permit:
            stack.act("attachAuthorisation", {"flightId": args.flight, "authorisationId": permit})
        if not authorise(stack, "Request", args.flight, permit):
            sys.exit("refused: see the reasons above (run `make flight-demo` first for DRN-0002's record)")
        return

    print(f"Plan {FLIGHT}: {PLAN['purpose']}, {DRONE}, {PLAN['plannedZone'].lower()} zone, {PLAN['plannedCeilingM']} m")
    stack.act("registerPilot", EVIDENCE[0][1])
    stack.act("planFlight", PLAN)
    flight = stack.client.get(f"/v1/objects/Flight/{FLIGHT}", headers=stack.headers("operator"))
    status = flight.json()["properties"].get("status") if flight.status_code == 200 else None
    if status != "PLANNED":
        print(f"\n{FLIGHT} is {status}, from an earlier run: the gate only decides PLANNED flights.")
        return
    if authorise(stack, "First request"):
        print("(already complete: the record was entered by an earlier run)")
        return

    print("\nComplete the record:")
    for action, params in EVIDENCE[1:]:
        stack.act(action, params)

    if not authorise(stack, "Second request"):
        sys.exit("the record is complete, yet the flight was refused: see the reasons above")
    verify = stack.client.get("/v1/audit/verify", headers=stack.headers("auditor"))
    print(f"\nBoth decisions are in the audit chain. GET /v1/audit/verify -> {verify.status_code} {verify.text[:160]}")


if __name__ == "__main__":
    main()
