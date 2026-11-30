# Run with:  make test-compliance
#
# For every rule: the complete case passes it, and one change to the case fails it,
# with that rule alone. Then the exemptions, and the stricter readings.
package s2.compliance.india_test

import rego.v1

import data.s2.compliance.india
import data.s2.compliance.profile

# A commercial survey in a green zone, with everything on the record.
complete := {
	"flight": {
		"flight_id": "FLT-0001",
		"commercial": true,
		"window_start": "2027-01-10T04:30:00Z",
		"window_end": "2027-01-10T06:00:00Z",
		"ceiling_m": 100,
		"zone": "GREEN",
		"area_within_authorisation": null,
	},
	"aircraft": {"drone_id": "DRN-0001", "model": "Garuda X4"},
	"registration": {"uin": "UA0000000001", "category": "SMALL", "status": "ACTIVE"},
	"type_certificates": [{"certificate_no": "TC-0042", "model": "Garuda X4", "valid_until": "2028-06-30"}],
	"pilot_certificates": [{"certificate_no": "RPC-7781", "categories": ["MICRO", "SMALL"], "valid_until": "2030-02-01"}],
	"insurance": [{"policy_no": "POL-11", "valid_from": "2026-04-01", "valid_until": "2027-03-31"}],
	"authorisation": null,
	"build": {"build_id": "BLD-FC-2026.11.4", "status": "CLEARED_FOR_FLIGHT"},
	"open_flight_critical_anomalies": 0,
	"maintenance_overdue": false,
}

# The complete case with some fields replaced (objects merge, other values replace).
with_changes(changes) := object.union(complete, changes)

rules_of(c) := {v.rule | some v in india.violations with input as {"case": c}}

# A yellow-zone flight with a permission that contains it.
yellow := with_changes({
	"flight": {"zone": "YELLOW", "ceiling_m": 90, "area_within_authorisation": true},
	"authorisation": {
		"status": "GRANTED",
		"zone": "YELLOW",
		"ceiling_m": 100,
		"window_start": "2027-01-10T04:00:00Z",
		"window_end": "2027-01-10T08:00:00Z",
	},
})

# --- the complete cases pass -----------------------------------------------------

test_complete_green_flight_passes if {
	rules_of(complete) == set()
	profile.allowed with input as {"case": complete}
}

test_complete_yellow_flight_passes if rules_of(yellow) == set()

# --- IN-REG-1 ------------------------------------------------------------------

test_reg_no_registration_fails if {
	# Without a registration the category is unknown, so no exemption applies. The type
	# certificate and insurance still hold; no pilot certificate can cover an unknown
	# category, so IN-RPC-1 fails too.
	rules_of(with_changes({"registration": null})) == {"IN-REG-1", "IN-RPC-1"}
}

test_reg_suspended_fails if rules_of(with_changes({"registration": {"status": "SUSPENDED"}})) == {"IN-REG-1"}

test_reg_empty_uin_fails if rules_of(with_changes({"registration": {"uin": ""}})) == {"IN-REG-1"}

# Stricter reading: nano drones are registered too.
test_reg_nano_still_needs_registration if {
	rules_of(with_changes({"registration": {"category": "NANO", "status": "DEREGISTERED"}})) == {"IN-REG-1"}
}

# --- IN-TC-1 -------------------------------------------------------------------

test_tc_expired_fails if {
	rules_of(with_changes({"type_certificates": [{"certificate_no": "TC-0042", "model": "Garuda X4", "valid_until": "2027-01-09"}]})) == {"IN-TC-1"}
}

test_tc_other_model_fails if {
	rules_of(with_changes({"type_certificates": [{"certificate_no": "TC-0042", "model": "Garuda X6", "valid_until": "2028-06-30"}]})) == {"IN-TC-1"}
}

# Valid through the last day: a certificate ending on the flight's date still covers it.
test_tc_valid_through_its_last_day if {
	rules_of(with_changes({"type_certificates": [{"certificate_no": "TC-0042", "model": "Garuda X4", "valid_until": "2027-01-10"}]})) == set()
}

# The reason names the model; a case without one must still fail, not go silent.
test_tc_missing_model_still_fails if {
	some v in india.violations with input as {"case": json.remove(complete, ["aircraft/model"])}
	v.reason == "IN-TC-1 (unconfirmed): no type certificate for model (unknown) is valid for the whole flight"
}

# Two missing models are not a match.
test_tc_null_models_do_not_match if {
	c := with_changes({
		"aircraft": {"model": null},
		"type_certificates": [{"certificate_no": "TC-0042", "model": null, "valid_until": "2028-06-30"}],
	})
	rules_of(c) == {"IN-TC-1"}
}

test_tc_nano_exempt if {
	rules_of(with_changes({"registration": {"category": "NANO"}, "type_certificates": []})) == set()
}

# --- IN-RPC-1 ------------------------------------------------------------------

test_rpc_missing_fails if rules_of(with_changes({"pilot_certificates": []})) == {"IN-RPC-1"}

test_rpc_wrong_category_fails if {
	rules_of(with_changes({"pilot_certificates": [{"certificate_no": "RPC-7781", "categories": ["MICRO"], "valid_until": "2030-02-01"}]})) == {"IN-RPC-1"}
}

test_rpc_expired_fails if {
	rules_of(with_changes({"pilot_certificates": [{"certificate_no": "RPC-7781", "categories": ["SMALL"], "valid_until": "2026-12-31"}]})) == {"IN-RPC-1"}
}

test_rpc_micro_non_commercial_exempt if {
	rules_of(with_changes({
		"registration": {"category": "MICRO"},
		"flight": {"commercial": false},
		"pilot_certificates": [],
	})) == set()
}

test_rpc_micro_commercial_needs_certificate if {
	rules_of(with_changes({"registration": {"category": "MICRO"}, "pilot_certificates": []})) == {"IN-RPC-1"}
}

# Stricter reading: commercial unknown is treated as commercial.
test_rpc_micro_commercial_unknown_needs_certificate if {
	c := json.remove(with_changes({"registration": {"category": "MICRO"}, "pilot_certificates": []}), ["flight/commercial"])
	rules_of(c) == {"IN-RPC-1"}
}

test_rpc_nano_exempt if {
	rules_of(with_changes({"registration": {"category": "NANO"}, "pilot_certificates": []})) == set()
}

# --- IN-INS-1 ------------------------------------------------------------------

test_ins_missing_fails if rules_of(with_changes({"insurance": []})) == {"IN-INS-1"}

test_ins_lapses_before_flight_fails if {
	rules_of(with_changes({"insurance": [{"policy_no": "POL-11", "valid_from": "2026-01-01", "valid_until": "2027-01-09"}]})) == {"IN-INS-1"}
}

test_ins_starts_after_flight_fails if {
	rules_of(with_changes({"insurance": [{"policy_no": "POL-12", "valid_from": "2027-01-11", "valid_until": "2028-01-10"}]})) == {"IN-INS-1"}
}

test_ins_nano_exempt if {
	rules_of(with_changes({"registration": {"category": "NANO"}, "insurance": []})) == set()
}

# --- IN-AIR-1 ------------------------------------------------------------------

test_air_green_above_ceiling_fails if rules_of(with_changes({"flight": {"ceiling_m": 121}})) == {"IN-AIR-1"}

test_air_green_at_ceiling_passes if rules_of(with_changes({"flight": {"ceiling_m": 120}})) == set()

# Rego orders null below every number; a missing ceiling must not pass as "at or below".
test_air_null_ceiling_fails if rules_of(with_changes({"flight": {"ceiling_m": null}})) == {"IN-AIR-1"}

test_air_yellow_null_permitted_ceiling_fails if {
	rules_of(object.union(yellow, {"authorisation": {"ceiling_m": null}})) == {"IN-AIR-1"}
}

test_air_unknown_zone_fails if rules_of(with_changes({"flight": {"zone": "BLUE"}})) == {"IN-AIR-1"}

test_air_yellow_without_permission_fails if rules_of(object.union(yellow, {"authorisation": null})) == {"IN-AIR-1"}

test_air_yellow_permission_only_requested_fails if {
	rules_of(object.union(yellow, {"authorisation": {"status": "REQUESTED"}})) == {"IN-AIR-1"}
}

test_air_yellow_permission_for_other_zone_fails if {
	rules_of(object.union(yellow, {"authorisation": {"zone": "RED"}})) == {"IN-AIR-1"}
}

test_air_yellow_flight_outlasts_window_fails if {
	rules_of(object.union(yellow, {"flight": {"window_end": "2027-01-10T09:00:00Z"}})) == {"IN-AIR-1"}
}

test_air_yellow_above_permitted_ceiling_fails if rules_of(object.union(yellow, {"flight": {"ceiling_m": 110}})) == {"IN-AIR-1"}

test_air_yellow_outside_area_fails if {
	rules_of(object.union(yellow, {"flight": {"area_within_authorisation": false}})) == {"IN-AIR-1"}
}

# The area check is PostGIS's: not done means not passed.
test_air_yellow_area_unchecked_fails if {
	rules_of(object.union(yellow, {"flight": {"area_within_authorisation": null}})) == {"IN-AIR-1"}
}

test_air_red_needs_red_permission if {
	red := object.union(yellow, {"flight": {"zone": "RED"}, "authorisation": {"zone": "RED"}})
	rules_of(red) == set()
	rules_of(object.union(red, {"authorisation": {"zone": "YELLOW"}})) == {"IN-AIR-1"}
}

test_air_bad_window_fails_closed if {
	"IN-AIR-1" in rules_of(with_changes({"flight": {"window_start": "tomorrow morning"}}))
}

# --- IN-SW-1 -------------------------------------------------------------------

test_sw_bench_passed_only_fails if rules_of(with_changes({"build": {"status": "BENCH_PASSED"}})) == {"IN-SW-1"}

test_sw_no_build_fails if rules_of(with_changes({"build": null})) == {"IN-SW-1"}

# --- IN-MX-1 -------------------------------------------------------------------

test_mx_open_anomaly_fails if rules_of(with_changes({"open_flight_critical_anomalies": 1})) == {"IN-MX-1"}

test_mx_overdue_fails if rules_of(with_changes({"maintenance_overdue": true})) == {"IN-MX-1"}

test_mx_unknown_fails if rules_of(json.remove(complete, ["maintenance_overdue"])) == {"IN-MX-1"}

# --- reasons and the catalogue -------------------------------------------------

test_unconfirmed_rule_says_so if {
	some v in india.violations with input as {"case": with_changes({"insurance": []})}
	v.rule == "IN-INS-1"
	v.status == "TO_CONFIRM"
	v.reason == "IN-INS-1 (unconfirmed): no third-party insurance covers the whole flight"
}

test_confirmed_rule_has_no_mark if {
	some v in india.violations with input as {"case": with_changes({"build": null})}
	v.reason == "IN-SW-1: the build on the aircraft is not cleared for flight"
}

# Until a qualified person has checked the official text, no regulatory rule may claim
# to be confirmed. Marking one CONFIRMED means changing this test in the same commit.
status_honest(rule) if rule.kind == "COMPANY"

status_honest(rule) if rule.status == "TO_CONFIRM"

test_every_regulatory_rule_is_unconfirmed_and_sourced if {
	every _, rule in india.catalogue {
		count(rule.sources) > 0
		status_honest(rule)
	}
}

test_an_empty_case_is_refused_by_every_rule if {
	rules_of({}) == {"IN-REG-1", "IN-TC-1", "IN-RPC-1", "IN-INS-1", "IN-AIR-1", "IN-SW-1", "IN-MX-1"}
	not profile.allowed with input as {"case": {}}
}
