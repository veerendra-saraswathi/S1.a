# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Verify a flight's evidence bundle offline, without S2.

    uv run tools/evidence/verify.py evidence/FLT-DEMO-0008-20261130T180000Z.zip
    make verify-evidence BUNDLE=evidence/FLT-DEMO-0008-....zip

Standard library only, plus the policy engine to re-run decisions: `opa` on the PATH, or
Docker (openpolicyagent/opa). It checks, and fails on, any of:

1. a file the manifest does not list, or whose SHA-256 differs from it;
2. an audit entry whose hash does not re-compute from its content and the hash before it
   (the same computation S2's database makes), or that is redacted;
3. two consecutive entries (seq n, n+1) that do not link;
4. a decision citing a policy input the bundle lacks, or whose bytes do not hash to the
   digest the entry cites;
5. a decision that the bundle's policies, re-run on its kept input, decide differently.

It says what it cannot prove: that the entries belong to S2's chain (they are linked only
where consecutive, and the chain is not anchored outside S2), that the policies are those
served at decision time, and that `record/flight.json` (the state at export) is current.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

FORMAT = "s2-flight-evidence/1"
OPA_IMAGE = "openpolicyagent/opa:1.20.2"

# --------------------------------------------------------------------------- #
# Re-computing an entry's hash. A copy of S2's reference, packages/s2-common/src/
# s2_common/audit_hash.py; the format is in S2's docs/architecture/audit-hash.md.
# --------------------------------------------------------------------------- #

HASHED_FIELDS = (
    "id",
    "tenant_id",
    "seq",
    "occurred_at",
    "actor_type",
    "actor_id",
    "on_behalf_of",
    "event_type",
    "resource_type",
    "resource_id",
    "outcome",
    "policy_decision_id",
    "trace_id",
    "details",
)
_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _string(value: str) -> str:
    out = []
    for ch in value:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ch < " ":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def jsonb_text(value: Any) -> str:
    """`value` rendered as PostgreSQL renders the equivalent jsonb as text."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return format(Decimal(repr(value)), "f")
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list):
        return "[" + ", ".join(jsonb_text(v) for v in value) + "]"
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
        return "{" + ", ".join(f"{_string(k)}: {jsonb_text(value[k])}" for k in keys) + "}"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def entry_hash(entry: dict[str, Any]) -> str:
    fields = {name: entry[name] for name in HASHED_FIELDS}
    moment = datetime.fromisoformat(entry["occurred_at"]).astimezone(UTC)
    fields["occurred_at"] = moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return hashlib.sha256(bytes.fromhex(entry["prev_hash"]) + jsonb_text(fields).encode()).hexdigest()


# --------------------------------------------------------------------------- #
# Re-running decisions
# --------------------------------------------------------------------------- #


def outcome(body: dict[str, Any]) -> tuple[bool, list[str]]:
    """OPA's answer read as S2 reads it (s2_common/opa.py): allow true and nothing denied."""
    result = body.get("result")
    if not isinstance(result, dict):
        return False, ["policy returned no decision"]
    deny = result.get("deny") or []
    reasons = sorted(str(r) for r in deny) if isinstance(deny, list) else ["malformed deny set"]
    allowed = result.get("allow") is True and not reasons
    if not allowed and not reasons:
        reasons = ["not allowed by policy"]
    return allowed, reasons


class Opa:
    """A throwaway policy engine serving only the bundle's policies, on localhost."""

    def __init__(self, policies: Path) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        address = f"127.0.0.1:{self.port}"
        if shutil.which("opa"):
            command = ["opa", "run", "--server", f"--addr={address}", str(policies)]
            self.container = None
        elif shutil.which("docker"):
            self.container = f"evidence-opa-{self.port}"
            command = [
                "docker", "run", "--rm", "--name", self.container, "-p", f"{address}:8181",
                "-v", f"{policies}:/policies:ro", OPA_IMAGE, "run", "--server", "--addr=0.0.0.0:8181", "/policies",
            ]  # fmt: skip
        else:
            sys.exit("re-running decisions needs `opa` on the PATH or Docker; --no-rerun skips it")
        self.process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                sys.exit(f"the policy engine stopped: {self.process.stderr.read().decode()[:500]}")
            try:
                with urllib.request.urlopen(f"http://{address}/health", timeout=1) as r:
                    if r.status == 200:
                        return
            except OSError:
                time.sleep(0.3)
        self.close()
        sys.exit("the policy engine did not start within a minute")

    def decide(self, path: str, body: bytes) -> tuple[bool, list[str]]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/data/{path}",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as r:
            return outcome(json.loads(r.read()))

    def close(self) -> None:
        if self.container:
            subprocess.run(["docker", "stop", "-t", "1", self.container], capture_output=True, check=False)
        self.process.terminate()
        self.process.wait(timeout=10)


# --------------------------------------------------------------------------- #
# The checks
# --------------------------------------------------------------------------- #


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.notes: list[str] = []

    def fail(self, message: str) -> None:
        self.failures.append(message)

    def note(self, message: str) -> None:
        self.notes.append(message)


def policy_of(entry: dict[str, Any]) -> dict[str, str] | None:
    policy = (entry.get("details") or {}).get("policy")
    return policy if isinstance(policy, dict) else None


def check_files(z: zipfile.ZipFile, report: Report) -> dict[str, Any]:
    manifest = json.loads(z.read("manifest.json"))
    if manifest.get("format") != FORMAT:
        report.fail(f"not a {FORMAT} bundle: {manifest.get('format')!r}")
    listed = manifest.get("files") or {}
    present = set(z.namelist()) - {"manifest.json"}
    for name in sorted(present - set(listed)):
        report.fail(f"{name}: in the bundle but not in its manifest")
    for name, digest in sorted(listed.items()):
        if name not in present:
            report.fail(f"{name}: in the manifest but missing")
        elif hashlib.sha256(z.read(name)).hexdigest() != digest:
            report.fail(f"{name}: its SHA-256 is not the manifest's")
    return manifest


def check_entries(entries: list[dict[str, Any]], report: Report) -> int:
    links = 0
    for before, entry in zip([None, *entries], entries, strict=False):
        seq = entry.get("seq")
        if entry.get("redacted"):
            report.fail(f"seq {seq}: redacted, so it cannot be re-hashed")
            continue
        try:
            if entry_hash(entry) != entry["entry_hash"]:
                report.fail(f"seq {seq}: its content does not hash to its entry_hash")
        except (KeyError, TypeError, ValueError) as exc:
            report.fail(f"seq {seq}: cannot be re-hashed ({exc})")
            continue
        if before is not None and seq == before["seq"] + 1:
            if entry["prev_hash"] != before["entry_hash"]:
                report.fail(f"seq {seq}: does not link to seq {before['seq']}")
            else:
                links += 1
    return links


def check_inputs(z: zipfile.ZipFile, entries: list[dict[str, Any]], report: Report) -> dict[str, bytes]:
    inputs: dict[str, bytes] = {}
    for entry in entries:
        policy = policy_of(entry)
        if policy is None:
            continue
        digest = policy.get("input", "")
        name = f"policy-inputs/{digest}.json"
        if name not in z.namelist():
            report.fail(f"seq {entry['seq']}: cites policy input {digest[:12]}…, which the bundle lacks")
            continue
        body = z.read(name)
        if hashlib.sha256(body).hexdigest() != digest:
            report.fail(f"{name}: does not hash to its digest")
            continue
        inputs[digest] = body
    return inputs


def rerun(z: zipfile.ZipFile, entries: list[dict[str, Any]], inputs: dict[str, bytes], report: Report) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in z.namelist():
            if name.startswith("policies/") and name.endswith(".rego"):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(name))
        opa = Opa(root / "policies")
        try:
            cache: dict[tuple[str, str], tuple[bool, list[str]]] = {}
            count = 0
            for entry in entries:
                policy = policy_of(entry)
                if policy is None or policy.get("input") not in inputs:
                    continue
                key = (policy["path"], policy["input"])
                if key not in cache:
                    cache[key] = opa.decide(policy["path"], inputs[policy["input"]])
                allowed, reasons = cache[key]
                recorded = (entry.get("details") or {}).get("reasons")
                if entry["event_type"] == "action.denied":
                    if allowed or sorted(recorded or []) != reasons:
                        report.fail(f"seq {entry['seq']}: refused for {recorded}, but re-run gives {reasons or 'allow'}")
                elif not allowed:
                    report.fail(f"seq {entry['seq']}: {entry['event_type']}, but re-run refuses it: {reasons}")
                count += 1
            return count
        finally:
            opa.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--no-rerun", action="store_true", help="skip re-running decisions (no opa or Docker)")
    args = parser.parse_args()

    report = Report()
    with zipfile.ZipFile(args.bundle) as z:
        manifest = check_files(z, report)
        entries = sorted(json.loads(z.read("audit/entries.json")), key=lambda e: e["seq"])
        links = check_entries(entries, report)
        inputs = check_inputs(z, entries, report)
        decisions = [e for e in entries if policy_of(e)]
        legacy = [
            e["seq"]
            for e in entries
            if not policy_of(e) and e["event_type"] in {"action.requested", "action.executed", "action.denied"}
        ]
        reran = 0 if args.no_rerun or not inputs else rerun(z, entries, inputs, report)

    flight = manifest.get("flight")
    print(f"{args.bundle}: flight {flight}, exported {manifest.get('exported_at')} by {manifest.get('exported_by')}")
    print(f"  files            {len(manifest.get('files', {}))} listed, digests checked")
    print(f"  audit entries    {len(entries)} re-hashed; {links} consecutive links checked")
    print(f"  policy inputs    {len(inputs)} present and matching their digests")
    if args.no_rerun:
        print(f"  decisions        {len(decisions)} cite kept inputs; not re-run (--no-rerun)")
    else:
        print(f"  decisions        {reran} of {len(decisions)} re-run with the bundle's policies, same outcome")
    if legacy:
        report.note(f"{len(legacy)} decisions predate S2 keeping inputs and cannot be re-run: seq {legacy[:10]}…")
    for e in entries:
        d = e.get("details") or {}
        if (d.get("parameters") or {}).get("flightId") == flight and e["event_type"] in {"action.executed", "action.denied"}:
            print(f"    seq {e['seq']:>6} {e['event_type']:<16} {d.get('action') or e['resource_id']}")
    chain = manifest.get("chain", {})
    report.note(
        "Not proven offline: that these entries are in S2's chain (linked only where consecutive; the chain is"
        f" not anchored outside S2). Compare with S2's /v1/audit, or a recorded head (seq {chain.get('head_seq')})."
    )
    report.note("Not proven: that the bundle's policies are the ones served when each decision was made.")
    report.note("record/flight.json is the state at export, for reading; nothing above relies on it.")

    for note in report.notes:
        print(f"  note: {note}")
    if report.failures:
        print(f"FAILED: {len(report.failures)} problem(s)")
        for failure in report.failures:
            print(f"  - {failure}")
        sys.exit(1)
    print("VERIFIED")


if __name__ == "__main__":
    main()
