# Policy for recordTrack, closeFlight and closeFlightWithExceedance (ontologies/flight-compliance).
#
# S2 computes the figures. The closer names the drone, and S2 reads the drone's height above
# take-off from its own telemetry (policy_context `drone.series`): over the flight as the
# closer claims it, and the two minutes before take-off and after landing. The flight is
# judged on S2's figures, and closing is refused when the closer's differ from them:
#
#   the drone           not the one the flight is flownBy
#   take-off, landing   more than 1 s from S2's first and last points above 1 m
#   most height         more than 0.5 m from S2's maximum over the flight
#   before, after       still airborne at the claimed take-off or landing: the last reading
#                       before take-off, or the first after landing, was above 1 m, so the
#                       flight was longer (S2 reads the two minutes either side)
#   take-off, landing   not seen: no reading on the ground within 5 s before take-off
#     unobserved        and within 5 s after landing
#
# Another sortie in those two minutes, with the drone on the ground between it and this
# one, is another flight's: a drone may land, change batteries and fly again in less.
#   a gap               more than 5 s without a reading during the flight
#   no telemetry        S2 holds none over the flight, or has no telemetry store
#
# A summary cannot tell "nothing above 1 m" from "nothing at all", so the gaps S2 reports
# (series max_gap_s, lead_gap_s, tail_gap_s) are what make "grounded" mean grounded. A
# summary without them is unknown, and refused.
#
# Only S1.a's flight closer runs them: the caller must hold flight-closer, a role only the
# closer's service account (Keycloak client s1a-closer) has. A flight closes from its
# telemetry, so a person cannot record a track or close a flight by hand. The closer holds
# no operator role, so it can request nothing else (common.deny_for_own_requester).
#
# Only an AUTHORISED flight can be closed. The closer (tools/close-flight) supplies when
# it took off and landed and the most height it gained above the take-off point, read
# from the drone's telemetry. This policy compares those with what was planned and
# authorised:
#
#   above its ceiling   maxAltitudeM > plannedCeilingM
#   outside its window  takeoffAt before plannedStart, or landedAt after plannedEnd
#
#   outside its area    its track not inside its planned area (PostGIS, covered_by)
#
# Any of them is an exceedance. A flight with one may only close with
# closeFlightWithExceedance, which records the Occurrence; a flight without may only
# close with closeFlight. When the plan cannot be read (no ceiling, a window that will
# not parse), it is treated as exceeded: nothing closes clean on an unknown.
#
# Height is measured above the take-off point, not above the ground under the aircraft.
# Over flat ground they agree; over a slope or a building they do not.
#
# Served by S2's OPA as s2/compliance/close. `make install-policy` copies it.
package s2.compliance.close

import rego.v1

import data.s2.actions.common

plain if input.action.api_name == "closeFlight"

with_occurrence if input.action.api_name == "closeFlightWithExceedance"

recording if input.action.api_name == "recordTrack"

closing if plain

closing if with_occurrence

governs if recording

governs if closing

is_closer if common.has_role("flight-closer")

plan := object.get(input, ["target", "properties"], {})

p := object.get(input, "parameters", {})

# The track the request names, with the flight it belongs to and PostGIS's answer.
track := object.get(input, ["context", "track"], null)

track_is_this_flights if p.flightId in object.get(track, ["links", "trackOf"], [])

has_planned_area if is_object(plan.plannedArea)

# --- what was flown ----------------------------------------------------------------

takeoff_ns := time.parse_rfc3339_ns(p.takeoffAt)

landed_ns := time.parse_rfc3339_ns(p.landedAt)

flown_well_formed if {
	takeoff_ns < landed_ns
	is_number(p.maxAltitudeM)
	p.maxAltitudeM >= 0
}

# --- what S2's telemetry shows ------------------------------------------------------

flight_ctx := object.get(input, ["context", "flight"], null)

drone := object.get(input, ["context", "drone"], null)

flown_s2 := object.get(drone, ["series", "flown"], null)

before_s2 := object.get(drone, ["series", "before"], null)

after_s2 := object.get(drone, ["series", "after"], null)

s2_max := flown_s2.max

drone_flew_it if drone.primary_key in object.get(flight_ctx, ["links", "flownBy"], [])

s2_saw_it if flown_s2.above.count > 0

# 1 s, in nanoseconds; 0.5 m.
time_tolerance_ns := 1000000000

height_tolerance_m := 0.5

takeoff_matches if abs(time.parse_rfc3339_ns(flown_s2.above.first_at) - takeoff_ns) <= time_tolerance_ns

landing_matches if abs(time.parse_rfc3339_ns(flown_s2.above.last_at) - landed_ns) <= time_tolerance_ns

height_matches if abs(s2_max - p.maxAltitudeM) <= height_tolerance_m

# On the ground at take-off: nothing above 1 m in the two minutes before, or the last
# reading came after the last one above 1 m (an earlier sortie, landed).
grounded_before if before_s2.above.count == 0

grounded_before if {
	before_s2.above.count > 0
	time.parse_rfc3339_ns(before_s2.above.last_at) < time.parse_rfc3339_ns(before_s2.last_at)
}

# 5 s: telemetry arrives at 1 Hz or faster, so a longer silence is data lost, not a pause.
gap_limit_s := 5

# The last reading before take-off is on the ground (grounded_before) and close to it.
takeoff_observed if {
	before_s2.count > 0
	is_number(before_s2.tail_gap_s)
	before_s2.tail_gap_s <= gap_limit_s
}

landing_observed if {
	after_s2.count > 0
	is_number(after_s2.lead_gap_s)
	after_s2.lead_gap_s <= gap_limit_s
}

flight_unbroken if {
	is_number(flown_s2.max_gap_s)
	flown_s2.max_gap_s <= gap_limit_s
}

# On the ground at landing: nothing above 1 m in the two minutes after, or the first
# reading came before the first one above 1 m (a later sortie, after landing).
grounded_after if after_s2.above.count == 0

grounded_after if {
	after_s2.above.count > 0
	time.parse_rfc3339_ns(after_s2.first_at) < time.parse_rfc3339_ns(after_s2.above.first_at)
}

# --- what was authorised, and whether it held --------------------------------------

# Each holds only when the plan can be read and the flight stayed inside it. Rego orders
# null below every number, so each comparison first checks it has numbers.
within_ceiling if {
	is_number(plan.plannedCeilingM)
	is_number(s2_max)
	s2_max <= plan.plannedCeilingM
}

within_window if {
	time.parse_rfc3339_ns(plan.plannedStart) <= takeoff_ns
	landed_ns <= time.parse_rfc3339_ns(plan.plannedEnd)
}

# A flight planned without an area (green zone) has none to leave. One with an area
# stays inside it only if PostGIS says so; unknown is outside.
within_area if not has_planned_area

within_area if {
	has_planned_area
	object.get(track, ["covered_by", "flight"], null) == true
}

within_authorisation if {
	within_ceiling
	within_window
	within_area
}

exceedances contains sprintf("it reached %v m against a ceiling of %v m", [object.get(input, ["context", "drone", "series", "flown", "max"], "an unknown height"), object.get(plan, "plannedCeilingM", "no recorded")]) if not within_ceiling

exceedances contains sprintf("it flew from %v to %v, outside its window of %v to %v", [
	object.get(p, "takeoffAt", "?"), object.get(p, "landedAt", "?"),
	object.get(plan, "plannedStart", "?"), object.get(plan, "plannedEnd", "?"),
]) if not within_window

exceedances contains "its track left its planned area" if not within_area

# --- the decision ------------------------------------------------------------------

deny contains reason if some reason in common.deny_for_own_requester

deny contains "this policy does not govern that action" if not governs

deny contains sprintf("only the flight closer may run %v: a flight closes from its telemetry", [input.action.api_name]) if {
	governs
	not is_closer
}

deny contains "the flight does not exist" if {
	closing
	not input.target.primary_key
}

deny contains sprintf("only an AUTHORISED flight can be closed; this one is %v", [object.get(plan, "status", null)]) if {
	closing
	input.target.primary_key
	object.get(plan, "status", null) != "AUTHORISED"
}

deny contains "the track does not exist" if {
	closing
	track == null
}

deny contains "the track named is not this flight's" if {
	closing
	track != null
	not track_is_this_flights
}

deny contains "the flight's times or height do not make sense: take-off must come before landing, and height must be a number of metres" if {
	closing
	not flown_well_formed
}

drone_named := object.get(p, "droneId", "the drone named") if is_string(object.get(p, "droneId", null))

default drone_named := "the drone named"

deny contains sprintf("%v is not the drone this flight is flown by", [drone_named]) if {
	closing
	not drone_flew_it
}

deny contains "S2 holds no telemetry of the drone above 1 m over the flight as claimed: nothing to judge it on" if {
	closing
	drone_flew_it
	not s2_saw_it
}

deny contains sprintf("the closer says it took off at %v; S2's telemetry shows %v", [p.takeoffAt, flown_s2.above.first_at]) if {
	closing
	s2_saw_it
	not takeoff_matches
}

deny contains sprintf("the closer says it landed at %v; S2's telemetry shows %v", [p.landedAt, flown_s2.above.last_at]) if {
	closing
	s2_saw_it
	not landing_matches
}

deny contains sprintf("the closer says it gained at most %v m; S2's telemetry shows %v m", [p.maxAltitudeM, s2_max]) if {
	closing
	s2_saw_it
	not height_matches
}

deny contains "S2's telemetry shows the drone still airborne just before the claimed take-off: the flight began earlier" if {
	closing
	s2_saw_it
	not grounded_before
}

deny contains "S2's telemetry shows the drone still airborne just after the claimed landing: the flight ended later" if {
	closing
	s2_saw_it
	not grounded_after
}

deny contains sprintf("S2's telemetry does not show the drone on the ground within %v s before the claimed take-off: the take-off was not observed", [gap_limit_s]) if {
	closing
	s2_saw_it
	not takeoff_observed
}

deny contains sprintf("S2's telemetry does not show the drone on the ground within %v s after the claimed landing: the landing was not observed", [gap_limit_s]) if {
	closing
	s2_saw_it
	not landing_observed
}

deny contains sprintf("S2's telemetry has a gap of %v s during the flight as claimed, more than %v s: what the drone did then is unknown", [object.get(flown_s2, "max_gap_s", "unknown"), gap_limit_s]) if {
	closing
	s2_saw_it
	not flight_unbroken
}

deny contains sprintf("it went outside its authorisation, so it must close with closeFlightWithExceedance, which records the occurrence: %s", [concat("; ", sort(exceedances))]) if {
	plain
	not within_authorisation
}

deny contains "it stayed inside its authorisation; close it with closeFlight" if {
	with_occurrence
	within_authorisation
}

default allow := false

allow if {
	common.well_formed
	governs
	count(deny) == 0
}
