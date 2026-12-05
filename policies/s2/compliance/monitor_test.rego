# Run with:  make test-compliance
package s2.compliance.monitor_test

import rego.v1

import data.s2.compliance.monitor

# The monitor's service account: flight-monitor, and no operator role.
monitor_account := {"id": "svc-s1a-monitor", "type": "service", "roles": ["viewer", "marking:internal", "flight-monitor"], "tenant_id": "t1"}

operator := {"id": "u-operator", "type": "user", "roles": ["operator", "viewer", "marking:internal"], "tenant_id": "t1"}

closer := {"id": "svc-s1a-closer", "type": "service", "roles": ["viewer", "marking:internal", "flight-closer"], "tenant_id": "t1"}

above := {
	"alertId": "ALT-DRN-0002-ABOVE_CEILING-20261215T044200Z",
	"droneId": "DRN-0002",
	"flightId": "FLT-0002",
	"permitId": "AUTH-FLT-0002",
	"code": "ABOVE_CEILING",
	"severity": "BREACH",
	"message": "70 m above take-off, ceiling 60 m",
	"firstAt": "2026-12-15T04:42:00Z",
	"where": {"type": "Point", "coordinates": [78.3489, 17.4401]},
}

no_flight := {
	"alertId": "ALT-DRN-0001-NO_FLIGHT-20261215T044200Z",
	"droneId": "DRN-0001",
	"code": "NO_FLIGHT",
	"severity": "BREACH",
	"message": "Flying with no flight planned for now",
	"firstAt": "2026-12-15T04:42:00Z",
}

open_alert := {
	"object_type": "FlightAlert",
	"primary_key": above.alertId,
	"properties": {"alertId": above.alertId, "status": "OPEN", "code": "ABOVE_CEILING", "firstAt": "2026-12-15T04:42:00Z"},
}

request(actor, action, params, target) := {
	"stage": "request",
	"actor": actor,
	"requested_by": actor.id,
	"requested_on_behalf_of": null,
	"action": {"api_name": action, "version": 1, "requires_approval": false, "agent_access": "none"},
	"parameters": params,
	"target": target,
}

closing(params, target) := request(monitor_account, "closeFlightAlert", params, target)

# --- opening ----------------------------------------------------------------------

test_the_monitor_opens_a_flight_alert if monitor.allow with input as request(monitor_account, "openFlightAlert", above, null)

test_the_monitor_opens_a_no_flight_alert if monitor.allow with input as request(monitor_account, "openDroneAlert", no_flight, null)

test_a_warning_opens_as_a_warning if {
	warning := object.union(above, {"code": "OUTSIDE_PLANNED_AREA", "severity": "WARNING"})
	monitor.allow with input as request(monitor_account, "openFlightAlert", warning, null)
}

test_an_operator_cannot_open_an_alert if {
	decision := request(operator, "openFlightAlert", above, null)
	not monitor.allow with input as decision
	"only the flight monitor may run openFlightAlert: alerts come from telemetry" in monitor.deny with input as decision
}

test_the_closer_cannot_open_an_alert if not monitor.allow with input as request(closer, "openFlightAlert", above, null)

test_a_breach_cannot_be_downgraded if {
	decision := request(monitor_account, "openFlightAlert", object.union(above, {"severity": "WARNING"}), null)
	not monitor.allow with input as decision
	"ABOVE_CEILING is a BREACH, not a WARNING" in monitor.deny with input as decision
}

test_an_unknown_code_is_refused if {
	decision := request(monitor_account, "openFlightAlert", object.union(above, {"code": "LOW_BATTERY"}), null)
	"unknown alert code LOW_BATTERY" in monitor.deny with input as decision
}

test_no_flight_must_open_without_a_flight if {
	params := object.union(no_flight, {"flightId": "FLT-0002"})
	decision := request(monitor_account, "openFlightAlert", params, null)
	"NO_FLIGHT has no flight to link: open it with openDroneAlert" in monitor.deny with input as decision
}

test_a_flight_alert_cannot_open_as_a_drone_alert if {
	decision := request(monitor_account, "openDroneAlert", above, null)
	not monitor.allow with input as decision
}

test_an_existing_alert_cannot_be_opened_again if {
	decision := request(monitor_account, "openFlightAlert", above, open_alert)
	sprintf("alert %v already exists", [above.alertId]) in monitor.deny with input as decision
}

# --- closing ----------------------------------------------------------------------

test_the_monitor_closes_an_open_alert if {
	monitor.allow with input as closing({"alertId": above.alertId, "lastAt": "2026-12-15T04:43:10Z", "worstValue": 71.5}, open_alert)
}

test_a_closed_alert_cannot_close_again if {
	closed := object.union(open_alert, {"properties": object.union(open_alert.properties, {"status": "CLOSED"})})
	decision := closing({"alertId": above.alertId, "lastAt": "2026-12-15T04:43:10Z"}, closed)
	"only an OPEN alert can be closed; this one is CLOSED" in monitor.deny with input as decision
}

test_an_alert_cannot_end_before_it_began if {
	decision := closing({"alertId": above.alertId, "lastAt": "2026-12-15T04:41:00Z"}, open_alert)
	"an alert cannot end before it was first seen" in monitor.deny with input as decision
}

test_a_missing_alert_cannot_close if {
	decision := closing({"alertId": "ALT-NONE", "lastAt": "2026-12-15T04:43:10Z"}, null)
	"the alert does not exist" in monitor.deny with input as decision
}

test_an_operator_cannot_close_an_alert if {
	decision := request(operator, "closeFlightAlert", {"alertId": above.alertId, "lastAt": "2026-12-15T04:43:10Z"}, open_alert)
	not monitor.allow with input as decision
}

# --- scope ------------------------------------------------------------------------

test_it_governs_nothing_else if {
	decision := request(monitor_account, "closeFlight", {}, null)
	"this policy does not govern that action" in monitor.deny with input as decision
}
