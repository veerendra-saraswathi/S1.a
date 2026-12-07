# Run with:  make test-compliance
package s2.compliance.monitor_test

import rego.v1

import data.s2.compliance.monitor

# The monitor's service account: flight-monitor, and no operator role.
monitor_account := {"id": "svc-s1a-monitor", "type": "service", "roles": ["viewer", "marking:internal", "flight-monitor"], "tenant_id": "t1"}

operator := {"id": "u-operator", "type": "user", "roles": ["operator", "viewer", "marking:internal"], "tenant_id": "t1"}

closer := {"id": "svc-s1a-closer", "type": "service", "roles": ["viewer", "marking:internal", "flight-closer"], "tenant_id": "t1"}

# The tenant's lease, held by monitor A until 04:43:00.
lease := {
	"object_type": "MonitorLease",
	"primary_key": "flight-monitor",
	"properties": {"leaseId": "flight-monitor", "holder": "mon-a", "renewedAt": "2026-12-15T04:42:00Z", "expiresAt": "2026-12-15T04:43:00Z"},
}

above := {
	"alertId": "ALT-DRN-0002-ABOVE_CEILING-20261215T044200Z",
	"monitorId": "mon-a",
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
	"monitorId": "mon-a",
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

request(actor, action, params, target) := with_lease(actor, action, params, target, lease)

with_lease(actor, action, params, target, held) := {
	"stage": "request",
	"actor": actor,
	"requested_by": actor.id,
	"requested_on_behalf_of": null,
	"action": {"api_name": action, "version": 1, "requires_approval": false, "agent_access": "none"},
	"parameters": params,
	"target": target,
	"context": {"lease": held},
}

shut(params) := object.union(params, {"monitorId": "mon-a"})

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
	monitor.allow with input as closing(shut({"alertId": above.alertId, "lastAt": "2026-12-15T04:43:10Z", "worstValue": 71.5}), open_alert)
}

test_a_closed_alert_cannot_close_again if {
	closed := object.union(open_alert, {"properties": object.union(open_alert.properties, {"status": "CLOSED"})})
	decision := closing(shut({"alertId": above.alertId, "lastAt": "2026-12-15T04:43:10Z"}), closed)
	"only an OPEN alert can be closed; this one is CLOSED" in monitor.deny with input as decision
}

test_an_alert_cannot_end_before_it_began if {
	decision := closing(shut({"alertId": above.alertId, "lastAt": "2026-12-15T04:41:00Z"}), open_alert)
	"an alert cannot end before it was first seen" in monitor.deny with input as decision
}

test_a_missing_alert_cannot_close if {
	decision := closing(shut({"alertId": "ALT-NONE", "lastAt": "2026-12-15T04:43:10Z"}), null)
	"the alert does not exist" in monitor.deny with input as decision
}

test_an_operator_cannot_close_an_alert if {
	decision := request(operator, "closeFlightAlert", shut({"alertId": above.alertId, "lastAt": "2026-12-15T04:43:10Z"}), open_alert)
	not monitor.allow with input as decision
}

# --- one monitor ------------------------------------------------------------------

test_a_monitor_without_the_lease_cannot_open if {
	decision := request(monitor_account, "openFlightAlert", object.union(above, {"monitorId": "mon-b"}), null)
	not monitor.allow with input as decision
	"monitor mon-b does not hold the lease; mon-a does" in monitor.deny with input as decision
}

test_a_monitor_without_the_lease_cannot_open_a_drone_alert if {
	decision := request(monitor_account, "openDroneAlert", object.union(no_flight, {"monitorId": "mon-b"}), null)
	not monitor.allow with input as decision
}

test_a_monitor_without_the_lease_cannot_close if {
	params := {"alertId": above.alertId, "monitorId": "mon-b", "lastAt": "2026-12-15T04:43:10Z"}
	decision := closing(params, open_alert)
	"monitor mon-b does not hold the lease; mon-a does" in monitor.deny with input as decision
}

test_no_alert_opens_before_any_monitor_holds_the_lease if {
	decision := with_lease(monitor_account, "openFlightAlert", above, null, null)
	"no monitor holds the lease: start it with startMonitorLease" in monitor.deny with input as decision
}

# The holder may record even after its lease lapsed, while no one has taken it: a monitor
# that paused keeps its alerts until another takes over.
test_the_holder_records_while_no_one_has_taken_its_lapsed_lease if {
	monitor.allow with input as closing(shut({"alertId": above.alertId, "lastAt": "2026-12-15T04:50:00Z"}), open_alert)
}

leasing(action, holder, at, until, held) := request(monitor_account, action, {"leaseId": "flight-monitor", "holder": holder, "at": at, "until": until}, held)

test_the_first_monitor_starts_the_lease if {
	monitor.allow with input as leasing("startMonitorLease", "mon-a", "2026-12-15T04:40:00Z", "2026-12-15T04:41:00Z", null)
}

test_a_lease_that_exists_is_not_started_again if {
	decision := leasing("startMonitorLease", "mon-b", "2026-12-15T04:40:00Z", "2026-12-15T04:41:00Z", lease)
	"the lease already exists: hold it with holdMonitorLease" in monitor.deny with input as decision
}

test_the_holder_renews_its_lease if {
	monitor.allow with input as leasing("holdMonitorLease", "mon-a", "2026-12-15T04:42:20Z", "2026-12-15T04:43:20Z", lease)
}

test_the_holder_renews_even_after_it_lapsed if {
	monitor.allow with input as leasing("holdMonitorLease", "mon-a", "2026-12-15T04:45:00Z", "2026-12-15T04:46:00Z", lease)
}

test_another_monitor_waits_while_the_lease_is_held if {
	decision := leasing("holdMonitorLease", "mon-b", "2026-12-15T04:42:30Z", "2026-12-15T04:43:30Z", lease)
	not monitor.allow with input as decision
	"the lease is held by mon-a until 2026-12-15T04:43:00Z" in monitor.deny with input as decision
}

test_another_monitor_takes_a_lapsed_lease if {
	monitor.allow with input as leasing("holdMonitorLease", "mon-b", "2026-12-15T04:43:00Z", "2026-12-15T04:44:00Z", lease)
}

test_the_holder_gives_the_lease_up if {
	monitor.allow with input as leasing("holdMonitorLease", "mon-a", "2026-12-15T04:42:30Z", "2026-12-15T04:42:30Z", lease)
}

test_a_lease_is_not_held_for_long if {
	decision := leasing("holdMonitorLease", "mon-a", "2026-12-15T04:42:30Z", "2026-12-15T04:48:00Z", lease)
	"a lease is held for at most 5 minutes at a time" in monitor.deny with input as decision
}

test_a_lease_does_not_end_before_it_is_held if {
	decision := leasing("holdMonitorLease", "mon-a", "2026-12-15T04:42:30Z", "2026-12-15T04:42:00Z", lease)
	"a lease cannot end before it is held" in monitor.deny with input as decision
}

test_a_lease_must_be_started_before_it_is_held if {
	decision := leasing("holdMonitorLease", "mon-a", "2026-12-15T04:40:00Z", "2026-12-15T04:41:00Z", null)
	"no lease yet: start it with startMonitorLease" in monitor.deny with input as decision
}

test_there_is_one_lease if {
	params := {"leaseId": "other", "holder": "mon-a", "at": "2026-12-15T04:40:00Z", "until": "2026-12-15T04:41:00Z"}
	decision := request(monitor_account, "startMonitorLease", params, null)
	"the monitor lease is flight-monitor, not other" in monitor.deny with input as decision
}

test_an_operator_cannot_take_the_lease if {
	params := {"leaseId": "flight-monitor", "holder": "u-operator", "at": "2026-12-15T04:43:00Z", "until": "2026-12-15T04:44:00Z"}
	decision := request(operator, "holdMonitorLease", params, lease)
	"only the flight monitor may run holdMonitorLease: alerts come from telemetry" in monitor.deny with input as decision
}

# --- scope ------------------------------------------------------------------------

test_it_governs_nothing_else if {
	decision := request(monitor_account, "closeFlight", {}, null)
	"this policy does not govern that action" in monitor.deny with input as decision
}
