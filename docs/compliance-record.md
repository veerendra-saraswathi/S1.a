# The compliance record

**Status:** Built, C0 to C4 done 2026-11-30 (proposed 2026-11-29). The regulatory rules stay `TO_CONFIRM` until a qualified person checks them against the official text.

## Decision

Make the civil-aviation compliance record the spine of Samanvaya's drone ontology. Every aircraft, pilot, permission, flight and maintenance action is a first-class object, linked to the engineering record S1.a already keeps. Before a flight, one governed action answers **"is this flight legal, and can we prove it?"**, and the answer is kept with its evidence.

Three choices carry it:

1. **A new ontology pack, `flight-compliance`.** It sits in S1.a beside `drone-engineering` and requires both that pack and S2's `core-fleet`. It holds the record: registrations, certificates, insurance, permissions, flights, maintenance and occurrences.
2. **The regulations live in a separate regulatory profile, not in the ontology.** Each rule is a versioned Rego rule, and each rule carries:
   - the text it implements
   - its source
   - the date it was last reviewed, and who reviewed it

   India is the first profile. The ontology stays the same in every country; only the profile changes.
3. **A pre-flight gate, `authoriseFlight`.** It works like the build gate. The policy reads the aircraft, pilot, build, insurance and permission the request names, through `policy_context`. It then allows the flight, or refuses it with every unmet rule as a reason. Either way the decision is audited.

## Why

A civilian operator is judged on compliance. Customers, insurers and the regulator each ask some form of the same question:

- was this aircraft registered, certified and insured on the day?
- was this pilot certified for this aircraft?
- was the airspace permission in place?
- was the software it flew cleared?
- what happened on the flight, and what was done about it?

Today that answer is assembled by hand from portals, spreadsheets and e-mail. S1.a already makes the engineering half of it a query: requirement, build, test run, clearance. The compliance record adds the operational half and joins the two at the flight.

This matters more to a civilian drone company than a general-purpose operating picture does. It is what keeps the company flying, insured and selling.

## What the record holds

```mermaid
flowchart LR
    TC[TypeCertificate] -- certifies --> D[CommercialDrone]
    REG[AircraftRegistration] -- registers --> D
    INS[InsurancePolicy] -- covers --> D
    PC[PilotCertificate] -- heldBy --> P[RemotePilot]
    F[Flight] -- flownBy --> D
    F -- pilotedBy --> P
    F -- authorisedBy --> FA[FlightAuthorisation]
    F -- flewBuild --> B[SoftwareBuild]
    F -- flownFor --> M[InspectionMission]
    O[Occurrence] -- occurredOn --> F
    AL[FlightAlert] -- alertOn --> F
    AL -- raisedFor --> D
    MR[MaintenanceRecord] -- maintains --> D
    MR -- recordsWork --> WO[WorkOrder]
    O -. may open .-> WO
```

Link names are the pack's (`ontologies/flight-compliance/pack.yaml`); each has a reverse name for reading the other way, such as a drone's `flights` or a pilot's `pilotCertificates`.

| Object type | What it records | Key properties |
|---|---|---|
| `AircraftRegistration` | The aircraft's registration and unique identification number (UIN) | `uin`, `category` (NANO, MICRO, SMALL, MEDIUM, LARGE), `status`, `issuedOn`, `document` (media) |
| `TypeCertificate` | Certification of a drone model | `certificateNo`, `model`, `issuedBy`, `validUntil`, `document` |
| `RemotePilot` | A person who flies for the company | `pilotId`, `name` (marked `pii`) |
| `PilotCertificate` | A remote pilot certificate (RPC) | `certificateNo`, `categories`, `issuedBy` (the training organisation), `validUntil` |
| `InsurancePolicy` | Third-party liability cover | `policyNo`, `insurer`, `coverAmount`, `validFrom`, `validUntil` |
| `FlightAuthorisation` | Permission for an area and time | `zone` (GREEN, YELLOW, RED), `permissionRef` (the official portal's reference), `area` (geoshape), `ceilingM`, `windowStart`, `windowEnd`, `status` |
| `Flight` | One flight, from plan to landing | `flightId`, `plannedStart`, `plannedEnd`, `plannedCeilingM`, `plannedZone`, `plannedArea` (its one geometry), `takeoffAt`, `landedAt`, `maxAltitudeM`, `status` |
| `FlightTrack` | The path a flight flew, from its drone's reported positions | `trackId`, `path` (LineString), `pointCount`, `firstAt`, `lastAt` |
| `MaintenanceRecord` | Work done on an aircraft | `kind`, `doneOn`, `doneBy`, `flightHoursAt` |
| `Occurrence` | An incident or accident | `severity`, `occurredAt`, `reportedToRegulatorOn`, `summary` |
| `FlightAlert` | A flying drone outside its plan or permit, or flying with none, as the flight monitor saw it (0.8.0) | `code`, `severity` (BREACH, WARNING), `status` (OPEN, CLOSED), `firstAt`, `lastAt`, `where`, `worstValue`, `acknowledged`, `openedBy` |
| `MonitorLease` | Which flight monitor may record alerts, and until when: one per tenant, `flight-monitor` (0.9.0) | `holder`, `renewedAt`, `expiresAt` |

Documents (certificates, policies, permissions) are stored as media references, so the evidence travels with the record.

### Actions

Every change goes through a governed action, with the same rules S2 applies everywhere: validated parameters, one policy decision and an audited result.

| Action | Who | Approval |
|---|---|---|
| `recordRegistration`, `recordTypeCertificate`, `recordPilotCertificate`, `recordInsurance` | compliance officer | a second person, so no one person both enters and checks a certificate |
| `requestFlightAuthorisation`, `recordPermissionGranted` | operations | none; the permission itself comes from the official portal |
| `authoriseFlight` | pilot or operations | the policy decides. Agents may not request it |
| `recordTrack`, `closeFlight`, `closeFlightWithExceedance` | the flight closer only, from telemetry (`tools/close-flight`, service account `s1a-closer`) | none. The policy compares what was flown with the authorised ceiling and window; an exceedance can only close with the action that records its `Occurrence` |
| `openFlightAlert`, `openDroneAlert`, `closeFlightAlert` | the flight monitor only, from telemetry (`tools/flight-monitor`, service account `s1a-monitor`) | none. `monitor.rego` lets only `flight-monitor` run them, fixes each code's severity, and opens an alert once and closes only an open one. The monitor must hold the `MonitorLease` |
| `startMonitorLease`, `holdMonitorLease` | the flight monitor only | none. `monitor.rego`: a lease is renewed by its holder and taken by another monitor only once it has lapsed, at most 5 minutes at a time |
| `acknowledgeFlightAlert` | operations | none |
| `reportOccurrence`, `recordOccurrenceReported` | anyone / compliance officer | none / none |
| `recordMaintenance` | maintenance | none; it closes the `WorkOrder` it names |

C0 ships the actions that build the record: `recordRegistration`, `recordTypeCertificate`, `certifyAircraft`, `registerPilot`, `recordPilotCertificate`, `recordInsurance`, `coverAircraft`, `requestFlightAuthorisation`, `recordPermissionGranted` and `recordMaintenance`. Every action that enters a certificate, registration, policy or granted permission needs a second person. C1 adds `planFlight`, `attachAuthorisation` and `authoriseFlight`. C2 adds `closeFlight` and `closeFlightWithExceedance`. Reporting an occurrence by hand, and recording that it was reported to the authority, come later.

Reading `pii`-marked fields needs a `marking:pii` role. No dev-realm user holds it yet, so in the dev stack a pilot reads back without a name. Granting it to a compliance-officer role needs a change to S2's dev realm, and is still to do.

### The pre-flight gate (C1)

`authoriseFlight` names three keys: the flight, the drone and the pilot. It supplies no evidence. Through `policy_context` with `follow` (an S2 feature added for this), S2 shows the policy the flight with its build and permission; the drone with its registrations, type certificates, insurance, maintenance records, and subsystems with the anomalies against them; and the pilot with their certificates. `policies/s2/compliance/authorise.rego` assembles one flight case from that and asks the active profile. Before the rules, it refuses a request that isn't coherent: a flight that doesn't exist or isn't `PLANNED`, a drone or pilot other than the flight's own, or a record too large to read whole.

IN-MX-1 is a company rule, and these are the company's readings of it, set in `authorise.rego` beside their tests:

- A subsystem is flight-critical unless its kind is `PAYLOAD`.
- An anomaly is open unless its status is `DISMISSED` or `RESOLVED`. One with no status counts as open.
- Maintenance is overdue without an `INSPECTION` in the 90 days before take-off.

Two things the gate takes on trust for now, both written on the record:

- **The zone.** `plannedZone` is what the planner read from the official airspace map. Nothing checks it against the map yet.
- **The area is checked in PostGIS.** A yellow- or red-zone request names its permit (`authorisationId`), which must be the one attached to the flight. S2 answers `covered_by`: whether the flight's `plannedArea` lies inside the permit's `area` (`ST_CoveredBy`, a `policy_context` feature added for this). A missing area, a permit that isn't the flight's, or no answer counts as not inside.

`make flight-demo` walks one flight through: a commercial green-zone survey is refused under six rules, the evidence is entered (each certificate approved by a second person, the build cleared through the build gate), and the second request is authorised. Both decisions are in the audit chain.

### Closing a flight from telemetry (C2)

`tools/close-flight` (`make close-flight FLIGHT=...`) closes an `AUTHORISED` flight from its drone's telemetry. It reads two series from S2, height above the take-off point (`relativeAltitude`, the MAVLink gateway's `rel_alt_m`) and `armed`, from half an hour before the planned window to half an hour after. It splits them into sorties wherever the drone was back on the ground. It keeps the sorties that overlap the window and that no other closed flight of the same drone already holds: one sortie, one flight. It refuses to close a flight it can't see, meaning no height above 1 m, or height without the motors armed.

From the kept sorties it takes the take-off and landing times and the most height gained, and asks S2 to close the flight. `policies/s2/compliance/close.rego` compares them with the plan. Going above the ceiling, or taking off before or landing after the window, is an exceedance, and so is a plan it can't read. A flight with an exceedance can only close with `closeFlightWithExceedance`, which records the `Occurrence` in the same transaction. A flight without one can only close with `closeFlight`. No exceedance closes quietly.

Limits, written on the record:

- **Height is measured above the take-off point**, not above the ground under the aircraft. Over flat ground they agree; over a slope or a building they don't.
- **The closer has its own identity.** It signs in as the service account `s1a-closer` (client credentials, secret from `S1A_CLOSER_SECRET`), which alone holds `flight-closer`. `close.rego` lets only that role run `recordTrack`, `closeFlight` and `closeFlightWithExceedance`, so a person can't close a flight by hand, and the audit chain shows a service closed it. The account holds no `operator` role, so it can request nothing else: `close.rego` drops only that one baseline rule (S2's `common.deny_for_own_requester`), and every other policy keeps it. On a stack created before this, run `make dev-closer-client` in S2 once.
- **S2 computes the figures.** Both close actions name the drone. Their policy context asks S2 for the drone's height above take-off (`relativeAltitude`) from its own telemetry over three windows: the flight as claimed, the two minutes before take-off, and the two minutes after landing. `close.rego` judges the ceiling on S2's maximum. It refuses a close when the drone isn't the flight's, when take-off or landing is more than 1 s from S2's first and last points above 1 m, when the height differs from S2's by more than 0.5 m, or when S2 shows the drone airborne either side. It also refuses when S2 has no telemetry or can't summarise it. Whoever holds the closer's secret can no longer close a flight on made-up figures.
- **No telemetry either side counts as on the ground.** A drone that reported nothing in the two minutes before take-off or after landing passes those checks. S2 can't judge what was never reported, so a flight flown with its gateway off leaves no figures to judge at all.
- **The track and the area.** Before closing, the closer reads the drone's positions from take-off to landing (`GET .../positions`, added to S2 for this) and records them as a `FlightTrack` (`recordTrack`). Both close actions name the track. The policy checks that it belongs to the flight, and asks PostGIS whether it lies inside the flight's planned area: leaving it is an exceedance. A flight planned without an area, which only a green-zone flight can be, has none to leave. The closer checks the same thing itself, to choose the action and describe the occurrence, and S2's answer decides.
- **It cites the flight monitor's alerts.** The closer reads the `FlightAlert`s recorded on the flight (`alertOn`) that were open while it was airborne, allowing two of the monitor's checks (10 s) either side. It names them at the end of the `Occurrence`'s summary and lists them on its output. They don't choose the action: S2's policy judges on its own telemetry. If the monitor recorded a breach the close doesn't find, the closer closes the flight clean and prints the disagreement for a person to look at.

### Flight alerts in the air (A1–A5)

`tools/flight-monitor` (`make monitor`, and part of `make map-demo`) applies the operations map's rules to live drones, every 5 s, for the whole fleet. It reads each drone's newest position and height above take-off (S2's `GET /v1/timeseries/{type}/{property}/latest`), then each live drone's flights for today and their permits. It checks, against the flight that started last and covers now:

- **Breaches:** NO_FLIGHT, OUTSIDE_TIME, NOT_AUTHORISED, PERMIT_NOT_GRANTED, OUTSIDE_PERMIT_WINDOW, OUTSIDE_PERMIT_AREA and ABOVE_CEILING (the lower of the plan's and the permit's).
- **Warnings:** OUTSIDE_PLANNED_AREA, and NOT_REPORTING (only while a flight is planned for now).

A condition that holds at two checks in a row opens a `FlightAlert`. One gone for three checks closes it, with the last time it held and its worst value. On start, the monitor takes up the alerts S2 still holds open. The alerts appear in the triage queues `openFlightBreaches` and `openFlightWarnings`, where an operator acknowledges them, and on S2's map and replay. The flight closer cites them in the `Occurrence`, and the evidence bundle carries them.

An alert is advisory. S2 doesn't re-check it against its own telemetry, as it does a close. The flight's close stays the judgement on record. The monitor only reads telemetry and records alerts: nothing is sent to any vehicle. Why the rules run in a monitor and not in the browser or S2's engine: S2's ADR 0017.

**One monitor at a time (0.9.0).** Two monitors would each record the same condition, so a monitor must hold the tenant's `MonitorLease` to open or close an alert. S2 gives `monitor.rego` the lease through the actions' `policy_context`, and the policy refuses an alert from any other monitor. The holder renews the lease every 20 s for 60 s at a time. A second monitor reads the lease and stands by, asking for nothing, until it lapses: within a minute of the first one stopping, or at once when it stops with Ctrl-C and hands the lease over. The new holder takes up the alerts S2 still holds open, as on a restart. Each alert names the monitor that opened it (`openedBy`). A lease's times are the monitors' clocks, so its decisions re-run from their kept inputs. Monitors on two hosts whose clocks disagree by more than about 40 s could overlap, so keep their hosts in time.

**When no monitor runs (0.10.0).** With no monitor running, no alerts are recorded, and a quiet map would look the same as a safe one. So the triage queue `flightMonitorStopped` lists the lease once it is past its expiry, which is at most 60 s after the last monitor stopped (at once when it was stopped with Ctrl-C). S2's map shows "Monitor stopped" over its alerts while the queue lists it. The queue is judged by S2's clock and needs nothing running but S2.

Known limits: alerts are recorded about 10 s after a breach begins. The lease renewals add about 4,300 audit entries a day. Before any monitor has ever run in a tenant there is no lease, so the queue lists nothing.
### The evidence bundle (C4)

`tools/evidence/export.py` (`make evidence FLIGHT=...`) writes one flight's evidence to a zip. It signs in as an auditor, who must be cleared for every marking on the record, because a redacted entry can't be checked. The zip holds:

- **The flight's decisions.** Every audit entry for an action that names the flight: planned, refused, authorised, tracked, closed.
- **The evidence the gate saw.** Every object in those decisions' inputs is evidence: the registration, the type certificate, insurance, maintenance records, the pilot and their certificates, the permit, the build and the track. The zip carries every audit entry that wrote one of these objects, or linked it to the aircraft, with each execution's request and approval. So it shows who entered each piece of evidence and who checked it. The flight and its aircraft are the subjects. Their state as the gate saw it is in the inputs, so their own unrelated writes, such as the aircraft's position updates, are left out.
- **The inputs.** The exact input each decision was given. S2 now keeps it, append-only, under its SHA-256, and the decision's audit entry cites that digest, so the hash chain commits to what the policy saw (S2 `docs/architecture/audit-hash.md`).
- **The policies.** Each decision's audit entry names the revision of the policies that made it. A revision is the SHA-256 of the Rego, and S2 keeps every revision's modules, append-only. The bundle carries every revision its decisions cite. It also carries the Rego served at export, for decisions made before S2 recorded revisions.
- **The alerts.** The `FlightAlert`s recorded on the flight, with the audit entries that opened, closed and acknowledged them. What was seen in the air sits beside what the closer found afterwards.
- **The state at export.** The flight and its linked objects, and the chain's head and S2's own verification of it.
- **The anchor.** S2's action executor anchors each audit chain every few minutes. It writes the Merkle root of the chain's entry hashes to a bucket with S3 Object Lock, in compliance mode, so nobody can change or delete it before its retention ends. The exporter waits for an anchor that covers every bundled entry, then adds that anchor exactly as written, where it was written, and each entry's inclusion proof against it.

`tools/evidence/verify.py` (`make verify-evidence BUNDLE=...`) checks the zip without S2. It needs only the Python standard library, plus `opa` or Docker for the re-runs. It fails when:

- a file isn't listed in the manifest, or doesn't match its digest there;
- an audit entry doesn't re-hash. It computes the hash the way S2's database does, by reproducing PostgreSQL's `jsonb` text;
- two consecutive entries don't link;
- a cited input is missing or doesn't match its digest;
- a revision's modules don't hash to it, or a decision cites a revision the bundle lacks;
- re-running a decision gives a different outcome. It POSTs each kept input, byte for byte, to a policy engine that serves only the modules of that decision's own revision;
- an entry the anchor covers has no inclusion proof that reaches the anchor's root;
- the bundle's anchor differs from a copy fetched straight from the bucket;
- the anchor names the anchor before it, and its consistency proof doesn't show it extends that one.

`make verify-evidence` fetches that copy first (`tools/evidence/fetch_anchor.py`). It uses the reader's own credentials for the bucket, not S2, and refuses an anchor that isn't locked in compliance mode. The verifier then compares the bundle's anchor with that copy.

### The anchored history only grows

An inclusion proof places entries in one anchor. It says nothing about the anchors before it: an anchorer made to anchor a rewritten chain would still write a valid-looking root. Since S2's anchor format `s2-audit-anchor/2`, each anchor names the one before it and carries a consistency proof (RFC 9162 2.1.4) that its tree extends that one. This is the incremental proof of Crosby and Wallach's history tree, in about log2(n) hashes, without the chain.

`tools/evidence/check_history.py` (`make check-history`, and the last step of `make verify-evidence`) reads every anchor of the tenant straight from the bucket, with the reader's own credentials, and fails when:

- an anchor isn't locked in compliance mode, or its key holds more than one version, or a delete marker;
- an anchor's content disagrees with its key (another tenant, another size);
- an anchor names anything but the bucket's anchor before it, or its proof doesn't show it extends it;
- with `--bundle` or `--since`, the anchor you kept isn't in the bucket byte for byte.

When they all hold, every anchored entry is in every later anchor, unchanged. S2's database and its anchorer aren't trusted for it. Anchors written before format `/2` carry no link; with `S2=1` (`--s2`) the proof for each such gap comes from S2's `GET /v1/audit/consistency` and is checked against the two roots from the bucket, so S2 still isn't trusted.

Checked on the Compose stack (2026-12-02): FLT-DEMO-0010's bundle verified, its anchor of 13766 linked to the anchor of 13764, and all 13 anchors in the bucket, from 13703 to 13766, each extend the one before (12 links: 1 its own, 11 by S2's proof). FLT-DEMO-0009's anchor of 13713, kept since 2026-11-30, is in the bucket unchanged.

Limits, written on the record:

- **The anchor is only as independent as its bucket.** A proof shows that an entry was in the chain when the anchor was written, and the lock stops the anchor being changed. On the Compose stack, though, the bucket is S2's own object store on the same machine. In production it must sit in an account that S2's operators can't reach.
- **The history is checked only as far back as the bucket keeps it.** Anchors are locked for their retention (7 days on the Compose stack) and could be deleted after it. An auditor who keeps an anchor (every bundle has one) can check later history against it with `--since`; once the bucket has dropped it, `--s2` joins it to the oldest anchor still there.
- **Entries written after the last anchor** wait for the next one, a minute on the Compose stack. The exporter waits up to three minutes; past that, the verifier lists any entries it couldn't prove.
- **Decisions made before S2 recorded policy revisions** are re-run on the policies served at export, which may not be the ones that made them, and the verifier says so. Every later decision re-runs on its own revision, however the policies have changed since.
- **Documents are stored and bundled.** Certificates, permits and insurance policies are kept in S2's object store under their SHA-256 (`POST /v1/documents`). The record names each as `s2-document:sha256:<hex>`, and S2 refuses a record naming one that isn't stored. That reference goes through the recording action's parameters into the audit chain, so the anchored chain commits to the file's digest. The exporter puts each named file in the bundle (`documents/<sha256>`, with `documents/index.json`). The verifier fails a bundle that lacks one or whose bytes don't match. Rebuilding the manifest doesn't help, because the digest comes from the chain. The pilot's certificate is marked `pii`, like its property. Records entered before this (the demo's first ones) name no documents.
- **Decisions made before S2 kept inputs can't be re-run.** Their entries still re-hash. The verifier lists them.
- **The bundle holds personal data**, such as the pilot's record. It's handled like the record it came from, and `evidence/` is never committed.

## The regulatory profile

```
policies/s2/compliance/
  profile.rego            the active profile (India); allowed only when it finds no violation
  india.rego              one rule per requirement, each naming itself and its reason when unmet,
                          and `catalogue`: per rule, what it requires, its stricter reading, sources,
                          CONFIRMED or TO_CONFIRM, reviewed on, reviewed by
  india_test.rego         a passing and a failing case for every rule; no regulatory rule may claim CONFIRMED
```

The catalogue lives in the Rego beside the rules, not in a separate JSON file, so a rule and its source change in one reviewed commit and the tests can hold them to each other. `make test-compliance` runs the tests, using S2's pinned OPA image when `opa` is not installed, and CI runs them on every push. `make install-policy` copies the profile into an S2 checkout.

Every rule fails closed: a missing field or an unparseable date refuses the flight, and an empty case is refused by all seven rules. A rule's reason text must not read a field the case may lack: an undefined value there makes the whole violation undefined, and the rule would pass silently. Two more traps the tests cover: Rego orders values of different types, so `null <= 120` is true and every numeric comparison first checks for a number; and `not <field> in <set>` can fail open when the field is missing, so negations go through a positive helper (`not closed(a)`).

The rules are kept out of the ontology for three reasons:

- **They change.** India's rules have been amended in 2022 and 2023, and services have moved from the Digital Sky portal to eGCA. A rule change should be a reviewed policy commit with its tests, not an ontology migration.
- **Sources disagree.** Public summaries differ on whether nano drones need a UIN, on when a micro drone needs a certified pilot, and on when services moved to eGCA. Every rule therefore records its source and a status. A rule marked `TO_CONFIRM` is still enforced, using the stricter reading, and refusal messages name it as unconfirmed. The system never passes a flight because a rule was uncertain.
- **Other countries reuse the record.** Registration, pilot certification, operating permission, insurance and incident reporting exist in every civil regime. An EU or US profile is a new folder, not a new ontology.

### First rules for India, all `TO_CONFIRM` until checked against the official text

| Rule | Requirement as publicly summarised |
|---|---|
| IN-REG-1 | The aircraft has a registration with a UIN, and its status is active. Applied to nano drones too until the exemption is confirmed |
| IN-TC-1 | Its model holds a valid type certificate, unless the aircraft is nano |
| IN-RPC-1 | The pilot holds a valid remote pilot certificate for the aircraft's category. Required for commercial flights of micro drones and anything above 2 kg; until confirmed, required for every commercial flight above nano |
| IN-INS-1 | Third-party insurance is valid for the whole flight window, unless the aircraft is nano |
| IN-AIR-1 | A green-zone flight stays at or below 120 m above ground. A yellow- or red-zone flight needs a granted `FlightAuthorisation` whose area and window contain the flight |
| IN-SW-1 | The build installed on the aircraft is `CLEARED_FOR_FLIGHT` (S1.a's build gate). This is a company rule, not a regulatory one |
| IN-MX-1 | There is no open `Anomaly` against a flight-critical subsystem, and no maintenance is overdue. Also a company rule |

Before the first rule is marked `CONFIRMED`, a person qualified in Indian aviation law checks it against the official rule text. That is a step for the company, not for the software.

## Boundaries

- **No command path.** `authoriseFlight` produces a record, not a control. Nothing in S2 arms, blocks or commands an aircraft. Where the regulations require a permission check on the aircraft itself (India's No Permission, No Take-off), the aircraft and the official system do that. We record the permission's reference and check it.
- **Official portals stay the system of record for filings.** Registration, certificates and airspace permissions are applied for on the government portals. The record holds their references and documents. An integration with a portal API comes later, and only if one is published.
- **Not legal advice.** The profile encodes the company's reading of the rules, reviewed by a qualified person. It does not replace that review.
- **Personal data.** Pilot identities and certificates are personal data. They carry a `pii` marking, so only roles cleared for it can read them, and the profile records retention periods. India's data-protection law, the Digital Personal Data Protection Act 2023, applies.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Compliance properties on `CommercialDrone` (a UIN field, an insurance expiry) | No history: a renewal overwrites the old policy. A certificate shared by many aircraft can't be modelled. And the evidence for a past flight is lost |
| Rules written straight into the action's Rego, without sources or status | The rules are disputed and change. An unsourced rule can't be reviewed, and a wrong one fails silently |
| A separate off-the-shelf compliance tool | It can't see builds, test runs or telemetry, so the question still spans two systems. That is exactly the problem S1.a exists to remove |
| Leave compliance to the official portals alone | They hold filings, not the company's evidence that each flight met them, and they don't connect to engineering |

## Plan

| | Delivers | Done when |
|---|---|---|
| C0 | The `flight-compliance` pack and the India profile, every regulatory rule `TO_CONFIRM` with its source | Done 2026-11-30. `make apply-compliance` applies the pack to a live S2 (31 definitions, unchanged on a second apply), and `make test-compliance` passes 43 tests, a passing and a failing case for every rule. S2's OPA serves the profile and refuses an empty case under all seven rules |
| C1 | `authoriseFlight` behind the profile | Done 2026-11-30, green zone only. `make flight-demo` on the Compose stack: refused under IN-REG-1, IN-TC-1, IN-RPC-1, IN-INS-1, IN-SW-1 and IN-MX-1, then authorised once the record was complete. The refusal is in the audit chain with its reasons, and the chain verifies. 73 policy tests. Still to do: the `marking:pii` role, and the area check in PostGIS that yellow and red zones need (since done, below) |
| C2 | `closeFlight` from telemetry | Done 2026-11-30, without the track. On the Compose stack, ArduCopter SITL flew as DRN-0002 to 30 m. `FLT-DEMO-0002`, authorised to 25 m, closed with occurrence `OCC-FLT-DEMO-0002-1` ("reached 30.1 m against an authorised ceiling of 25 m"). `FLT-DEMO-0004`, authorised to 60 m, closed plainly. 88 policy tests. Needs S2's core-fleet 0.5.0 for the two series. Still to do: the track (since done, below) |
| C2b | The track and the area | Done 2026-11-30. S2 serves positions and answers `covered_by` in PostGIS. Yellow-zone flights under a ±300 m permit, on SITL as DRN-0002: `FLT-DEMO-0006`, planned at ±400 m, was refused under IN-AIR-1 with everything else in order. `FLT-DEMO-0005`, at ±150 m, was authorised, flew, recorded a 1,071-position track and closed plainly. `FLT-DEMO-0007`, at ±30 m, was authorised, flew outside it and closed with `OCC-FLT-DEMO-0007-1` ("its track left its planned area"). 98 policy tests. Needs S2 branch `flight-geometry` |
| C3 | Workshop views and triage rules | Done 2026-11-30. In S2's Workshop, `/aircraft/:key` shows an aircraft's registration, type certificates, insurance, inspection and open flight-critical anomalies, each valid, expiring or lapsed, with what expires next and what the gate will refuse on. `/flights/:key` shows a flight's plan beside what was flown, its occurrence, and its permit, planned area and track on a map. Pack 0.5.0 adds four Triage queues: insurance, type certificates and pilot certificates expiring within 30 days, and authorised flights whose window has ended (`flightsToClose`). They use S2's new relative dates, `{days_from_now: N}`. Checked in the browser on the Compose stack: `DRN-0002`'s page, `FLT-DEMO-0007` with its track outside its planned area, and `POL-DEMO-12` in the insurance queue. Needs S2 branch `compliance-views` |
| C4 | The evidence bundle | Done 2026-11-30. S2 now keeps every policy decision's input, append-only under its SHA-256, and cites it from the decision's audit entry. Audit entries expose what their hash covers, and the dev auditor holds `marking:pii`. `FLT-DEMO-0008` was planned and authorised in the yellow zone (±150 m under a ±300 m permit), refused a second authorisation, flown on SITL as DRN-0002 and closed plainly. Its bundle holds 33 audit entries: the flight's 6 decisions and the 27 that entered or approved its evidence. It also holds 9 kept inputs and 9 policy modules. `make verify-evidence` re-hashed every entry, checked 27 links and re-ran all 9 kept decisions under OPA with the same outcome, including the refusal's reason. Altering one refusal message in a copy's Rego made it fail on that decision. Offline, every one of the live chain's 13,694 entries re-hashed. 17 verifier tests. Needs S2 branch `evidence-inputs` |
| C4b | Anchoring the audit chain | Done 2026-12-01. S2's action executor checks each chain and anchors its Merkle root in an Object Lock bucket. It refuses a chain that no longer gives its last anchor's root, including one rewritten and re-hashed so that S2's own check still passes. S2 serves inclusion proofs. On the Compose stack, the first anchor covered all 13,703 entries; it is locked until 2026-12-07, and deleting it was refused. `FLT-DEMO-0008`'s bundle proved all 33 entries against it, including entries from 17 November, compared with the copy fetched from the bucket. 22 verifier tests. Needs S2 branch `audit-anchors` |
| C4c | The policies that made each decision | Done 2026-12-01. S2's OPA serves a bundle whose revision is the SHA-256 of its Rego, and each decision's audit entry records that revision. S2 keeps each revision's modules the first time it meets them, after checking them against the revision. `FLT-DEMO-0009` was authorised, then refused a second authorisation under revision `40094f6c`. The refusal's wording was changed (revision `a77f36e0`) and a third authorisation refused with the new wording. The wording was restored, giving `40094f6c` again, and the flight was flown and closed. Both refusals had the same kept input but different wording. All 10 of its decisions re-ran with the same outcome, each on its own revision, where re-running on the export-time policies would have failed one. 25 verifier tests. Needs S2 branch `policy-revisions` |
| C4d | The anchored history only grows | Done 2026-12-02. Each S2 anchor (format `s2-audit-anchor/2`) names the one before it with a consistency proof; `tools/evidence/check_history.py` walks the locked bucket and checks every link. On the Compose stack, 13 anchors from 13703 to 13766 proved append-only. Needs S2 at 21d4120 or later |
| C5 | The closer's own identity | Done 2026-12-02. The closer signs in as service account `s1a-closer`, holding `flight-closer` and no operator role. Pack 0.6.0 puts `recordTrack` under `close.rego`, which lets only that role run the three closing actions. On the Compose stack, simulated DRN-0002 flew FLT-DEMO-0010 to 55 m against a 60 m ceiling. It closed plainly, with both actions recorded as the service, and its bundle VERIFIED (4 of 4 decisions re-run). An operator's `recordTrack` was refused, and so was the closer's `groundDrone`. Needs S2 branch `flight-closer` |
| C6 | S2 computes the flight's figures | Done 2026-12-02. S2's `policy_context` gains `series`, summaries of an object's telemetry over windows the parameters give. Pack 0.7.0 adds `droneId` to both close actions and asks S2 for the drone's height over the claimed flight and two minutes either side. `close.rego` judges on S2's figures and refuses the closer's when they differ. On the Compose stack, FLT-DEMO-0011 (simulated DRN-0002, 55 m) was refused with a forged 30 m ("S2's telemetry shows 55 m") and then closed plainly. Its bundle VERIFIED, the refusal included (5 of 5 decisions re-run). 115 policy tests. Needs S2 branch `flight-figures` |
| C7 | Stored documents | Done 2026-12-02. S2 keeps documents under their SHA-256 (migration 0010, `POST/GET /v1/documents`, markings, a check against the digest on every read). Records may name only stored documents. The demo stores a labelled demo text for each record that takes one. Bundles carry the files, and the verifier checks them against the digests the chain names. On the Compose stack, insurance `POL-DEMO-14` was recorded with its document, and FLT-DEMO-0012's bundle VERIFIED with it (1 document, named by the chain). A copy with the document's `validUntil` changed and the manifest rebuilt FAILED. Needs S2 branch `stored-documents` |
| A1 | Flight alerts as records | Done 2026-12-06. Pack 0.8.0 adds `FlightAlert`, its links and the monitor's actions under `monitor.rego`; S2 adds the `s1a-monitor` account. Typed client regenerated |
| A2 | Latest reading for a whole fleet | Done 2026-12-06. S2 serves `GET /v1/timeseries/{type}/{property}/latest`, in one query, under the property's markings |
| A3 | The flight monitor | Done 2026-12-06. `tools/flight-monitor`, `make monitor`, started by `make map-demo`. Opens after two failing checks, closes after three clear ones, takes up open alerts on restart. Live: NO_FLIGHT breaches for Garuda-1 and Garuda-3 recorded and closed |
| A4 | The map and replay read recorded alerts | Done 2026-12-06. S2's map rings each drone by its worst open `FlightAlert`, and replay lights those open at its moment. The flight rules no longer run in the browser |
| A5 | The closer and the bundle cite alerts | Done 2026-12-07. On the Compose stack, `FLT-MAP-20261207-083807` (simulated DRN-0002 at 70 m against a 60 m ceiling) had ABOVE_CEILING recorded on it. It closed with `closeFlightWithExceedance`, and `OCC-FLT-MAP-20261207-083807-1` cites the alert. Its bundle carries the alert with its open and close entries, and VERIFIED. 10 closer tests (`make test-closer`) |
| A6 | Decision record and documents | S2 ADR 0017; this section; the Workshop README; the operations map specification v2.0 |
| A7 | One monitor at a time | Done 2026-12-07. Pack 0.9.0 adds `MonitorLease`, `startMonitorLease` and `holdMonitorLease`, and the alert actions name their monitor and are refused without the lease (`monitor.rego`, 157 policy tests). On the Compose stack, monitors A and B ran together: B stood by with no refusals while A recorded ABOVE_CEILING on `FLT-MAP-20261207-122216`. A was stopped mid-breach, B took the lease within a second, took up A's three open alerts and closed them after landing. No condition was recorded twice. The flight's bundle VERIFIED, 27 of 27 decisions re-run. 8 lease tests (`make test-monitor`) |
| A8 | Seeing that no monitor runs | Done 2026-12-07. Pack 0.10.0 adds the triage queue `flightMonitorStopped` over `MonitorLease` (`expiresAt` before now). S2's map shows "Monitor stopped" while it lists the lease. On the Compose stack, the queue was empty while a monitor ran. With the monitor killed at 18:15:35, the queue listed the lease 46 s later, and the open map showed the notice without a reload |

Later: an EU or US profile, and SORA-style risk assessments as a rule that larger operations must meet.

## Open questions

1. Which countries the company will operate in first, and so which profiles come after India.
2. Who in the company owns the rule review, and how often it runs.
3. Whether the official portals publish an API for permissions and certificates, and in what format the permission artefact comes.
4. The aircraft categories and kinds of operation the company actually flies. They decide which rules apply first.

## Sources consulted

Public summaries, used only to draft the rules. None replaces the official text.

- [Drone Rules 2021: Digital Sky, UIN and Pilot Certificates](https://productgrowth.in/insights/deeptech/drone-rules-2021-digital-sky-remote-pilot/)
- [Do You Need a Drone Licence in India? RPC Rules 2026](https://goxone.com/blog/drone-licence-india)
- [Drone Survey Permission in India: Digital Sky](https://datapkt.com/insights/drone-survey-permissions-india.html)
- [DGCA Drone Rules 2026: compliance guide](https://www.autoabode.com/blog/dgca-drone-rules-2026-compliance-guide-india)
- [Khaitan & Co: The Drone Rules 2021](https://khaitanco.com/thought-leaderships/The-Drone-Rules-2021-Giving-wings-to-the-drone-industry-in-India)
- [Ministry of Civil Aviation press release on the Drone Rules 2021](https://pib.gov.in/PressReleasePage.aspx?PRID=1757850)
