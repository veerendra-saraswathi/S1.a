# Regulatory profile: India.
#
# One rule per requirement. Each rule adds a violation, naming itself, when its
# requirement is not met. `catalogue` records, per rule, what it requires, where that
# comes from, and whether a qualified person has confirmed it against the official text.
#
# Every regulatory rule is TO_CONFIRM: drafted from public summaries that disagree in
# places (see docs/compliance-record.md). An unconfirmed rule is still enforced, on the
# stricter reading, and its violation says it is unconfirmed. Nothing passes because a
# rule was uncertain.
#
# Input: one flight case, input.case, assembled by the pre-flight gate (C1) from the
# record. Its shape:
#
#   flight         {flight_id, commercial: bool, window_start, window_end (RFC 3339),
#                   ceiling_m: number, zone: GREEN|YELLOW|RED,
#                   area_within_authorisation: bool}   the area is checked in PostGIS, not here
#   aircraft       {drone_id, model}
#   registration   {uin, category: NANO|MICRO|SMALL|MEDIUM|LARGE, status} or null
#   type_certificates   [{certificate_no, model, valid_until (YYYY-MM-DD)}]
#   pilot_certificates  [{certificate_no, categories: [...], valid_until}]
#   insurance           [{policy_no, valid_from, valid_until}]
#   authorisation  {status, zone, ceiling_m, window_start, window_end} or null
#   build          {build_id, status} or null
#   open_flight_critical_anomalies   integer
#   maintenance_overdue              bool
#
# Writing rules that fail closed: every rule is `not <requirement met>`, where the
# requirement is a positive helper. A missing field or a date that will not parse leaves
# the helper undefined, so the rule fires. See S2's policies/s2/actions/common.rego.
package s2.compliance.india

import rego.v1

case := input.case

catalogue := {
	"IN-REG-1": {
		"kind": "REGULATORY",
		"requires": "The aircraft is registered, with a unique identification number (UIN), and the registration is active.",
		"stricter_reading": "Applied to nano drones too: public summaries disagree on whether they are exempt.",
		"sources": [
			"https://productgrowth.in/insights/deeptech/drone-rules-2021-digital-sky-remote-pilot/",
			"https://blog.uavmodel.com/india-dgca-drone-regulations-2026-digital-sky-platform-uin-uaop-five-categories-zone-system/",
		],
		"status": "TO_CONFIRM",
		"reviewed_on": null,
		"reviewed_by": null,
	},
	"IN-TC-1": {
		"kind": "REGULATORY",
		"requires": "The aircraft's model holds a type certificate valid for the whole flight. Nano drones are exempt.",
		"stricter_reading": "An aircraft whose category is unknown is treated as not nano.",
		"sources": ["https://www.autoabode.com/blog/dgca-drone-rules-2026-compliance-guide-india"],
		"status": "TO_CONFIRM",
		"reviewed_on": null,
		"reviewed_by": null,
	},
	"IN-RPC-1": {
		"kind": "REGULATORY",
		"requires": "The pilot holds a remote pilot certificate (RPC), valid for the whole flight, covering the aircraft's category. Nano drones, and micro drones flown non-commercially, are exempt.",
		"stricter_reading": "Required for every commercial flight above nano, and every flight above micro.",
		"sources": [
			"https://goxone.com/blog/drone-licence-india",
			"https://datapkt.com/insights/drone-survey-permissions-india.html",
		],
		"status": "TO_CONFIRM",
		"reviewed_on": null,
		"reviewed_by": null,
	},
	"IN-INS-1": {
		"kind": "REGULATORY",
		"requires": "Third-party liability insurance covers the aircraft for the whole flight. Nano drones are exempt.",
		"stricter_reading": "An aircraft whose category is unknown is treated as not nano.",
		"sources": [
			"https://khaitanco.com/thought-leaderships/The-Drone-Rules-2021-Giving-wings-to-the-drone-industry-in-India",
			"https://pib.gov.in/PressReleasePage.aspx?PRID=1757850",
		],
		"status": "TO_CONFIRM",
		"reviewed_on": null,
		"reviewed_by": null,
	},
	"IN-AIR-1": {
		"kind": "REGULATORY",
		"requires": "In a green zone the flight stays at or below 120 m above ground. In a yellow or red zone it needs a granted permission for that zone whose window, ceiling and area contain the flight.",
		"stricter_reading": "A flight whose zone is unknown is refused.",
		"sources": [
			"https://pib.gov.in/PressReleasePage.aspx?PRID=1757850",
			"https://datapkt.com/insights/drone-survey-permissions-india.html",
		],
		"status": "TO_CONFIRM",
		"reviewed_on": null,
		"reviewed_by": null,
	},
	"IN-SW-1": {
		"kind": "COMPANY",
		"requires": "The build installed on the aircraft is CLEARED_FOR_FLIGHT by S1.a's build gate.",
		"stricter_reading": null,
		"sources": ["docs/compliance-record.md"],
		"status": "CONFIRMED",
		"reviewed_on": "2026-11-29",
		"reviewed_by": "company rule",
	},
	"IN-MX-1": {
		"kind": "COMPANY",
		"requires": "No anomaly is open against a flight-critical subsystem, and no maintenance is overdue.",
		"stricter_reading": null,
		"sources": ["docs/compliance-record.md"],
		"status": "CONFIRMED",
		"reviewed_on": "2026-11-29",
		"reviewed_by": "company rule",
	},
}

# A violation: the rule, why, and whether the rule is confirmed.
violation(rule, why) := {
	"rule": rule,
	"status": catalogue[rule].status,
	"reason": sprintf("%s%s: %s", [rule, unconfirmed_mark(rule), why]),
}

unconfirmed_mark(rule) := " (unconfirmed)" if catalogue[rule].status == "TO_CONFIRM"

unconfirmed_mark(rule) := "" if catalogue[rule].status != "TO_CONFIRM"

reasons contains v.reason if some v in violations

# --- time ----------------------------------------------------------------------

day_ns := ((24 * 60) * 60) * 1000000000

starts_ns := time.parse_rfc3339_ns(case.flight.window_start)

ends_ns := time.parse_rfc3339_ns(case.flight.window_end)

window_ok if starts_ns < ends_ns

# A date is valid through its whole day, UTC.
date_start_ns(d) := time.parse_ns("2006-01-02", d)

date_end_ns(d) := time.parse_ns("2006-01-02", d) + day_ns

valid_through_flight(until) if ends_ns <= date_end_ns(until)

valid_for_flight(from, until) if {
	date_start_ns(from) <= starts_ns
	valid_through_flight(until)
}

violations contains violation("IN-AIR-1", "the flight's window is missing or does not parse") if not window_ok

# --- category ------------------------------------------------------------------

category := case.registration.category

# Only a registration can make an aircraft nano. No registration, no exemption.
nano if category == "NANO"

micro if category == "MICRO"

# --- IN-REG-1 ------------------------------------------------------------------

registered if {
	case.registration.status == "ACTIVE"
	is_string(case.registration.uin)
	count(case.registration.uin) > 0
}

violations contains violation("IN-REG-1", "the aircraft has no active registration with a UIN") if not registered

# --- IN-TC-1 -------------------------------------------------------------------

type_certified if {
	some tc in case.type_certificates
	is_string(tc.model)
	tc.model == case.aircraft.model
	valid_through_flight(tc.valid_until)
}

# A reason must never read a field the case may lack: an undefined value in the head
# makes the whole violation undefined, and the rule would pass by saying nothing.
model_named := object.get(case, ["aircraft", "model"], "(unknown)")

violations contains violation("IN-TC-1", sprintf("no type certificate for model %v is valid for the whole flight", [model_named])) if {
	not nano
	not type_certified
}

# --- IN-RPC-1 ------------------------------------------------------------------

rpc_exempt if nano

rpc_exempt if {
	micro
	case.flight.commercial == false
}

pilot_certified if {
	some pc in case.pilot_certificates
	is_string(category)
	category in pc.categories
	valid_through_flight(pc.valid_until)
}

violations contains violation("IN-RPC-1", "the pilot holds no remote pilot certificate for this category valid for the whole flight") if {
	not rpc_exempt
	not pilot_certified
}

# --- IN-INS-1 ------------------------------------------------------------------

insured if {
	some p in case.insurance
	valid_for_flight(p.valid_from, p.valid_until)
}

violations contains violation("IN-INS-1", "no third-party insurance covers the whole flight") if {
	not nano
	not insured
}

# --- IN-AIR-1 ------------------------------------------------------------------

green_ceiling_m := 120

zones := {"GREEN", "YELLOW", "RED"}

known_zone if case.flight.zone in zones

# Rego orders values of different types, so `null <= 120` is true: every comparison
# with a number first checks that it is one.
ceiling_known if is_number(case.flight.ceiling_m)

airspace_ok if {
	case.flight.zone == "GREEN"
	ceiling_known
	case.flight.ceiling_m <= green_ceiling_m
}

airspace_ok if {
	case.flight.zone in {"YELLOW", "RED"}
	permitted
}

permitted if {
	a := case.authorisation
	a.status == "GRANTED"
	a.zone == case.flight.zone
	time.parse_rfc3339_ns(a.window_start) <= starts_ns
	ends_ns <= time.parse_rfc3339_ns(a.window_end)
	ceiling_known
	is_number(a.ceiling_m)
	case.flight.ceiling_m <= a.ceiling_m
	case.flight.area_within_authorisation == true
}

violations contains violation("IN-AIR-1", "the flight's airspace zone is unknown") if not known_zone

violations contains violation("IN-AIR-1", sprintf("a green-zone flight must stay at or below %d m", [green_ceiling_m])) if {
	case.flight.zone == "GREEN"
	not airspace_ok
}

violations contains violation("IN-AIR-1", sprintf("a %s-zone flight needs a granted permission whose window, ceiling and area contain it", [lower(case.flight.zone)])) if {
	case.flight.zone in {"YELLOW", "RED"}
	not airspace_ok
}

# --- IN-SW-1 (company) ---------------------------------------------------------

build_cleared if case.build.status == "CLEARED_FOR_FLIGHT"

violations contains violation("IN-SW-1", "the build on the aircraft is not cleared for flight") if not build_cleared

# --- IN-MX-1 (company) ---------------------------------------------------------

airworthy if {
	case.open_flight_critical_anomalies == 0
	case.maintenance_overdue == false
}

violations contains violation("IN-MX-1", "an anomaly is open against a flight-critical subsystem, maintenance is overdue, or neither is known") if not airworthy
