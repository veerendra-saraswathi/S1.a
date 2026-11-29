# Architecture

This document describes how S1.a is put together, how data moves through it, and where it stops and S2 begins. Parts that are planned and not yet built are marked.

## 1. Context

Project Samanvaya defines six product modules for a commercial drone company. Each produces data that the others need.

| Module | What it is | Civilian use | What it produces |
|---|---|---|---|
| M1 | Navigation without GNSS at night, on a Jetson-class computer | Inspection in tunnels, culverts, mines, under bridges and indoors; night search and rescue | Flight datasets, position estimates, flight trial results |
| M2 | Anomaly detection on hardware-in-the-loop (HILS) benches | Catching a faulty build on the bench before it flies | Pass/fail verdicts, anomaly windows, root-cause attributions |
| M3 | Generated aviation software documents (SRS, SDD, ICD, STP, STR) | The evidence a civil aviation regulator, a customer or an insurer asks for | Requirements and documents with traceability |
| M4 | Offline multi-agent software engineering platform | Engineering on sites where customer IP may not leave the building | Source code, builds, unit and SITL test reports |
| M5 | Multi-drone simulator on real GIS terrain | Rehearsing inspection, survey, delivery and response missions in civil airspace | Simulated missions and telemetry |
| M6 | Real-time visual twin of actuators and gimbals | Predictive maintenance of a commercial fleet | Fault classifications |

Every module is for civilian use only; the README's [Civilian use](../README.md#civilian-use) section lists what Samanvaya will not build.

S1.a is the integration layer. It does not implement the modules. It moves their outputs into S2 and defines the model they are stored in.

## 2. System view

```mermaid
flowchart TB
    subgraph Edge["Edge and lab"]
        M1[M1 navigation on the aircraft]
        M2[M2 HILS bench]
        M6[M6 actuator rig]
        M5[M5 simulator]
        M34[M3 and M4 engineering tools]
    end
    subgraph S1a["S1.a"]
        GW[mavlink-gateway]
        HC[bench connector]
        CC[can-gateway]
        BC[build connector]
        PACK[drone-engineering pack]
        SEED[seed-chain]
    end
    subgraph S2["S2"]
        MQ[MQTT broker]
        K[Kafka]
        TSDB[(TimescaleDB)]
        ENG[Ontology engine API]
        PG[(PostgreSQL and PostGIS)]
        OPA[OPA policies]
        AUD[(Audit chain)]
    end
    M1 -- MAVLink UDP --> GW
    M5 -- MAVLink UDP --> GW
    GW -- MQTT, contract v1 --> MQ --> K --> TSDB
    M2 -.-> HC --> ENG
    M2 -- candump -L --> CC
    M6 -- candump -L --> CC
    CC -- MQTT, contract v1 --> MQ
    M34 -.-> BC --> ENG
    PACK -- apply --> ENG
    SEED -- REST --> ENG
    ENG --> PG
    ENG --> OPA
    ENG --> AUD
    ENG -. reads timeseries .-> TSDB
```

## 3. Three loops at three speeds

The modules contain loops with very different timing. Only the slowest belongs inside S2.

| Loop | Latency budget | Runs on | Role of S1.a and S2 |
|---|---|---|---|
| Hard real-time: M1 position into the flight controller at 10 Hz or faster; M6 twin rendering within 20 ms | milliseconds | Aircraft computer, bench PC | None in the path. They receive a copy. |
| Soft real-time: fleet telemetry, bench alerts, operator screens | 0.1 to a few seconds | Lab network, MQTT, Kafka | S1.a gateways ingest; S2 stores and serves |
| Engineering: requirement, code, simulation, bench, flight clearance | minutes to weeks | S2 | S2 owns the state; S1.a defines the model |

**Design rule:** nothing in a control loop may wait on a gateway, the broker or S2. The MAVLink gateway enforces its half of this by being receive-only: it opens no path back to the vehicle.

## 4. Telemetry path

```mermaid
sequenceDiagram
    participant AP as Autopilot
    participant GW as mavlink-gateway
    participant MQ as MQTT broker
    participant BR as S2 mqtt-bridge
    participant K as Kafka
    participant DB as TimescaleDB
    AP->>GW: MAVLink frames, tens per second
    Note over GW: verify checksum, decode,<br/>keep latest value per metric
    GW->>MQ: one JSON message per drone per second
    MQ->>BR: topic s2/v1/tenant/CommercialDrone/key/telemetry
    Note over BR: validate against the contract,<br/>rejects go to a dead-letter topic
    BR->>K: s2.telemetry.raw, keyed by object
    K->>DB: readings and positions
```

Inside the gateway:

| Package | Responsibility |
|---|---|
| `internal/mavlink` | Frame sync for MAVLink v1 and v2, X.25 checksum with per-message seed, zero-extension of truncated v2 payloads, decoders for seven messages |
| `internal/telemetry` | Per-vehicle state, unit conversion, mapping of system id to S2 object key, building contract messages |
| `internal/mqtt` | Minimal MQTT 3.1.1 publisher, QoS 0, reconnect |
| `cmd/mavlink-gateway` | Flags, UDP receive loop, publish ticker, counters |

Telemetry is keyed by the object's natural key (tenant, object type, primary key), not by an internal id. A drone that is not yet registered in the ontology still has its readings stored, and they appear on the object once it exists. This is S2's decision (its ADR 0008); the gateway relies on it.

## 5. The ontology

The `drone-engineering` pack requires S2's `core-fleet` pack, which supplies `CommercialDrone`.

```mermaid
erDiagram
    Requirement }o--|| EngineeringDocument : specifiedIn
    Requirement }o--o{ Requirement : derivedFrom
    SoftwareBuild }o--o{ Requirement : implements
    TestRun }o--o{ Requirement : verifies
    TestRun }o--|| SoftwareBuild : testsBuild
    TestRun }o--|| CommercialDrone : ranOn
    Anomaly }o--|| TestRun : foundIn
    Anomaly }o--|| Subsystem : attributedTo
    Subsystem }o--|| CommercialDrone : installedOn
```

| Object type | Key states | Written by |
|---|---|---|
| `Requirement` | DRAFT, APPROVED, SUPERSEDED | M3 |
| `EngineeringDocument` | DRAFT, IN_REVIEW, BASELINED, SUPERSEDED | M3 |
| `SoftwareBuild` | BUILT, SIM_PASSED, BENCH_PASSED, CLEARED_FOR_FLIGHT, REJECTED | M4, build pipeline |
| `TestRun` | SCHEDULED, RUNNING, COMPLETED, ABORTED; verdict PASS, FAIL, INCONCLUSIVE | M1, M2, M4, M5 |
| `Anomaly` | OPEN, CONFIRMED, DISMISSED, RESOLVED | M2, M6, operators |
| `Subsystem` | none | Fleet engineering |

Because the links form a closed chain, questions become graph walks: from a requirement to every test run that verifies it; from an anomaly back through its test run and build to the requirements at risk.

## 6. Governed actions

State that matters changes only through named actions. S2 validates the parameters, asks its policy engine, and writes the edit and the audit entry in one transaction.

| Action | Effect | Approval | Agents |
|---|---|---|---|
| `recordTestVerdict` | Closes a test run with a verdict | No | No |
| `raiseAnomaly` | Creates an anomaly linked to its test run | No | No |
| `attributeAnomaly` | Confirms an anomaly, links the subsystem, records root cause | No | No |
| `baselineDocument` | Marks a document revision as the baseline | Yes | May propose |
| `advanceBuild` | Moves a build one step through the gate, naming the run that earned it | No | No |
| `clearBuildForFlight` | Releases a bench-passed build to fly | Yes, by a second person | No |
| `rejectBuild` | Marks a build as not to be used | No | No |

S2's baseline policy applies to all of them: requesting needs the `operator` role, approving needs the `approver` role, and the requester cannot approve their own request.

`advanceBuild` and `clearBuildForFlight` carry a policy of their own, `policies/s2/actions/build_gate.rego`, on top of the baseline. It holds the order `BUILT`, `SIM_PASSED`, `BENCH_PASSED`: a step is allowed only from the state before it, and clearance can be requested and approved only for a `BENCH_PASSED` build. S2 decides again at approval, so a build rejected while its clearance waited cannot be cleared by a late approval.

## 7. Deployment

| Component | Where it runs | Notes |
|---|---|---|
| mavlink-gateway | Ground station, bench PC, or beside the simulator | One static binary. One instance per MAVLink source network. |
| Ontology pack and seed | Applied once to an S2 engine | Idempotent; re-applying reports what changed. |
| S2 | On-premises, Docker Compose or Kubernetes with Helm | Module 4 requires zero internet dependency, so an offline install path for S2 is a requirement, not an option. It is not yet tested. |

## 8. Security boundaries

- The gateway is receive-only towards vehicles and write-only towards the broker.
- The tenant in the MQTT topic is only as trustworthy as the broker's access control. S2's local stack has none; production needs per-gateway credentials and topic ACLs.
- MAVLink 2 signatures are not verified. On an untrusted link, anyone who can send UDP to the gateway can inject telemetry.
- Flight software, datasets and trained models are proprietary to the operator. This repository holds the integration code and the generic model, not those assets.

## 9. Planned work

1. The CAN gateway on a real bench bus. It is built and run on recorded and simulated
   captures; live SocketCAN capture on Linux has not been exercised.
2. A PTP-disciplined clock for bench subsystems, for sub-millisecond agreement between
   them. The MAVLink gateway already stamps telemetry with source time (its README).
3. Durable orchestration of the build gate, from simulation to bench to an approval
   request.

The bench and build connectors and the build gate are built; see the connectors'
[README](../connectors/README.md). What the connectors wait on is a bench and a pipeline
to write the documents they read.
