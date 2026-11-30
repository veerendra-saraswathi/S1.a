# Policy for authoriseFlight (ontologies/flight-compliance): the pre-flight gate.
#
# S2 shows this policy the flight, the drone and the pilot the request names, read from
# the record through the action's policy_context, with their linked objects followed:
# the drone's registrations, type certificates, insurance, maintenance and subsystems
# with their anomalies; the pilot's certificates; the flight's build and permission.
# The requester supplies keys, never evidence. For a yellow- or red-zone flight it also
# names the permit, and S2 asks PostGIS whether the planned area lies inside the permit's.
#
# This file turns that into one flight case and asks the active regulatory profile
# (profile.rego). Every unmet rule is a reason in `deny`, so a refusal names them all,
# and S2 writes it to the audit chain. Before that, it checks the request is coherent:
# the flight exists and is PLANNED, and the drone and pilot named are the flight's own.
#
# Authorising changes the flight's status and nothing else: a record, not a control.
#
# Served by S2's OPA as s2/compliance/authorise. `make install-policy` copies it.
package s2.compliance.authorise

import rego.v1

import data.s2.actions.common
import data.s2.compliance.profile

# --- company choices, not regulation ---------------------------------------------
# What IN-MX-1 means in this record. Each is the company's to set; change them here,
# with the tests.

# Every subsystem kind but the payload can bring an aircraft down.
flight_critical_kinds := {"FLIGHT_CONTROLLER", "PROPULSION", "POWER", "NAVIGATION", "ACTUATOR", "COMMS", "AIRFRAME"}

# An anomaly is open unless someone closed it. One without a status counts as open.
closed_anomaly_statuses := {"DISMISSED", "RESOLVED"}

# Maintenance is overdue without an INSPECTION in this many days before take-off.
inspection_interval_days := 90

# --- reading S2's input ------------------------------------------------------------

ctx := object.get(input, "context", {})

flight := object.get(ctx, "flight", null)

drone := object.get(ctx, "drone", null)

pilot := object.get(ctx, "pilot", null)

# The permit the request names (authorisationId), for the area check.
permit := object.get(ctx, "permit", null)

fp := object.get(ctx, ["flight", "properties"], {})

dp := object.get(ctx, ["drone", "properties"], {})

followed(obj, link) := object.get(obj, ["followed", link], []) if obj != null

followed(obj, _) := [] if obj == null

# The one object in a list, or null when there is none or more than one.
the_one(objs) := objs[0] if count(objs) == 1

the_one(objs) := null if count(objs) != 1

# A property, or null when it or its object is missing.
get(o, k) := object.get(o, k, null) if is_object(o)

get(o, _) := null if not is_object(o)

day_ns := ((24 * 60) * 60) * 1000000000

# --- the flight case -------------------------------------------------------------

# A drone may hold old registrations; exactly one must be active.
active_registration := the_one([r.properties | some r in followed(drone, "registrations"); r.properties.status == "ACTIVE"])

registration := null if active_registration == null

registration := {
	"uin": get(active_registration, "uin"),
	"category": get(active_registration, "category"),
	"status": get(active_registration, "status"),
} if active_registration != null

the_authorisation := the_one([a.properties | some a in followed(flight, "authorisedBy")])

authorisation := null if the_authorisation == null

authorisation := {
	"status": get(the_authorisation, "status"),
	"zone": get(the_authorisation, "zone"),
	"ceiling_m": get(the_authorisation, "ceilingM"),
	"window_start": get(the_authorisation, "windowStart"),
	"window_end": get(the_authorisation, "windowEnd"),
} if the_authorisation != null

the_build := the_one(followed(flight, "flewBuild"))

build := null if the_build == null

build := {"build_id": the_build.primary_key, "status": get(the_build.properties, "status")} if the_build != null

# Written as `not closed(a)`, never `not <field> in <set>`: with the status missing, the
# inline form left the anomaly out, failing open. The positive helper fails closed.
closed(anomaly) if anomaly.properties.status in closed_anomaly_statuses

open_critical_anomalies := [a.primary_key |
	some s in followed(drone, "subsystems")
	s.properties.kind in flight_critical_kinds
	some a in object.get(s, ["followed", "anomalies"], [])
	not closed(a)
]

# --- the area: PostGIS, through policy_context covered_by -------------------------------

attached_permits := {a.primary_key | some a in followed(flight, "authorisedBy")}

permit_attached if {
	permit != null
	permit.primary_key in attached_permits
}

# The planned area lies inside the permit's, as PostGIS computed it. A missing area, a
# missing permit, or a permit other than the flight's is not inside.
area_inside_permit if {
	permit_attached
	object.get(flight, ["covered_by", "permit"], null) == true
}

default area_within_authorisation := false

area_within_authorisation if area_inside_permit

inspected_recently if {
	start := time.parse_rfc3339_ns(fp.plannedStart)
	some m in followed(drone, "maintenanceRecords")
	m.properties.kind == "INSPECTION"
	done := time.parse_ns("2006-01-02", m.properties.doneOn)
	done <= start
	start - done <= inspection_interval_days * day_ns
}

default maintenance_overdue := true

maintenance_overdue := false if inspected_recently

case := {
	"flight": {
		"flight_id": get(flight, "primary_key"),
		"commercial": get(fp, "commercial"),
		"window_start": get(fp, "plannedStart"),
		"window_end": get(fp, "plannedEnd"),
		"ceiling_m": get(fp, "plannedCeilingM"),
		"zone": get(fp, "plannedZone"),
		# Computed in PostGIS: the planned area inside the attached permit's area.
		"area_within_authorisation": area_within_authorisation,
	},
	"aircraft": {"drone_id": get(drone, "primary_key"), "model": get(dp, "model")},
	"registration": registration,
	"type_certificates": [{
		"certificate_no": get(t.properties, "certificateNo"),
		"model": get(t.properties, "model"),
		"valid_until": get(t.properties, "validUntil"),
	} |
		some t in followed(drone, "typeCertificates")
	],
	"pilot_certificates": [{
		"certificate_no": get(c.properties, "certificateNo"),
		"categories": object.get(c.properties, "categories", []),
		"valid_until": get(c.properties, "validUntil"),
	} |
		some c in followed(pilot, "pilotCertificates")
	],
	"insurance": [{
		"policy_no": get(p.properties, "policyNo"),
		"valid_from": get(p.properties, "validFrom"),
		"valid_until": get(p.properties, "validUntil"),
	} |
		some p in followed(drone, "insurancePolicies")
	],
	"authorisation": authorisation,
	"build": build,
	"open_flight_critical_anomalies": count(open_critical_anomalies),
	"maintenance_overdue": maintenance_overdue,
}

violations := v if v := profile.violations with input as {"case": case}

# --- the decision ------------------------------------------------------------------

governs if input.action.api_name == "authoriseFlight"

named_drone_flies_it if input.parameters.droneId in object.get(flight, ["links", "flownBy"], [])

named_pilot_flies_it if input.parameters.pilotId in object.get(flight, ["links", "pilotedBy"], [])

truncated_somewhere if {
	some name in ["flight", "drone", "pilot"]
	object.get(ctx, [name, "truncated"], false) != false
}

deny contains reason if some reason in common.deny

deny contains "this policy does not govern that action" if not governs

deny contains "the flight does not exist" if flight == null

deny contains "the aircraft does not exist" if drone == null

deny contains "the pilot does not exist" if pilot == null

deny contains sprintf("only a PLANNED flight can be authorised; this one is %v", [get(fp, "status")]) if {
	flight != null
	get(fp, "status") != "PLANNED"
}

deny contains "the aircraft named is not the one planned for this flight" if {
	flight != null
	not named_drone_flies_it
}

deny contains "the pilot named is not the one planned for this flight" if {
	flight != null
	not named_pilot_flies_it
}

deny contains "the permit named is not the one attached to this flight" if {
	input.parameters.authorisationId
	not permit_attached
}

deny contains "the record behind this flight is too large to read whole; refusing rather than judging from part of it" if truncated_somewhere

deny contains v.reason if some v in violations

default allow := false

allow if {
	common.well_formed
	governs
	count(deny) == 0
}
