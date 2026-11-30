# The active regulatory profile. The pre-flight gate (C1) asks this package, so changing
# country is one line here, and a new country is a new file beside india.rego.
package s2.compliance.profile

import rego.v1

import data.s2.compliance.india

active := "india"

violations := india.violations

catalogue := india.catalogue

allowed if count(violations) == 0
