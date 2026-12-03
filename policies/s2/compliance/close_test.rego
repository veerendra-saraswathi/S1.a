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
	"droneId": "DRN-0002",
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
	"context": {"track": t, "flight": flight_context(target), "drone": seen_by_s2(params)},
}

# The flight as its policy_context shows it: with the drone it is flown by.
flight_context(target) := object.union(target, {"links": {"flownBy": ["DRN-0002"]}}) if target != null

flight_context(null) := null

# What S2's telemetry shows by default: exactly what the closer claims.
seen_by_s2(params) := {
	"object_type": "CommercialDrone",
	"primary_key": object.get(params, "droneId", "DRN-0002"),
	"properties": {},
	"links": {},
	"series": {
		"flown": {"count": 120, "max": object.get(params, "maxAltitudeM", 0), "max_gap_s": 2, "lead_gap_s": 0, "tail_gap_s": 1, "above": {"threshold": 1, "count": 100, "first_at": object.get(params, "takeoffAt", null), "last_at": object.get(params, "landedAt", null)}},
		"before": {"count": 60, "max": 0.2, "first_at": "2026-12-15T04:39:11Z", "last_at": "2026-12-15T04:41:08Z", "max_gap_s": 2, "lead_gap_s": 1, "tail_gap_s": 2, "above": {"threshold": 1, "count": 0, "first_at": null, "last_at": null}},
		"after": {"count": 60, "max": 0.3, "first_at": "2026-12-15T04:44:32Z", "last_at": "2026-12-15T04:46:29Z", "max_gap_s": 2, "lead_gap_s": 2, "tail_gap_s": 1, "above": {"threshold": 1, "count": 0, "first_at": null, "last_at": null}},
	},
}

# The same request, with S2's telemetry showing `series` instead.
s2_shows(i, series) := object.union(i, {"context": {"drone": {"series": series}}})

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

# --- S2's figures, not the closer's --------------------------------------------------

test_the_ceiling_is_judged_on_s2s_height if {
	# The closer claims 30.2 m; S2 shows 75 m. Refused as a mismatch, and S2's height is
	# what the exceedance names.
	i := s2_shows(closing(flown), {"flown": {"max": 75}})
	not close.allow with input as i
	"the closer says it gained at most 30.2 m; S2's telemetry shows 75 m" in refused(i)
	"it went outside its authorisation, so it must close with closeFlightWithExceedance, which records the occurrence: it reached 75 m against a ceiling of 60 m" in refused(i)
}

test_a_small_difference_in_height_is_tolerated if {
	close.allow with input as s2_shows(closing(flown), {"flown": {"max": 30.6}})
}

test_a_take_off_s2_did_not_see_is_refused if {
	i := s2_shows(closing(flown), {"flown": {"above": {"first_at": "2026-12-15T04:40:00Z"}}})
	"the closer says it took off at 2026-12-15T04:41:10Z; S2's telemetry shows 2026-12-15T04:40:00Z" in refused(i)
}

test_a_landing_s2_did_not_see_is_refused if {
	i := s2_shows(closing(flown), {"flown": {"above": {"last_at": "2026-12-15T04:44:32Z"}}})
	"the closer says it landed at 2026-12-15T04:44:30Z; S2's telemetry shows 2026-12-15T04:44:32Z" in refused(i)
}

test_a_landing_within_a_second_is_tolerated if {
	close.allow with input as s2_shows(closing(flown), {"flown": {"above": {"last_at": "2026-12-15T04:44:30.900Z"}}})
}

test_flying_before_the_claimed_take_off_is_refused if {
	# Up until 04:41:08, the last reading before the claimed take-off: it took off earlier.
	i := s2_shows(closing(flown), {"before": {"above": {"count": 40, "first_at": "2026-12-15T04:40:00Z", "last_at": "2026-12-15T04:41:08Z"}}})
	"S2's telemetry shows the drone still airborne just before the claimed take-off: the flight began earlier" in refused(i)
}

test_flying_after_the_claimed_landing_is_refused if {
	i := s2_shows(closing(flown), {"after": {"above": {"count": 1, "first_at": "2026-12-15T04:44:32Z", "last_at": "2026-12-15T04:44:32Z"}}})
	"S2's telemetry shows the drone still airborne just after the claimed landing: the flight ended later" in refused(i)
}

test_an_earlier_flight_landed_before_take_off_is_another_flights if {
	# Landed at 04:40:00, new batteries, off again at 04:41:10: two flights.
	close.allow with input as s2_shows(closing(flown), {"before": {"above": {"count": 300, "first_at": "2026-12-15T04:39:11Z", "last_at": "2026-12-15T04:40:00Z"}}})
}

test_a_later_flight_after_landing_is_another_flights if {
	close.allow with input as s2_shows(closing(flown), {"after": {"above": {"count": 300, "first_at": "2026-12-15T04:45:30Z", "last_at": "2026-12-15T04:46:29Z"}}})
}

test_airborne_without_its_times_is_refused if {
	# Readings above 1 m that S2 cannot place: not shown to be on the ground.
	i := s2_shows(closing(flown), {"before": {"above": {"count": 3}}})
	"S2's telemetry shows the drone still airborne just before the claimed take-off: the flight began earlier" in refused(i)
}

test_no_telemetry_is_refused if {
	i := s2_shows(closing(flown), {"flown": {"count": 0, "max": null, "above": {"count": 0}}})
	"S2 holds no telemetry of the drone above 1 m over the flight as claimed: nothing to judge it on" in refused(i)
}

test_an_unknown_summary_is_refused if {
	# S2 returns null when it has no telemetry store or cannot read the window.
	i := object.union(closing(flown), {"context": {"drone": {"series": {"flown": null, "before": null, "after": null}}}})
	"S2 holds no telemetry of the drone above 1 m over the flight as claimed: nothing to judge it on" in refused(i)
	not close.allow with input as i
}

test_another_drone_is_refused if {
	i := object.union(closing(object.union(flown, {"droneId": "DRN-0009"})), {})
	"DRN-0009 is not the drone this flight is flown by" in refused(i)
}

test_a_missing_drone_is_refused if {
	i := object.union(closing(flown), {"context": {"drone": null}})
	"DRN-0002 is not the drone this flight is flown by" in refused(i)
}

# --- gaps: nothing above 1 m is not the same as on the ground --------------------------

test_a_gap_during_the_flight_is_refused if {
	# Two flights with the drone off between them look like one with a hole in it.
	i := s2_shows(closing(flown), {"flown": {"max_gap_s": 95.5}})
	not close.allow with input as i
	"S2's telemetry has a gap of 95.5 s during the flight as claimed, more than 5 s: what the drone did then is unknown" in refused(i)
	not close.allow with input as s2_shows(closing_with_occurrence(object.union(flown, {"maxAltitudeM": 72.5})), {"flown": {"max_gap_s": 95.5}})
}

test_a_short_gap_is_tolerated if close.allow with input as s2_shows(closing(flown), {"flown": {"max_gap_s": 5}})

test_a_take_off_from_silence_is_refused if {
	# The first reading is already in the air: when it took off, and from where, is unknown.
	i := s2_shows(closing(flown), {"before": {"count": 0, "max": null, "max_gap_s": 120, "lead_gap_s": 120, "tail_gap_s": 120}})
	not close.allow with input as i
	"S2's telemetry does not show the drone on the ground within 5 s before the claimed take-off: the take-off was not observed" in refused(i)
}

test_a_ground_reading_long_before_take_off_is_not_enough if {
	i := s2_shows(closing(flown), {"before": {"tail_gap_s": 40}})
	"S2's telemetry does not show the drone on the ground within 5 s before the claimed take-off: the take-off was not observed" in refused(i)
}

test_a_landing_into_silence_is_refused if {
	# The last reading is still in the air: the drone may have flown on, unseen.
	i := s2_shows(closing(flown), {"after": {"count": 0, "max": null, "max_gap_s": 120, "lead_gap_s": 120, "tail_gap_s": 120}})
	not close.allow with input as i
	"S2's telemetry does not show the drone on the ground within 5 s after the claimed landing: the landing was not observed" in refused(i)
}

test_a_summary_without_gaps_is_refused if {
	# An S2 that does not report gaps cannot say the drone was on the ground.
	i := json.remove(closing(flown), [
		"context/drone/series/flown/max_gap_s",
		"context/drone/series/before/tail_gap_s",
		"context/drone/series/after/lead_gap_s",
	])
	not close.allow with input as i
	count(refused(i)) == 3
}
