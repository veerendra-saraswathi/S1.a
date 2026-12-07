"""Two monitors, one lease: only the holder records alerts, and a standby takes over once the
lease lapses or is handed over.

make test-monitor
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from lease import LEASE_S, RENEW_S, Lease, lost_lease

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


class FakeS2:
    """The lease as S2 holds it, decided as monitor.rego decides it."""

    def __init__(self) -> None:
        self.lease: dict[str, Any] | None = None
        self.calls: list[str] = []

    def find(self, path: str) -> dict[str, Any] | None:
        assert path == "/v1/objects/MonitorLease/flight-monitor"
        return {"properties": dict(self.lease)} if self.lease else None

    def act(self, action: str, p: dict[str, Any]) -> tuple[int, list[str]]:
        self.calls.append(f"{action} {p['holder']}")
        if action == "startMonitorLease":
            if self.lease:
                return 403, ["the lease already exists: hold it with holdMonitorLease"]
        elif self.lease is None:
            return 403, ["no lease yet: start it with startMonitorLease"]
        elif self.lease["holder"] != p["holder"] and self.lease["expiresAt"] > p["at"]:
            return 403, [f"the lease is held by {self.lease['holder']} until {self.lease['expiresAt']}"]
        self.lease = {"holder": p["holder"], "renewedAt": p["at"], "expiresAt": p["until"]}
        return 200, []

    def alert_allowed(self, monitor: str) -> bool:
        return self.lease is not None and self.lease["holder"] == monitor


def lease(s2: FakeS2, holder: str, logs: list[str] | None = None) -> Lease:
    return Lease(s2, holder, (logs if logs is not None else []).append)


def test_the_first_monitor_starts_the_lease_and_takes_up_open_alerts() -> None:
    s2 = FakeS2()
    a = lease(s2, "mon-a")
    assert a.hold(T0)
    assert a.fresh  # take up S2's open alerts before checking
    assert s2.calls == ["startMonitorLease mon-a"]
    assert s2.alert_allowed("mon-a")


def test_the_holder_renews_only_when_due() -> None:
    s2 = FakeS2()
    a = lease(s2, "mon-a")
    a.hold(T0)
    a.fresh = False
    for s in range(5, RENEW_S, 5):
        assert a.hold(at(s))
    assert len(s2.calls) == 1
    assert a.hold(at(RENEW_S))
    assert s2.calls[-1] == "holdMonitorLease mon-a"
    assert not a.fresh  # a renewal is not a takeover


def test_a_second_monitor_stands_by_without_asking() -> None:
    s2 = FakeS2()
    a, logs = lease(s2, "mon-a"), []
    b = lease(s2, "mon-b", logs)
    a.hold(T0)
    for s in range(5, 40, 5):
        a.hold(at(s))
        assert not b.hold(at(s))
    assert not s2.alert_allowed("mon-b")
    assert all(c.endswith("mon-a") for c in s2.calls)  # B read the lease; it asked for nothing
    assert len([m for m in logs if "standing by" in m]) == 1


def test_the_standby_takes_over_once_the_lease_lapses() -> None:
    s2 = FakeS2()
    a, b = lease(s2, "mon-a"), lease(s2, "mon-b")
    a.hold(T0)  # then A stops renewing: it hung, or its host went down
    assert not b.hold(at(LEASE_S - 5))
    assert b.hold(at(LEASE_S))
    assert b.fresh
    assert s2.alert_allowed("mon-b") and not s2.alert_allowed("mon-a")


def test_the_old_holder_learns_it_lost_the_lease_when_it_renews() -> None:
    s2 = FakeS2()
    logs: list[str] = []
    a, b = lease(s2, "mon-a", logs), lease(s2, "mon-b")
    a.hold(T0)
    b.hold(at(LEASE_S + 1))
    assert not a.hold(at(LEASE_S + 2))
    assert not a.held
    assert any("lost the monitor lease" in m for m in logs)


def test_a_refused_alert_tells_the_monitor_it_lost_the_lease() -> None:
    s2 = FakeS2()
    a = lease(s2, "mon-a")
    a.hold(T0)
    reasons = ["monitor mon-a does not hold the lease; mon-b does"]
    assert lost_lease(reasons)
    a.lost(reasons)
    assert not a.held
    assert not lost_lease(["alert ALT-1 already exists"])


def test_stopping_hands_the_lease_over_at_once() -> None:
    s2 = FakeS2()
    a, b = lease(s2, "mon-a"), lease(s2, "mon-b")
    a.hold(T0)
    a.give_up(at(10))
    assert s2.lease is not None and s2.lease["expiresAt"] == s2.lease["renewedAt"]
    assert b.hold(at(11))


def test_two_runs_never_share_an_id() -> None:
    from lease import monitor_id

    assert monitor_id() != monitor_id()
