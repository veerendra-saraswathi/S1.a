# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""The operations-map demo in one command: a permit and flight that fit the simulator,
then the gateway, three simulated drones and the flight monitor, until Ctrl-C.

    make map-demo                        # 30 minutes, against the local S2 Compose stack
    make map-demo MINUTES=10

What the map then shows (http://localhost:5173/map):

  Garuda-2 (DRN-0002)  flying inside its authorised flight and permit, below the
                       ceilings: no alert. The flight's area is sized to the simulator's
                       270 m circle and its ceiling to the 70 m it flies at.
  Garuda-1, Garuda-3   flying with no flight planned for now: a breach each, to show
                       what an alert looks like. The flight monitor
                       (tools/flight-monitor) records each in S2 as a FlightAlert, in
                       the Workshop's triage queue "openFlightBreaches"; --no-monitor
                       leaves it out.

The map judges each drone against its flight that started last, so this new flight
replaces any earlier demo flight of DRN-0002 that still covers now (S2's alerts since
"Judge a drone against the flight that started last").

It needs DRN-0002's record from `make flight-demo` (registration, certificates,
insurance, inspection, cleared build), as the pre-flight gate asks for them. Nothing is
sent to any vehicle: the simulator is synthetic MAVLink, and the gateway only receives.

The gateway listens on the first free UDP port from 14551 up, so a ground station
(QGroundControl and others listen on 14550) does not take the simulator's packets.
"""

from __future__ import annotations

import argparse
import importlib.util
import math
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Reuse the flight demo's stack client, record and authorisation.
_spec = importlib.util.spec_from_file_location(
    "flight_demo", ROOT / "tools/flight-demo/flight.py"
)
flight_demo = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
_spec.loader.exec_module(flight_demo)  # type: ignore[union-attr]

# tools/mavlink-sim/sim.py: drone N circles BASE at 150 + 60 N metres, at 40 + 15 N metres
# above take-off. DRN-0002 is system id 2: a 270 m circle at 70 m.
SIM_BASE = (17.4401, 78.3489)  # lat, lon
SIM_RADIUS_M = {1: 210.0, 2: 270.0, 3: 330.0}
SIM_HEIGHT_M = {1: 55.0, 2: 70.0, 3: 85.0}
DRONE, SYSID = flight_demo.DRONE, 2

FLIGHT_HALF_M = SIM_RADIUS_M[SYSID] + 60  # the planned area: the circle with a margin
PERMIT_HALF_M = SIM_RADIUS_M[SYSID] + 180  # the permit: wider than the plan
FLIGHT_CEILING_M = SIM_HEIGHT_M[SYSID] + 20
PERMIT_CEILING_M = 120


def square(centre: tuple[float, float], half_m: float) -> dict[str, Any]:
    lat, lon = centre
    dlat, dlon = half_m / 111_320, half_m / (111_320 * math.cos(math.radians(lat)))
    ring = [
        [lon - dlon, lat - dlat],
        [lon + dlon, lat - dlat],
        [lon + dlon, lat + dlat],
        [lon - dlon, lat + dlat],
    ]
    ring.append(ring[0])
    return {
        "type": "Polygon",
        "coordinates": [[[round(x, 7), round(y, 7)] for x, y in ring]],
    }


def ts(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def record(stack: Any, minutes: int) -> str:
    """A granted permit and an authorised flight for DRN-0002 that fit the simulator."""
    now = datetime.now(UTC).replace(microsecond=0)
    flight = f"FLT-MAP-{now:%Y%m%d-%H%M%S}"
    permit = f"AUTH-{flight}"
    hours = max(1, math.ceil(minutes / 60))
    print(
        f"Record {flight} for {DRONE}: yellow zone, area +/-{FLIGHT_HALF_M:g} m, ceiling {FLIGHT_CEILING_M:g} m"
    )
    print(f"  permit {permit}: +/-{PERMIT_HALF_M:g} m, ceiling {PERMIT_CEILING_M} m")
    stack.act(
        "requestFlightAuthorisation",
        {
            "authorisationId": permit,
            "zone": "YELLOW",
            "area": square(SIM_BASE, PERMIT_HALF_M),
            "ceilingM": PERMIT_CEILING_M,
            "windowStart": ts(now - timedelta(minutes=5)),
            "windowEnd": ts(now + timedelta(hours=hours, minutes=30)),
        },
    )
    stack.act(
        "recordPermissionGranted",
        {"authorisationId": permit, "permissionRef": f"DEMO-{permit}"},
    )
    stack.act(
        "planFlight",
        {
            **flight_demo.PLAN,
            "flightId": flight,
            "purpose": "Operations map demo (simulated drones)",
            "plannedStart": ts(now),
            "plannedEnd": ts(now + timedelta(hours=hours)),
            "plannedCeilingM": FLIGHT_CEILING_M,
            "plannedZone": "YELLOW",
            "plannedArea": square(SIM_BASE, FLIGHT_HALF_M),
        },
    )
    stack.act("attachAuthorisation", {"flightId": flight, "authorisationId": permit})
    if not flight_demo.authorise(stack, "Request", flight, permit):
        sys.exit("refused: run `make flight-demo` first to complete DRN-0002's record")
    return flight


def running_gateways() -> list[str]:
    """MAVLink gateways already running here, as "pid name" lines (by process name, so
    this script's own --gateway argument does not count)."""
    found = subprocess.run(
        ["pgrep", "-lx", "mavlink-gateway"], capture_output=True, text=True, check=False
    )
    return [line for line in found.stdout.splitlines() if line.strip()]


def refuse_if_running() -> None:
    """Two gateways log in to the broker with the same client id and keep taking the
    connection from each other, and two simulators send the same drones from two places."""
    others = running_gateways()
    if others:
        listing = "\n".join(f"  {line}" for line in others)
        sys.exit(
            f"A MAVLink gateway is already running:\n{listing}\n"
            "Stop it first (Ctrl-C in its terminal, or `pkill -f bin/mavlink-gateway`), then run the demo again."
        )


def free_udp_port(start: int) -> int:
    for port in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.bind(("0.0.0.0", port))
            except OSError:
                continue
            return port
    sys.exit(f"no free UDP port from {start}")


def relay(stream: Any, name: str = "gateway") -> None:
    for line in stream:
        print(f"  {name}: {line.rstrip()}")


def start_gateway(binary: str, vehicles: str, port: int) -> subprocess.Popen[str]:
    gateway = subprocess.Popen(
        [binary, "-listen", f":{port}", "-vehicles", vehicles, "-rate-hz", "1"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + 20
    assert gateway.stdout is not None
    while time.monotonic() < deadline:
        line = gateway.stdout.readline()
        if not line:
            break
        print(f"  gateway: {line.rstrip()}")
        if "reading MAVLink" in line:
            # Keep showing what it says (its stats every 30 s, any broker trouble).
            threading.Thread(target=relay, args=(gateway.stdout,), daemon=True).start()
            return gateway
    gateway.terminate()
    sys.exit(
        "the gateway did not start: see its output above (S2 up? broker settings from the Makefile?)"
    )


def check_positions(stack: Any, wait_s: float = 20) -> None:
    """Wait until every simulated drone has a fix in S2, as the map will show."""
    want = {f"DRN-000{n}" for n in SIM_RADIUS_M}
    deadline = time.monotonic() + wait_s
    seen: set[str] = set()
    while time.monotonic() < deadline:
        response = stack.client.get(
            "/v1/positions/CommercialDrone/latest",
            params={"within_s": 15},
            headers=stack.headers("operator"),
        )
        if response.status_code == 200:
            seen = {p["primary_key"] for p in response.json()["positions"]} & want
            if seen == want:
                print(f"  S2 has live positions for {', '.join(sorted(seen))}")
                return
        time.sleep(2)
    missing = ", ".join(sorted(want - seen)) or "?"
    print(
        f"  warning: no live position in S2 yet for {missing}; check the gateway's lines above"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument(
        "--token-url",
        default="http://localhost:8080/realms/s2/protocol/openid-connect/token",
    )
    parser.add_argument("--client-id", default="s2-cli")
    parser.add_argument("--gateway", default=str(ROOT / "bin/mavlink-gateway"))
    parser.add_argument("--vehicles", default="1=DRN-0001,2=DRN-0002,3=DRN-0003")
    parser.add_argument(
        "--port", type=int, default=14551, help="first UDP port to try for the gateway"
    )
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument(
        "--no-monitor", action="store_true", help="do not run the flight monitor"
    )
    args = parser.parse_args()
    sys.stdout.reconfigure(
        line_buffering=True
    )  # in order with the simulator's lines, also into a file

    refuse_if_running()  # before anything is recorded
    stack = flight_demo.Stack(args.api, args.token_url, args.client_id)
    flight = record(stack, args.minutes)

    port = free_udp_port(args.port)
    print(f"\nGateway on UDP {port}, three simulated drones for {args.minutes} min")
    gateway = start_gateway(args.gateway, args.vehicles, port)
    sim = subprocess.Popen(
        [
            "uv",
            "run",
            "tools/mavlink-sim/sim.py",
            "--drones",
            "3",
            "--target",
            f"127.0.0.1:{port}",
            "--seconds",
            str(args.minutes * 60),
        ],
        cwd=ROOT,
    )
    monitor = None
    try:
        check_positions(stack)
        if not args.no_monitor:
            monitor = subprocess.Popen(
                ["uv", "run", "tools/flight-monitor/monitor.py"],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            threading.Thread(
                target=relay, args=(monitor.stdout, "monitor"), daemon=True
            ).start()
        print(
            "\nOpen http://localhost:5173/map (any dev user, e.g. operator):\n"
            f"  Garuda-2 flies {flight}: inside its area and permit, below {FLIGHT_CEILING_M:g} m, no alert\n"
            "  Garuda-1 and Garuda-3 have no flight planned: a breach each"
            + (
                ""
                if args.no_monitor
                else ", recorded by the monitor within about 10 s\n"
                "  (Triage, queue openFlightBreaches)"
            )
            + "\n"
            "Ctrl-C stops the drones and the gateway."
        )
        sim.wait()
    except KeyboardInterrupt:
        pass
    finally:
        running = [p for p in (monitor, sim, gateway) if p is not None]
        for process in running:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
        for process in running:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        print(
            "\nStopped. The flight's track stays on record: replay it from the map or the flight's page."
        )


if __name__ == "__main__":
    main()
