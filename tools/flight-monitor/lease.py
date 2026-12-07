"""One flight monitor per tenant: the monitor records alerts only while it holds S2's
MonitorLease (flight-monitor), and policies/s2/compliance/monitor.rego refuses an alert
from any monitor that does not.

The holder renews the lease every RENEW_S seconds for LEASE_S at a time. Another monitor
stands by, reading the lease, and asks for it only once it has lapsed (so a standby adds
no refusals to the audit log). On taking it, the new holder takes up the alerts S2 still
holds open, as on a restart. A monitor stopping with Ctrl-C gives the lease up at once.

Standard library only: the S2 calls are passed in. Nothing here sends anything to a vehicle.
"""

from __future__ import annotations

import os
import secrets
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

LEASE = "flight-monitor"
LEASE_S = 60  # how long one renewal holds it
RENEW_S = 20  # how often the holder renews: two renewals can fail before it lapses


class Api(Protocol):
    def find(self, path: str) -> dict[str, Any] | None: ...

    def act(self, action: str, parameters: dict[str, Any]) -> tuple[int, list[str]]: ...


def monitor_id() -> str:
    """This run of the monitor: host, process and a random tag, so two runs never share one."""
    return f"{socket.gethostname().split('.')[0]}-{os.getpid()}-{secrets.token_hex(2)}"


def iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def lost_lease(reasons: list[str]) -> bool:
    """A refusal that means another monitor holds the lease, or no one does."""
    return any("does not hold the lease" in r or "no monitor holds the lease" in r for r in reasons)


@dataclass
class Lease:
    api: Api
    holder: str
    log: Callable[[str], None] = print
    lease_s: int = LEASE_S
    renew_s: int = RENEW_S
    held: bool = False
    fresh: bool = False  # just taken: S2's open alerts are still to be taken up
    _renewed: datetime | None = None
    _waiting_for: str | None = field(default=None, repr=False)  # last holder logged

    def hold(self, now: datetime) -> bool:
        """Whether this monitor holds the lease now. Renews it when due; asks for it once it
        has lapsed. On taking it, sets `fresh` until the caller has taken up the open alerts."""
        if self.held and self._renewed is not None and now - self._renewed < timedelta(seconds=self.renew_s):
            return True
        if not self.held:
            current = self.api.find(f"/v1/objects/MonitorLease/{LEASE}")
            props = current["properties"] if current else None
            if props and props["holder"] != self.holder and datetime.fromisoformat(props["expiresAt"]) > now:
                self._stand_by(props["holder"], props["expiresAt"])
                return False
            action = "holdMonitorLease" if props else "startMonitorLease"
        else:
            action = "holdMonitorLease"

        status, reasons = self.api.act(action, self._parameters(now, self.lease_s))
        if status == 200:
            if not self.held:
                self.fresh = True
                self.log(f"holding the monitor lease as {self.holder}")
            self.held, self._renewed, self._waiting_for = True, now, None
            return True
        was = self.held
        self.held = False
        if was:
            self.log(f"lost the monitor lease: {'; '.join(reasons)}")
        elif not any("held by" in r or "already exists" in r or "no lease yet" in r for r in reasons):
            self.log(f"could not take the monitor lease: {status} {'; '.join(reasons)}")
        return False

    def lost(self, reasons: list[str]) -> None:
        """S2 refused an alert because this monitor no longer holds the lease."""
        if self.held:
            self.log(f"lost the monitor lease: {'; '.join(reasons)}")
        self.held = False

    def give_up(self, now: datetime) -> None:
        """Hand the lease over at once (until = now), so a standby need not wait for it to lapse."""
        if self.held:
            self.api.act("holdMonitorLease", self._parameters(now, 0))
            self.held = False

    def _parameters(self, now: datetime, seconds: int) -> dict[str, Any]:
        return {
            "leaseId": LEASE,
            "holder": self.holder,
            "at": iso(now),
            "until": iso(now + timedelta(seconds=seconds)),
        }

    def _stand_by(self, holder: str, until: str) -> None:
        if self._waiting_for != holder:
            self.log(f"standing by: {holder} holds the monitor lease (until {until}, renewed while it runs)")
            self._waiting_for = holder
