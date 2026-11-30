# Policy for closeFlight and closeFlightWithExceedance (ontologies/flight-compliance).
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

governs if plain

governs if with_occurrence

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

# --- what was authorised, and whether it held --------------------------------------

# Each holds only when the plan can be read and the flight stayed inside it. Rego orders
# null below every number, so each comparison first checks it has numbers.
within_ceiling if {
	is_number(plan.plannedCeilingM)
	is_number(p.maxAltitudeM)
	p.maxAltitudeM <= plan.plannedCeilingM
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

exceedances contains sprintf("it reached %v m against a ceiling of %v m", [p.maxAltitudeM, object.get(plan, "plannedCeilingM", "no recorded")]) if not within_ceiling

exceedances contains sprintf("it flew from %v to %v, outside its window of %v to %v", [
	object.get(p, "takeoffAt", "?"), object.get(p, "landedAt", "?"),
	object.get(plan, "plannedStart", "?"), object.get(plan, "plannedEnd", "?"),
]) if not within_window

exceedances contains "its track left its planned area" if not within_area

# --- the decision ------------------------------------------------------------------

deny contains reason if some reason in common.deny

deny contains "this policy does not govern that action" if not governs

deny contains "the flight does not exist" if not input.target.primary_key

deny contains sprintf("only an AUTHORISED flight can be closed; this one is %v", [object.get(plan, "status", null)]) if {
	input.target.primary_key
	object.get(plan, "status", null) != "AUTHORISED"
}

deny contains "the track does not exist" if track == null

deny contains "the track named is not this flight's" if {
	track != null
	not track_is_this_flights
}

deny contains "the flight's times or height do not make sense: take-off must come before landing, and height must be a number of metres" if not flown_well_formed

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
