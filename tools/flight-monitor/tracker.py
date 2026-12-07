"""When the monitor opens and closes an alert: a condition must hold for OPEN_AFTER checks in
a row to open one, and be gone for CLOSE_AFTER checks in a row to close it, so one odd
reading neither raises an alert nor ends one.

An alert is one condition on one drone: (drone, code, flight). The tracker only decides;
monitor.py records what it decides in S2 (openFlightAlert, openDroneAlert,
closeFlightAlert) and tells the tracker what was recorded. What S2 has not taken yet is
offered again at the next check, so a broken connection loses nothing.

Standard library only. Nothing here sends anything to a vehicle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from rules import Alert

OPEN_AFTER = 2
CLOSE_AFTER = 3

Identity = tuple[str, str, str | None]  # drone, code, flight


def identity(alert: Alert) -> Identity:
    return (alert.key, alert.code, alert.flight)


def alert_id(drone: str, code: str, first_at: datetime) -> str:
    return f"ALT-{drone}-{code}-{first_at.astimezone(UTC):%Y%m%dT%H%M%SZ}"


@dataclass
class Open:
    """Record a new alert."""

    alert_id: str
    alert: Alert
    first_at: datetime
    where: tuple[float, float] | None  # lon, lat at the first failing check


@dataclass
class Close:
    """Record that an alert's condition has ended."""

    alert_id: str
    last_at: datetime  # the last check at which the condition still held
    worst: float | None


@dataclass
class _Entry:
    alert: Alert
    first_at: datetime
    where: tuple[float, float] | None
    last_at: datetime
    failing: int = 1  # checks in a row that saw it
    clear: int = 0  # checks in a row that did not, once open
    worst: float | None = None
    alert_id: str | None = None  # set once open
    recorded: bool = False  # S2 holds it

    def see(self, alert: Alert, now: datetime) -> None:
        self.failing += 1
        self.clear = 0
        self.last_at = now
        if alert.value is not None:
            self.worst = (
                alert.value if self.worst is None else max(self.worst, alert.value)
            )


@dataclass
class Tracker:
    open_after: int = OPEN_AFTER
    close_after: int = CLOSE_AFTER
    _active: dict[Identity, _Entry] = field(default_factory=dict)
    _closing: dict[str, Close] = field(
        default_factory=dict
    )  # by alert id, until S2 takes it

    def restore(
        self, alert_id_: str, alert: Alert, first_at: datetime, now: datetime
    ) -> None:
        """An alert S2 still holds OPEN, from before a restart. If its condition has gone,
        it closes after close_after checks, as of the restart (when it was last known)."""
        self._active[identity(alert)] = _Entry(
            alert,
            first_at,
            None,
            last_at=max(first_at, now),
            failing=self.open_after,
            worst=alert.value,
            alert_id=alert_id_,
            recorded=True,
        )

    def check(
        self, seen: list[tuple[Alert, tuple[float, float] | None]], now: datetime
    ) -> list[Open | Close]:
        """One round of checks: what held now, and where each drone was. Returns what S2
        should record: new alerts, ended alerts, and anything it has not taken yet."""
        held = {identity(alert): (alert, where) for alert, where in seen}
        for ident, (alert, where) in held.items():
            entry = self._active.get(ident)
            if entry is None:
                self._active[ident] = _Entry(alert, now, where, now, worst=alert.value)
            else:
                entry.see(alert, now)
            entry = self._active[ident]
            if entry.alert_id is None and entry.failing >= self.open_after:
                entry.alert_id = alert_id(alert.key, alert.code, entry.first_at)

        for ident in [i for i in self._active if i not in held]:
            entry = self._active[ident]
            if entry.alert_id is None:  # never opened: one blip is not an alert
                del self._active[ident]
                continue
            entry.clear += 1
            if entry.clear >= self.close_after:
                del self._active[ident]
                close = Close(entry.alert_id, entry.last_at, entry.worst)
                if entry.recorded:
                    self._closing[entry.alert_id] = close
                # Never recorded: S2 never held it, so there is nothing to close.

        wanted: list[Open | Close] = [
            Open(e.alert_id, e.alert, e.first_at, e.where)
            for e in self._active.values()
            if e.alert_id is not None and not e.recorded
        ]
        wanted.extend(self._closing.values())
        return wanted

    def recorded(self, action: Open | Close) -> None:
        """S2 has taken it."""
        if isinstance(action, Close):
            self._closing.pop(action.alert_id, None)
            return
        for entry in self._active.values():
            if entry.alert_id == action.alert_id:
                entry.recorded = True

    def reset(self) -> None:
        """Forget everything: another monitor holds the lease, or this one has just taken it
        and takes up S2's open alerts afresh."""
        self._active.clear()
        self._closing.clear()

    def open_count(self) -> int:
        return sum(1 for e in self._active.values() if e.recorded)
