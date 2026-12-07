# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""The flight monitor: records in S2, as FlightAlert objects, what live drones are doing that
their flight record does not allow.

    make monitor                                  # until Ctrl-C, against the local S2 stack
    uv run tools/flight-monitor/monitor.py --once # one check, then exit

Every few seconds (--interval, 5 s) it reads from S2, for the whole fleet at once, each
drone's newest position and height above take-off, then each live drone's flights for today
and their permits, and judges them with the operations map's rules (rules.py):

  NO_FLIGHT, OUTSIDE_TIME, NOT_AUTHORISED,        breaches
  PERMIT_NOT_GRANTED, OUTSIDE_PERMIT_WINDOW,
  OUTSIDE_PERMIT_AREA, ABOVE_CEILING
  OUTSIDE_PLANNED_AREA, NOT_REPORTING             warnings

A condition that holds at two checks in a row opens an alert (openFlightAlert, or
openDroneAlert for NO_FLIGHT, which has no flight to name), and one gone for three checks
in a row closes it (closeFlightAlert) with the last time it held and its worst figure:
metres above take-off for ABOVE_CEILING, seconds silent for NOT_REPORTING. NOT_REPORTING is
recorded only while the drone has a flight planned for now: a drone switched off with no
flight is not an alert. An operator acknowledges an alert in the Workshop.

One monitor per tenant records alerts: the one holding S2's MonitorLease (lease.py). It
renews the lease every 20 s for 60 s at a time. A second monitor started alongside stands
by, and takes over within a minute of the first one stopping; Ctrl-C hands it over at once.

On taking the lease it takes up the alerts S2 still holds OPEN, so a restart or a
takeover neither opens them again nor leaves them open for ever.

It signs in as its own service account (Keycloak client s1a-monitor, secret from
S1A_MONITOR_SECRET): only that account holds flight-monitor, the one role S2's policy
(policies/s2/compliance/monitor.rego) lets open or close an alert. It holds no operator
role, so it can request nothing else.

It only reads telemetry and records alerts. Nothing is sent to any vehicle.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent))

from lease import Lease, lost_lease, monitor_id
from rules import (
    Alert,
    Context,
    Fix,
    current_flight,
    flight_alerts,
    reporting_alerts,
    same_day,
)
from tracker import Close, Open, Tracker

DRONE = "CommercialDrone"
POSITIONS_WITHIN_S = 600  # a drone silent for longer has left the fleet's live picture
HEIGHT_WITHIN_S = 30  # an older height reading is no reading (as the map)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def when(value: str) -> datetime:
    return datetime.fromisoformat(value)


def log(message: str) -> None:
    print(f"{datetime.now().astimezone():%H:%M:%S} {message}", flush=True)


class S2:
    """S2's API, as the monitor's service account. The token is renewed before it expires."""

    def __init__(self, api: str, token_url: str, client_id: str, secret: str) -> None:
        self.client = httpx.Client(base_url=api, timeout=10)
        self.token_url, self.client_id, self.secret = token_url, client_id, secret
        self._token, self._renew_at = "", 0.0

    def _headers(self) -> dict[str, str]:
        if time.monotonic() >= self._renew_at:
            response = httpx.post(
                self.token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.secret,
                },
                timeout=10,
            )
            if response.status_code != 200:
                raise RuntimeError(
                    f"no token for client '{self.client_id}': {response.status_code} {response.text[:200]}\n"
                    "On a stack created before the monitor had its own identity, run `make dev-monitor-client` in S2."
                )
            body = response.json()
            self._token = body["access_token"]
            self._renew_at = time.monotonic() + max(
                10, body.get("expires_in", 300) - 30
            )
        return {"Authorization": f"Bearer {self._token}"}

    def get(self, path: str, **params: Any) -> Any:
        response = self.client.get(path, params=params, headers=self._headers())
        response.raise_for_status()
        return response.json()

    def find(self, path: str) -> dict[str, Any] | None:
        response = self.client.get(path, headers=self._headers())
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def act(self, action: str, parameters: dict[str, Any]) -> tuple[int, list[str]]:
        response = self.client.post(
            f"/v1/actions/{action}/apply",
            json={"parameters": parameters},
            headers=self._headers(),
        )
        if response.status_code == 200:
            return 200, []
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text[:200]
        reasons = detail.get("reasons") if isinstance(detail, dict) else None
        return response.status_code, [str(r) for r in reasons] if reasons else [
            str(detail)
        ]


# --------------------------------------------------------------------------- reading


def read_fleet(s2: S2) -> tuple[list[Fix], dict[str, float]]:
    """Every drone's newest position, and its height above take-off where recent."""
    positions = s2.get(f"/v1/positions/{DRONE}/latest", within_s=POSITIONS_WITHIN_S)
    as_of = when(positions["as_of"])
    fixes = [
        Fix(
            p["primary_key"],
            p["lon"],
            p["lat"],
            (as_of - when(p["time"])).total_seconds(),
            p.get("speed_mps"),
        )
        for p in positions["positions"]
    ]
    heights = s2.get(
        f"/v1/timeseries/{DRONE}/relativeAltitude/latest", within_s=HEIGHT_WITHIN_S
    )
    return fixes, {r["primary_key"]: r["value"] for r in heights["readings"]}


def read_context(s2: S2, drone: str, height: float | None, now: datetime) -> Context:
    """A drone's flights planned for today, and the permit each is authorised by."""
    flights = [
        f
        for f in s2.get(f"/v1/objects/{DRONE}/{drone}/links/flights")
        if same_day(f["properties"].get("plannedStart"), now)
    ]
    permits = {}
    for f in flights:
        linked = s2.get(f"/v1/objects/Flight/{f['primary_key']}/links/authorisedBy")
        permits[f["primary_key"]] = linked[0] if linked else None
    return Context(height, flights, permits)


def check(
    s2: S2, now: datetime
) -> tuple[list[tuple[Alert, tuple[float, float]]], dict[str, Context]]:
    """What holds now, for every live drone, with where it was."""
    fixes, heights = read_fleet(s2)
    seen: list[tuple[Alert, tuple[float, float]]] = []
    contexts: dict[str, Context] = {}
    for fix in fixes:
        context = read_context(s2, fix.key, heights.get(fix.key), now)
        contexts[fix.key] = context
        where = (fix.lon, fix.lat)
        flight = current_flight(context, now)
        for alert in reporting_alerts(fix):
            if flight is not None:  # silence matters during a planned flight
                seen.append(
                    (dataclasses.replace(alert, flight=flight["primary_key"]), where)
                )
        seen.extend((alert, where) for alert in flight_alerts(fix, context, now))
    return seen, contexts


# --------------------------------------------------------------------------- recording


def record(s2: S2, lease: Lease, action: Open | Close, contexts: dict[str, Context]) -> bool:
    """Ask S2 to record it. True once S2 holds it (including when it already did)."""
    if isinstance(action, Close):
        parameters: dict[str, Any] = {
            "alertId": action.alert_id,
            "monitorId": lease.holder,
            "lastAt": iso(action.last_at),
        }
        if action.worst is not None:
            parameters["worstValue"] = round(action.worst, 1)
        status, reasons = s2.act("closeFlightAlert", parameters)
        if lost_lease(reasons):
            lease.lost(reasons)
            return False
        done = status == 200 or any(
            "only an OPEN alert" in r or "does not exist" in r for r in reasons
        )
        if status == 200:
            log(
                f"closed {action.alert_id}"
                + (f" (worst {action.worst:.1f})" if action.worst is not None else "")
            )
        elif not done:
            log(f"could not close {action.alert_id}: {status} {'; '.join(reasons)}")
        return done

    a = action.alert
    parameters = {
        "alertId": action.alert_id,
        "monitorId": lease.holder,
        "droneId": a.key,
        "code": a.code,
        "severity": a.severity,
        "message": a.message,
        "firstAt": iso(action.first_at),
    }
    if action.where is not None:
        parameters["where"] = {"type": "Point", "coordinates": list(action.where)}
    if a.code == "NO_FLIGHT":
        name = "openDroneAlert"
    else:
        name = "openFlightAlert"
        parameters["flightId"] = a.flight
        permit = contexts.get(a.key, Context(None)).permits.get(a.flight or "")
        if permit:
            parameters["permitId"] = permit["primary_key"]
    status, reasons = s2.act(name, parameters)
    if lost_lease(reasons):
        lease.lost(reasons)
        return False
    done = status == 200 or any("already exists" in r for r in reasons)
    if status == 200:
        log(f"opened {action.alert_id} {a.severity}: {a.message}")
    elif not done:
        log(f"could not open {action.alert_id}: {status} {'; '.join(reasons)}")
    return done


def reconcile(s2: S2, tracker: Tracker, now: datetime) -> int:
    """Take up the alerts S2 still holds OPEN."""
    taken, after = 0, None
    while True:
        page = s2.get(
            "/v1/objects/FlightAlert", limit=1000, **({"after": after} if after else {})
        )
        for o in page:
            p = o["properties"]
            if p.get("status") != "OPEN":
                continue
            alert = Alert(
                p["droneId"],
                p["code"],
                p["severity"],
                p.get("message", ""),
                p.get("flightId"),
                p.get("worstValue"),
            )
            tracker.restore(o["primary_key"], alert, when(p["firstAt"]), now)
            taken += 1
        if len(page) < 1000:
            return taken
        after = page[-1]["primary_key"]


# --------------------------------------------------------------------------- main


def run_once(s2: S2, lease: Lease, tracker: Tracker) -> None:
    """One check, if this monitor holds the lease."""
    now = datetime.now(UTC)
    if not lease.hold(now):
        tracker.reset()  # standing by: whoever holds the lease keeps the alerts
        return
    if lease.fresh:
        tracker.reset()
        log(f"{reconcile(s2, tracker, now)} alert(s) still open in S2, taken up")
        lease.fresh = False
    seen, contexts = check(s2, now)
    for action in tracker.check(seen, now):
        if not lease.held:
            tracker.reset()
            return
        if record(s2, lease, action, contexts):
            tracker.recorded(action)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument(
        "--token-url",
        default="http://localhost:8080/realms/s2/protocol/openid-connect/token",
    )
    parser.add_argument("--client-id", default="s1a-monitor")
    parser.add_argument(
        "--interval", type=float, default=5.0, help="seconds between checks"
    )
    parser.add_argument("--once", action="store_true", help="one check, then exit")
    args = parser.parse_args()

    s2 = S2(
        args.api,
        args.token_url,
        args.client_id,
        os.environ.get("S1A_MONITOR_SECRET", "s1a-monitor-dev-secret"),
    )
    tracker = Tracker()
    lease = Lease(s2, monitor_id(), log)
    try:
        s2.get("/v1/objects/FlightAlert", limit=1)
    except (httpx.HTTPError, RuntimeError) as error:
        sys.exit(f"cannot reach S2 at {args.api}: {error}")
    log(
        f"flight monitor {lease.holder}: checking every {args.interval:g} s while it holds the monitor lease. "
        "It reads telemetry and records alerts; nothing is sent to any vehicle."
    )
    failing = False
    try:
        while True:
            started = time.monotonic()
            try:
                run_once(s2, lease, tracker)
                if failing:
                    log("S2 reachable again")
                failing = False
            except (httpx.HTTPError, RuntimeError) as error:
                if not failing:
                    log(f"check failed, will retry: {error}")
                failing = True
            if args.once:
                break
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass
    stop(lease, tracker)


def stop(lease: Lease, tracker: Tracker) -> None:
    """Hand the lease over, leaving the open alerts in S2 for whoever takes it next."""
    holding = lease.held
    try:
        lease.give_up(datetime.now(UTC))
    except (httpx.HTTPError, RuntimeError):
        pass  # it lapses within a minute anyway
    if holding:
        log(f"stopped; lease handed over, {tracker.open_count()} alert(s) left open in S2 for the next holder")
    else:
        log("stopped")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
