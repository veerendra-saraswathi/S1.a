# Run with:  make test-compliance
#
# The gate as S2 calls it: the input carries the flight, drone and pilot from the
# record (policy_context, with follow), and the gate must assemble the case from them.
package s2.compliance.authorise_test

import rego.v1

import data.s2.compliance.authorise

operator := {"id": "u-operator", "type": "user", "roles": ["operator"], "tenant_id": "t1"}

obj(type, key, props) := {"object_type": type, "primary_key": key, "properties": props}

with_followed(o, f) := object.union(o, {"followed": f})

subsystem(id, kind, anomalies) := with_followed(obj("Subsystem", id, {"subsystemId": id, "kind": kind}), {"anomalies": anomalies})

anomaly(id, status) := obj("Anomaly", id, {"anomalyId": id, "status": status})

flight := object.union(
	with_followed(
		obj("Flight", "FLT-0001", {
			"flightId": "FLT-0001",
			"purpose": "Bridge survey",
			"commercial": true,
			"status": "PLANNED",
			"plannedStart": "2027-01-10T04:30:00Z",
			"plannedEnd": "2027-01-10T06:00:00Z",
			"plannedCeilingM": 100,
			"plannedZone": "GREEN",
		}),
		{
			"flewBuild": [obj("SoftwareBuild", "BLD-FC-2026.11.4", {"status": "CLEARED_FOR_FLIGHT"})],
			"authorisedBy": [],
		},
	),
	{"links": {"flownBy": ["DRN-0001"], "pilotedBy": ["PLT-0001"]}, "truncated": false},
)

drone := object.union(
	with_followed(
		obj("CommercialDrone", "DRN-0001", {"droneId": "DRN-0001", "model": "Garuda X4"}),
		{
			"registrations": [obj("AircraftRegistration", "REG-1", {"uin": "UA0000000001", "category": "SMALL", "status": "ACTIVE"})],
			"typeCertificates": [obj("TypeCertificate", "TC-0042", {"certificateNo": "TC-0042", "model": "Garuda X4", "validUntil": "2028-06-30"})],
			"insurancePolicies": [obj("InsurancePolicy", "POL-11", {"policyNo": "POL-11", "validFrom": "2026-04-01", "validUntil": "2027-03-31"})],
			"maintenanceRecords": [obj("MaintenanceRecord", "MX-1", {"kind": "INSPECTION", "doneOn": "2026-12-20"})],
			"subsystems": [
				subsystem("SUB-NAV", "NAVIGATION", [anomaly("AN-1", "RESOLVED")]),
				subsystem("SUB-CAM", "PAYLOAD", [anomaly("AN-2", "OPEN")]),
			],
		},
	),
	{"links": {}, "truncated": false},
)

pilot := object.union(
	with_followed(
		obj("RemotePilot", "PLT-0001", {"pilotId": "PLT-0001", "status": "ACTIVE"}),
		{"pilotCertificates": [obj("PilotCertificate", "PC-1", {"certificateNo": "RPC-7781", "categories": ["SMALL"], "validUntil": "2030-02-01"})]},
	),
	{"links": {}, "truncated": false},
)

request(ctx) := {
	"stage": "request",
	"actor": operator,
	"requested_by": operator.id,
	"requested_on_behalf_of": null,
	"action": {"api_name": "authoriseFlight", "version": 1, "requires_approval": false, "agent_access": "none"},
	"parameters": {"flightId": "FLT-0001", "droneId": "DRN-0001", "pilotId": "PLT-0001"},
	"target": obj("Flight", "FLT-0001", ctx.flight.properties),
	"context": ctx,
}

complete := request({"flight": flight, "drone": drone, "pilot": pilot})

# The complete request with one context object changed (objects merge, lists replace).
changed(name, patch) := request(object.union({"flight": flight, "drone": drone, "pilot": pilot}, {name: patch}))

rule_ids := {"IN-REG-1", "IN-TC-1", "IN-RPC-1", "IN-INS-1", "IN-AIR-1", "IN-SW-1", "IN-MX-1"}

# The profile rules a request is refused under.
rules_of(i) := {id | some r in authorise.deny with input as i; some id in rule_ids; startswith(r, id)}

# --- the complete flight -----------------------------------------------------------

test_complete_flight_is_authorised if {
	authorise.allow with input as complete
	count(authorise.deny) == 0 with input as complete
}

# --- the record, read through follow -----------------------------------------------

test_no_active_registration_is_refused if {
	i := changed("drone", {"followed": {"registrations": [obj("AircraftRegistration", "REG-0", {"uin": "UA0", "category": "SMALL", "status": "DEREGISTERED"})]}})
	"IN-REG-1" in rules_of(i)
	not authorise.allow with input as i
}

test_two_active_registrations_are_refused if {
	reg := obj("AircraftRegistration", "REG-1", {"uin": "UA0000000001", "category": "SMALL", "status": "ACTIVE"})
	"IN-REG-1" in rules_of(changed("drone", {"followed": {"registrations": [reg, reg]}}))
}

test_an_old_registration_beside_the_active_one_is_fine if {
	old := obj("AircraftRegistration", "REG-0", {"uin": "UA0", "category": "SMALL", "status": "DEREGISTERED"})
	reg := obj("AircraftRegistration", "REG-1", {"uin": "UA0000000001", "category": "SMALL", "status": "ACTIVE"})
	rules_of(changed("drone", {"followed": {"registrations": [old, reg]}})) == set()
}

test_type_certificate_for_another_model_is_refused if {
	rules_of(changed("drone", {"properties": {"model": "Garuda X6"}})) == {"IN-TC-1"}
}

test_no_pilot_certificate_is_refused if rules_of(changed("pilot", {"followed": {"pilotCertificates": []}})) == {"IN-RPC-1"}

test_no_insurance_is_refused if rules_of(changed("drone", {"followed": {"insurancePolicies": []}})) == {"IN-INS-1"}

test_above_the_green_ceiling_is_refused if rules_of(changed("flight", {"properties": {"plannedCeilingM": 150}})) == {"IN-AIR-1"}

test_no_zone_is_refused if {
	f := json.remove(flight, ["properties/plannedZone"])
	rules_of(request({"flight": f, "drone": drone, "pilot": pilot})) == {"IN-AIR-1"}
}

test_build_not_cleared_is_refused if {
	b := obj("SoftwareBuild", "BLD-FC-2026.11.3", {"status": "SIM_PASSED"})
	rules_of(changed("flight", {"followed": {"flewBuild": [b]}})) == {"IN-SW-1"}
}

test_no_build_is_refused if rules_of(changed("flight", {"followed": {"flewBuild": []}})) == {"IN-SW-1"}

# A yellow-zone flight under a granted permit that covers its window and ceiling. Whether
# its planned area lies inside the permit's is PostGIS's answer, in covered_by.
permit := {
	"object_type": "FlightAuthorisation",
	"primary_key": "AUTH-1",
	"properties": {
		"status": "GRANTED", "zone": "YELLOW", "ceilingM": 120,
		"windowStart": "2027-01-10T04:00:00Z", "windowEnd": "2027-01-10T08:00:00Z",
	},
	"links": {},
}

yellow(covered) := object.union(
	request({
		"flight": object.union(flight, {
			"properties": {"plannedZone": "YELLOW"},
			"followed": {"authorisedBy": [permit]},
			"covered_by": {"permit": covered},
		}),
		"drone": drone,
		"pilot": pilot,
		"permit": permit,
	}),
	{"parameters": {"authorisationId": "AUTH-1"}},
)

test_yellow_zone_inside_its_permit_is_authorised if {
	authorise.allow with input as yellow(true)
}

test_yellow_zone_outside_its_permit_is_refused if rules_of(yellow(false)) == {"IN-AIR-1"}

# No planned area, or PostGIS could not say: not inside.
test_yellow_zone_with_unknown_area_is_refused if rules_of(yellow(null)) == {"IN-AIR-1"}

test_yellow_zone_without_naming_the_permit_is_refused if {
	i := json.remove(yellow(true), ["parameters/authorisationId", "context/permit"])
	rules_of(i) == {"IN-AIR-1"}
}

test_naming_a_permit_not_attached_is_refused if {
	other := object.union(permit, {"primary_key": "AUTH-9"})
	i := object.union(yellow(true), {"context": {"permit": other}, "parameters": {"authorisationId": "AUTH-9"}})
	refused_because(i, "the permit named is not the one attached to this flight")
	"IN-AIR-1" in rules_of(i)
}

# --- IN-MX-1, as this company reads it ------------------------------------------------

test_open_anomaly_on_a_flight_critical_subsystem_is_refused if {
	subs := [subsystem("SUB-NAV", "NAVIGATION", [anomaly("AN-1", "CONFIRMED")])]
	rules_of(changed("drone", {"followed": {"subsystems": subs}})) == {"IN-MX-1"}
}

test_anomaly_without_a_status_counts_as_open if {
	subs := [subsystem("SUB-PWR", "POWER", [obj("Anomaly", "AN-3", {"anomalyId": "AN-3"})])]
	rules_of(changed("drone", {"followed": {"subsystems": subs}})) == {"IN-MX-1"}
}

test_open_anomaly_on_the_payload_does_not_ground_it if {
	# The complete drone already has one: AN-2, OPEN, on the camera.
	rules_of(complete) == set()
}

test_no_inspection_is_refused if {
	mx := [obj("MaintenanceRecord", "MX-2", {"kind": "REPAIR", "doneOn": "2027-01-05"})]
	rules_of(changed("drone", {"followed": {"maintenanceRecords": mx}})) == {"IN-MX-1"}
}

test_inspection_older_than_the_interval_is_refused if {
	mx := [obj("MaintenanceRecord", "MX-3", {"kind": "INSPECTION", "doneOn": "2026-10-11"})]
	rules_of(changed("drone", {"followed": {"maintenanceRecords": mx}})) == {"IN-MX-1"}
}

test_inspection_after_take_off_does_not_count if {
	mx := [obj("MaintenanceRecord", "MX-4", {"kind": "INSPECTION", "doneOn": "2027-01-11"})]
	rules_of(changed("drone", {"followed": {"maintenanceRecords": mx}})) == {"IN-MX-1"}
}

# --- a coherent request ---------------------------------------------------------------

refused_because(i, reason) if {
	reason in authorise.deny with input as i
	not authorise.allow with input as i
}

test_another_drone_is_refused if {
	i := object.union(complete, {"parameters": {"droneId": "DRN-0002"}})
	refused_because(i, "the aircraft named is not the one planned for this flight")
}

test_another_pilot_is_refused if {
	i := object.union(complete, {"parameters": {"pilotId": "PLT-0002"}})
	refused_because(i, "the pilot named is not the one planned for this flight")
}

test_an_authorised_flight_is_not_authorised_again if {
	refused_because(changed("flight", {"properties": {"status": "AUTHORISED"}}), "only a PLANNED flight can be authorised; this one is AUTHORISED")
}

test_a_flight_without_status_is_refused if {
	f := json.remove(flight, ["properties/status"])
	refused_because(request({"flight": f, "drone": drone, "pilot": pilot}), "only a PLANNED flight can be authorised; this one is null")
}

test_a_truncated_record_is_refused if {
	refused_because(
		changed("drone", {"truncated": true}),
		"the record behind this flight is too large to read whole; refusing rather than judging from part of it",
	)
}

test_missing_objects_are_refused if {
	i := object.union(complete, {"context": {"flight": null, "drone": null, "pilot": null}})
	refused_because(i, "the flight does not exist")
	refused_because(i, "the aircraft does not exist")
	refused_because(i, "the pilot does not exist")
}

test_an_empty_context_is_refused_under_every_rule if {
	i := json.patch(complete, [{"op": "replace", "path": "/context", "value": {}}])
	rules_of(i) == rule_ids
	not authorise.allow with input as i
}

test_another_action_is_refused if {
	i := object.union(complete, {"action": {"api_name": "planFlight"}})
	refused_because(i, "this policy does not govern that action")
}

test_an_agent_cannot_authorise if {
	i := object.union(complete, {"actor": {"id": "a-1", "type": "agent", "roles": ["operator"], "tenant_id": "t1"}})
	not authorise.allow with input as i
}
