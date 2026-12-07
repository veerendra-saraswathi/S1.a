# Policy for openFlightAlert, openDroneAlert and closeFlightAlert, and for the lease that keeps
# them to one monitor, startMonitorLease and holdMonitorLease (ontologies/flight-compliance).
#
# Only S1.a's flight monitor runs them: the caller must hold flight-monitor, a role only the
# monitor's service account (Keycloak client s1a-monitor) has. Alerts come from telemetry,
# so a person cannot open or close one by hand; an operator acknowledges one instead
# (acknowledgeFlightAlert, under the standard policy). The monitor holds no operator role,
# so it can request nothing else (common.deny_for_own_requester).
#
# An alert is advisory: unlike a flight's close, S2 does not re-check it against its own
# telemetry. This policy keeps the record consistent:
#
#   who         only flight-monitor
#   which code  NO_FLIGHT, and only it, opens with openDroneAlert (there is no flight to
#               link); every other code with openFlightAlert
#   severity    each code has one: NOT_REPORTING and OUTSIDE_PLANNED_AREA are warnings,
#               the rest breaches
#   opening     an alert that already exists cannot be opened again
#   closing     only an OPEN alert closes, and not before it was first seen
#   one monitor the monitor that opens or closes an alert must hold the tenant's
#               MonitorLease (flight-monitor), which S2 gives this policy as
#               input.context.lease. Two monitors would otherwise each record the same
#               condition. A lease is renewed by its holder, and taken by another monitor
#               only once it has lapsed, at most 5 minutes at a time.
#
# The lease's times are the monitors' clocks (`at` is the requester's now), so a decision
# re-runs from its kept input; the audit entry records when S2 took it. Clocks on two hosts
# that disagree by more than a lease's margin could let a standby take over early: run the
# monitors on hosts kept in time.
#
# The monitor only reads telemetry and records alerts. Nothing is sent to any vehicle.
#
# Served by S2's OPA as s2/compliance/monitor. `make install-policy` copies it.
package s2.compliance.monitor

import rego.v1

import data.s2.actions.common

opening_for_flight if input.action.api_name == "openFlightAlert"

opening_for_drone if input.action.api_name == "openDroneAlert"

opening if opening_for_flight

opening if opening_for_drone

closing if input.action.api_name == "closeFlightAlert"

alerting if opening

alerting if closing

starting_lease if input.action.api_name == "startMonitorLease"

holding_lease if input.action.api_name == "holdMonitorLease"

leasing if starting_lease

leasing if holding_lease

governs if alerting

governs if leasing

is_monitor if common.has_role("flight-monitor")

p := object.get(input, "parameters", {})

alert := object.get(input, ["target", "properties"], null)

lease_key := "flight-monitor"

# The lease as S2 holds it: for the alert actions from their policy context, for the lease
# actions as their target.
held_lease := object.get(input, ["context", "lease", "properties"], null) if alerting

held_lease := alert if leasing

max_lease_ns := 300 * 1000000000

ns(t) := time.parse_rfc3339_ns(t)

warning_codes := {"NOT_REPORTING", "OUTSIDE_PLANNED_AREA"}

breach_codes := {
	"NO_FLIGHT", "OUTSIDE_TIME", "NOT_AUTHORISED", "PERMIT_NOT_GRANTED",
	"OUTSIDE_PERMIT_WINDOW", "OUTSIDE_PERMIT_AREA", "ABOVE_CEILING",
}

severity_of(code) := "WARNING" if code in warning_codes

severity_of(code) := "BREACH" if code in breach_codes

known_code if p.code in (warning_codes | breach_codes)

severity_matches if p.severity == severity_of(p.code)

# --- who --------------------------------------------------------------------------

deny contains reason if some reason in common.deny_for_own_requester

deny contains "this policy does not govern that action" if not governs

deny contains sprintf("only the flight monitor may run %v: alerts come from telemetry", [input.action.api_name]) if {
	governs
	not is_monitor
}

# --- opening ----------------------------------------------------------------------

deny contains sprintf("unknown alert code %v", [p.code]) if {
	opening
	not known_code
}

deny contains sprintf("%v is a %v, not a %v", [p.code, severity_of(p.code), p.severity]) if {
	opening
	known_code
	not severity_matches
}

deny contains "NO_FLIGHT has no flight to link: open it with openDroneAlert" if {
	opening_for_flight
	p.code == "NO_FLIGHT"
}

deny contains sprintf("openDroneAlert is for NO_FLIGHT only; open %v with openFlightAlert, naming the flight", [p.code]) if {
	opening_for_drone
	p.code != "NO_FLIGHT"
}

deny contains sprintf("alert %v already exists", [p.alertId]) if {
	opening
	alert != null
}

# --- one monitor ------------------------------------------------------------------

deny contains "no monitor holds the lease: start it with startMonitorLease" if {
	alerting
	held_lease == null
}

deny contains sprintf("monitor %v does not hold the lease; %v does", [object.get(p, "monitorId", null), held_lease.holder]) if {
	alerting
	held_lease != null
	object.get(p, "monitorId", null) != held_lease.holder
}

# --- the lease --------------------------------------------------------------------

deny contains sprintf("the monitor lease is %v, not %v", [lease_key, p.leaseId]) if {
	leasing
	p.leaseId != lease_key
}

deny contains "a lease cannot end before it is held" if {
	leasing
	ns(p.until) < ns(p.at)
}

deny contains "a lease is held for at most 5 minutes at a time" if {
	leasing
	ns(p.until) - ns(p.at) > max_lease_ns
}

deny contains "the lease already exists: hold it with holdMonitorLease" if {
	starting_lease
	held_lease != null
}

deny contains "no lease yet: start it with startMonitorLease" if {
	holding_lease
	held_lease == null
}

deny contains sprintf("the lease is held by %v until %v", [held_lease.holder, held_lease.expiresAt]) if {
	holding_lease
	held_lease != null
	held_lease.holder != p.holder
	ns(held_lease.expiresAt) > ns(p.at)
}

# --- closing ----------------------------------------------------------------------

deny contains "the alert does not exist" if {
	closing
	alert == null
}

deny contains sprintf("only an OPEN alert can be closed; this one is %v", [object.get(alert, "status", null)]) if {
	closing
	alert != null
	alert.status != "OPEN"
}

deny contains "an alert cannot end before it was first seen" if {
	closing
	alert != null
	time.parse_rfc3339_ns(p.lastAt) < time.parse_rfc3339_ns(alert.firstAt)
}

default allow := false

allow if {
	common.well_formed
	governs
	count(deny) == 0
}
