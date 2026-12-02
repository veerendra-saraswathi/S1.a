# Run with:  make test-compliance
package s2.compliance.close_test

import rego.v1

import data.s2.compliance.close

# The closer's service account: flight-closer, and no operator role.
closer := {"id": "svc-s1a-closer", "type": "service", "roles": ["viewer", "marking:internal", "flight-closer"], "tenant_id": "t1"}

operator := {"id": "u-operator", "type": "user", "roles": ["operator", "viewer", "marking:internal"], "tenant_id": "t1"}

flight := {
	"object_type": "Flight",
	"primary_key": "FLT-0002",
	"properties": {
		"flightId": "FLT-0002",
		"status": "AUTHORISED",
		"plannedStart": "2026-12-15T04:30:00Z",
		"plannedEnd": "2026-12-15T06:00:00Z",
		"plannedCeilingM": 60,
	},
}

flown := {
	"flightId": "FLT-0002",
	"trackId": "TRK-FLT-0002",
	"takeoffAt": "2026-12-15T04:41:10Z",
	"landedAt": "2026-12-15T04:44:30Z",
	"maxAltitudeM": 30.2,
}

occurrence := {
	"occurrenceId": "OCC-FLT-0002-1",
	"occurredAt": "2026-12-15T04:42:00Z",
	"summary": "Above the authorised ceiling",
	"severity": "INCIDENT",
}

# The track the closer recorded. covered_by is PostGIS's answer for the planned area:
# null here, as the flight above has none.
track(covered) := {
	"object_type": "FlightTrack",
	"primary_key": "TRK-FLT-0002",
	"properties": {"trackId": "TRK-FLT-0002"},
	"links": {"trackOf": ["FLT-0002"]},
	"covered_by": {"flight": covered},
}

request(action, params, target) := request_with(action, params, target, track(null))

request_with(action, params, target, t) := {
	"stage": "request",
	"actor": closer,
	"requested_by": closer.id,
	"requested_on_behalf_of": null,
	"action": {"api_name": action, "version": 1, "requires_approval": false, "agent_access": "none"},
	"parameters": params,
	"target": target,
	"context": {"track": t, "flight": target},
}

closing(params) := request("closeFlight", params, flight)

closing_with_occurrence(params) := request("closeFlightWithExceedance", object.union(params, occurrence), flight)

refused(i) := {r | some r in close.deny with input as i}

# --- inside its authorisation -----------------------------------------------------

test_inside_closes_plainly if close.allow with input as closing(flown)

test_inside_may_not_claim_an_exceedance if {
	i := closing_with_occurrence(flown)
	not close.allow with input as i
	"it stayed inside its authorisation; close it with closeFlight" in refused(i)
}

test_at_the_ceiling_is_inside if close.allow with input as closing(object.union(flown, {"maxAltitudeM": 60}))

# --- outside it ---------------------------------------------------------------------

test_above_the_ceiling_must_record_an_occurrence if {
	high := object.union(flown, {"maxAltitudeM": 72.5})
	not close.allow with input as closing(high)
	some r in refused(closing(high))
	contains(r, "must close with closeFlightWithExceedance")
	contains(r, "it reached 72.5 m against a ceiling of 60 m")
	close.allow with input as closing_with_occurrence(high)
}

test_taking_off_early_must_record_an_occurrence if {
	early := object.union(flown, {"takeoffAt": "2026-12-15T04:20:00Z"})
	not close.allow with input as closing(early)
	close.allow with input as closing_with_occurrence(early)
}

test_landing_late_must_record_an_occurrence if {
	late := object.union(flown, {"landedAt": "2026-12-15T06:05:00Z"})
	not close.allow with input as closing(late)
	close.allow with input as closing_with_occurrence(late)
}

# Nothing closes clean on an unknown plan.
test_no_ceiling_on_record_counts_as_exceeded if {
	f := json.remove(flight, ["properties/plannedCeilingM"])
	not close.allow with input as request("closeFlight", flown, f)
	close.allow with input as request("closeFlightWithExceedance", object.union(flown, occurrence), f)
}

test_a_null_ceiling_counts_as_exceeded if {
	f := object.union(flight, {"properties": {"plannedCeilingM": null}})
	not close.allow with input as request("closeFlight", flown, f)
}

test_an_unreadable_window_counts_as_exceeded if {
	f := object.union(flight, {"properties": {"plannedStart": "this morning"}})
	not close.allow with input as request("closeFlight", flown, f)
}

# --- the flight, and what was flown --------------------------------------------------

test_only_an_authorised_flight_closes if {
	f := object.union(flight, {"properties": {"status": "PLANNED"}})
	i := request("closeFlight", flown, f)
	not close.allow with input as i
	"only an AUTHORISED flight can be closed; this one is PLANNED" in refused(i)
}

test_a_flown_flight_does_not_close_twice if {
	f := object.union(flight, {"properties": {"status": "FLOWN"}})
	not close.allow with input as request("closeFlight", flown, f)
}

test_a_missing_flight_is_refused if {
	i := request("closeFlight", flown, null)
	not close.allow with input as i
	"the flight does not exist" in refused(i)
}

test_landing_before_take_off_is_refused if {
	not close.allow with input as closing(object.union(flown, {"landedAt": "2026-12-15T04:40:00Z"}))
}

test_a_missing_height_is_refused if {
	not close.allow with input as closing(json.remove(flown, ["maxAltitudeM"]))
	not close.allow with input as closing_with_occurrence(json.remove(flown, ["maxAltitudeM"]))
}

test_another_action_is_refused if {
	i := request("authoriseFlight", flown, flight)
	"this policy does not govern that action" in refused(i)
}

# --- who closes ------------------------------------------------------------------------

as_actor(i, actor) := object.union(i, {"actor": actor, "requested_by": actor.id})

recording := {
	"flightId": "FLT-0002", "trackId": "TRK-FLT-0002", "path": {"type": "LineString", "coordinates": []},
	"pointCount": 2, "firstAt": "2026-12-15T04:41:10Z", "lastAt": "2026-12-15T04:44:30Z",
}

track_target := {"object_type": "FlightTrack", "primary_key": "TRK-FLT-0002", "properties": {}}

test_the_closer_records_a_track if close.allow with input as request("recordTrack", recording, track_target)

test_a_person_may_not_close_a_flight_by_hand if {
	i := as_actor(closing(flown), operator)
	not close.allow with input as i
	"only the flight closer may run closeFlight: a flight closes from its telemetry" in refused(i)
}

test_a_person_may_not_record_a_track if {
	i := as_actor(request("recordTrack", recording, track_target), operator)
	"only the flight closer may run recordTrack: a flight closes from its telemetry" in refused(i)
}

test_a_person_may_not_record_an_exceedance_for_the_closer if {
	i := as_actor(request("closeFlightWithExceedance", object.union(flown, object.union(occurrence, {"maxAltitudeM": 75})), flight), operator)
	"only the flight closer may run closeFlightWithExceedance: a flight closes from its telemetry" in refused(i)
}

test_a_service_without_the_role_may_not_close if {
	other := {"id": "svc-other", "type": "service", "roles": ["operator", "viewer"], "tenant_id": "t1"}
	"only the flight closer may run closeFlight: a flight closes from its telemetry" in refused(as_actor(closing(flown), other))
}

test_an_agent_holding_the_role_still_only_proposes if {
	agent := {"id": "svc-agent", "type": "agent", "roles": ["flight-closer"], "tenant_id": "t1"}
	"agents may only propose actions that require human approval" in refused(as_actor(closing(flown), agent))
}

# --- its area ------------------------------------------------------------------------

area := {"type": "Polygon", "coordinates": [[[78.348, 17.439], [78.351, 17.439], [78.351, 17.442], [78.348, 17.442], [78.348, 17.439]]]}

with_area := object.union(flight, {"properties": {"plannedArea": area}})

test_a_track_inside_its_planned_area_closes_plainly if {
	close.allow with input as request_with("closeFlight", flown, with_area, track(true))
}

test_a_track_leaving_its_planned_area_must_record_an_occurrence if {
	i := request_with("closeFlight", flown, with_area, track(false))
	not close.allow with input as i
	some r in refused(i)
	contains(r, "its track left its planned area")
	close.allow with input as request_with("closeFlightWithExceedance", object.union(flown, occurrence), with_area, track(false))
}

# PostGIS could not answer: not inside.
test_an_unknown_answer_counts_as_leaving if {
	not close.allow with input as request_with("closeFlight", flown, with_area, track(null))
}

# A flight planned without an area has none to leave.
test_no_planned_area_is_not_checked if close.allow with input as request_with("closeFlight", flown, flight, track(null))

test_a_missing_track_is_refused if {
	i := request_with("closeFlight", flown, flight, null)
	not close.allow with input as i
	"the track does not exist" in refused(i)
}

test_another_flights_track_is_refused if {
	t := object.union(track(true), {"links": {"trackOf": ["FLT-0009"]}})
	i := request_with("closeFlight", flown, flight, t)
	not close.allow with input as i
	"the track named is not this flight's" in refused(i)
}
