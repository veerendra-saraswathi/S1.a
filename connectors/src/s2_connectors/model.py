"""One call, and the mappings every connector shares.

Both connectors describe test runs, link them to what they exercised, and close them
with a verdict. Those mappings live here so the two cannot drift: a run reported by a
bench and a run reported by a build pipeline become the same thing in S2.

Who does what follows the ontology. Objects and links are ordinary writes and need
`ontology-admin`, which `admin` holds. Verdicts and anomalies are governed actions,
requested by `operator`, and each carries a rationale naming the document it came from:
S2 shows that to an approver and keeps it in the audit log.

Every request is built through the typed S2 client (`ontology.py`, generated from the
packs by S2's s2-codegen: `make ontology-client`), with `plan()`: the request it would
send, not sent. A parameter or property the packs do not define, a missing required
one, or a value outside an enum fails when the plan is built, in the tests, rather than
as a 422 from S2 halfway through a submission.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from s2_connectors.ontology import UNSET, Request, TestRun, plan

ADMIN = "admin"
OPERATOR = "operator"

# Which step of the build gate a passed run of each kind earns. A unit run earns none:
# passing unit tests is what makes a build worth simulating, not evidence it flies. An
# actuator bench exercises a part, not the build, and a flight comes after clearance.
GATE_STAGE = {"SITL": "SIM_PASSED", "SIMULATION": "SIM_PASSED", "HILS": "BENCH_PASSED"}


@dataclass(frozen=True)
class Call:
    """One request a document becomes."""

    user: str
    method: str
    path: str
    body: dict[str, Any] | None = None
    idempotency_key: str | None = None
    headers: dict[str, str] | None = None
    tolerate_409: bool = False
    # A 403 here is the build gate holding, which is an answer, not a failure.
    tolerate_denied: bool = False


@dataclass(frozen=True)
class Anomaly:
    """One flagged window in a run."""

    anomalyId: str
    title: str
    severity: str
    detector: str | None = None
    faultClass: str | None = None
    detectedAt: str | None = None
    durationS: float | None = None
    subsystemId: str | None = None
    rootCause: str | None = None

    @property
    def attributed(self) -> bool:
        """Whether the reporter named both a subsystem and a cause.

        The contracts require the two together, so one without the other cannot occur.
        Without them the anomaly is left OPEN for a person to attribute.
        """
        return bool(self.subsystemId and self.rootCause)


@dataclass(frozen=True)
class Run:
    """One test execution: what was exercised, against what, and how it came out."""

    testRunId: str
    name: str
    kind: str
    verdict: str
    startedAt: str
    endedAt: str | None = None
    bench: str | None = None
    verdictNote: str | None = None
    logUri: str | None = None
    buildId: str | None = None
    droneKey: str | None = None
    verifies: tuple[str, ...] = ()


def _given(value: Any) -> Any:
    """A value to patch, or UNSET to leave the property as it is."""
    return UNSET if value is None else value


def call(user: str, request: Request, *, tolerate_409: bool = False, tolerate_denied: bool = False) -> Call:
    """A planned request (ontology.plan), to be sent as `user`."""
    headers = {k: v for k, v in (request.headers or {}).items() if k != "Idempotency-Key"}
    return Call(
        user,
        request.method,
        request.path,
        request.body,
        idempotency_key=request.idempotency_key,
        headers=headers or None,
        tolerate_409=tolerate_409,
        tolerate_denied=tolerate_denied,
    )


def run_writes(run: Run) -> list[Call]:
    """Write the run, minus its verdict: create it once, then refresh its metadata.

    The run is created as RUNNING even when the reporter says it finished: `status` and
    `verdict` are `recordTestVerdict`'s to set, and writing them here would put a
    governed state into an ordinary write. The create is guarded by If-None-Match, as a
    build's is: a PUT replaces the whole object, so re-sending a report would put a
    closed run back to RUNNING and wipe its verdict, while the verdict request only
    replays and does not set it again. S2 answers 409 when the run exists, which here
    means "already recorded". The PATCH then merges the metadata and leaves status and
    verdict alone.
    """
    created = TestRun(
        test_run_id=run.testRunId,
        name=run.name,
        kind=run.kind,
        status="RUNNING",
        bench=run.bench,
        started_at=run.startedAt,
        ended_at=run.endedAt,
        log_uri=run.logUri,
    )
    return [
        call(ADMIN, plan(lambda o: o.test_run.create(created)), tolerate_409=True),
        call(
            ADMIN,
            plan(
                lambda o: o.test_run.patch(
                    run.testRunId,
                    name=run.name,
                    kind=run.kind,
                    bench=_given(run.bench),
                    started_at=_given(run.startedAt),
                    ended_at=_given(run.endedAt),
                    log_uri=_given(run.logUri),
                )
            ),
        ),
    ]


def run_links(run: Run) -> list[Call]:
    """Link the run to the build it tested, the drone it ran on and what it verifies."""
    key = run.testRunId
    requests = []
    if run.buildId:
        requests.append(plan(lambda o: o.test_run.link_tests_build(key, run.buildId)))
    if run.droneKey:
        requests.append(plan(lambda o: o.test_run.link_ran_on(key, run.droneKey)))
    requests += [plan(lambda o, req=req: o.test_run.link_verifies(key, req)) for req in run.verifies]
    return [call(ADMIN, r) for r in requests]


def raise_anomaly(run: Run, anomaly: Anomaly, source: str) -> Call:
    request = plan(
        lambda o: o.actions.raise_anomaly(
            anomaly_id=anomaly.anomalyId,
            test_run_id=run.testRunId,
            title=anomaly.title,
            severity=anomaly.severity,
            detector=anomaly.detector,
            fault_class=anomaly.faultClass,
            detected_at=anomaly.detectedAt,
            duration_s=anomaly.durationS,
            rationale=f"Raised from {source}.",
            idempotency_key=f"{run.testRunId}:raiseAnomaly:{anomaly.anomalyId}",
        )
    )
    # Re-submitting a report finds the anomaly already there. S2 answers 409 and
    # changes nothing, which is the right outcome, not a failure.
    return call(OPERATOR, request, tolerate_409=True)


def attribute_anomaly(anomaly: Anomaly, source: str) -> Call:
    assert anomaly.subsystemId and anomaly.rootCause  # attributed: the contract requires both
    request = plan(
        lambda o: o.actions.attribute_anomaly(
            anomaly_id=anomaly.anomalyId,
            subsystem_id=anomaly.subsystemId,
            root_cause=anomaly.rootCause,
            rationale=f"Attributed from {source}.",
            idempotency_key=f"{anomaly.anomalyId}:attributeAnomaly:{anomaly.subsystemId}",
        )
    )
    return call(OPERATOR, request)


def record_verdict(run: Run, source: str) -> Call:
    request = plan(
        lambda o: o.actions.record_test_verdict(
            test_run_id=run.testRunId,
            verdict=run.verdict,
            note=run.verdictNote,
            rationale=f"Recorded from {source}.",
            # The verdict is part of the key, so a reporter that corrects a verdict sends a
            # new request rather than replaying the old one.
            idempotency_key=f"{run.testRunId}:recordTestVerdict:{run.verdict}",
        )
    )
    return call(OPERATOR, request)


def advance_build(run: Run, source: str) -> Call | None:
    """Ask for the gate step a passed run earns, or nothing when it earns none.

    Whether the step is taken is the policy's call. A HILS pass on a build that has not
    passed simulation is refused, and so is a second run asking for a step the build
    already holds; S2 answers 403 with the reason, and the submission reports it and
    carries on. The run's verdict has been recorded either way.
    """
    stage = GATE_STAGE.get(run.kind)
    if stage is None or run.verdict != "PASS" or not run.buildId:
        return None
    build_id = run.buildId
    request = plan(
        lambda o: o.actions.advance_build(
            build_id=build_id,
            stage=stage,
            test_run_id=run.testRunId,
            note=f"{run.testRunId} passed.",
            rationale=f"Advanced from {source}.",
            # One request per build, stage and run: a re-submitted document replays, and a
            # different run asking for the same step is a new request the policy answers.
            idempotency_key=f"{build_id}:advanceBuild:{stage}:{run.testRunId}",
        )
    )
    return call(OPERATOR, request, tolerate_denied=True)
