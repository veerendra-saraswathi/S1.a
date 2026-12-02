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
5. a policy revision whose kept modules do not hash to it, a decision citing a revision the
   bundle lacks, or a decision that its own revision's policies, re-run on its kept input,
   decide differently (decisions from before S2 recorded revisions are re-run on the
   policies served at export, and said to be);
6. with an anchor in the bundle: an entry it covers without a valid Merkle inclusion proof
   against the anchor's root, or an anchor for another tenant; and with `--anchor-copy`
   (the anchor fetched from the locked bucket independently, `fetch_anchor.py`), an anchor
   that differs from that copy; and an anchor that names the anchor before it
   (format s2-audit-anchor/2) with a consistency proof that does not show it extends it.

7. a document an entry or the record names (`s2-document:sha256:<hex>`) that the bundle
   lacks, or whose bytes do not hash to that digest.

It says what it cannot prove: without `--anchor-copy`, that the bundle's anchor is the one
in the bucket; that every earlier anchor is consistent with this one (that is
`check_history.py`'s job: it walks the bucket); for decisions from before S2 recorded policy revisions, that the policies
are those served at decision time; and that `record/flight.json` (the state at export)
is current.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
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
DOCUMENT_REF = re.compile(r"s2-document:sha256:([0-9a-f]{64})")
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
# Merkle inclusion and consistency (RFC 6962 / 9162). A copy of S2's
# packages/s2-common/src/s2_common/merkle.py.
# --------------------------------------------------------------------------- #


def leaf_hash(entry_hash: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + entry_hash).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def verify_inclusion(index: int, size: int, leaf: bytes, path: list[bytes], expected_root: bytes) -> bool:
    if not 0 <= index < size:
        return False
    fn, sn, r = index, size - 1, leaf
    for p in path:
        if sn == 0:
            return False
        if fn % 2 == 1 or fn == sn:
            r = node_hash(p, r)
            if fn % 2 == 0:
                while fn % 2 == 0 and fn != 0:
                    fn >>= 1
                    sn >>= 1
        else:
            r = node_hash(r, p)
        fn >>= 1
        sn >>= 1
    return sn == 0 and r == expected_root


def verify_consistency(first: int, second: int, first_root: bytes, second_root: bytes, path: list[bytes]) -> bool:
    """RFC 9162 2.1.4.2: the tree of `first` leaves is a prefix of the tree of `second`."""
    if not 0 < first <= second:
        return False
    if first == second:
        return not path and first_root == second_root
    if not path and first & (first - 1):
        return False
    proof = list(path)
    if first & (first - 1) == 0:
        proof.insert(0, first_root)
    fn, sn = first - 1, second - 1
    while fn & 1:
        fn >>= 1
        sn >>= 1
    fr = sr = proof[0]
    for c in proof[1:]:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            fr = node_hash(c, fr)
            sr = node_hash(c, sr)
            if not fn & 1:
                while not fn & 1 and fn != 0:
                    fn >>= 1
                    sn >>= 1
        else:
            sr = node_hash(sr, c)
        fn >>= 1
        sn >>= 1
    return sn == 0 and fr == first_root and sr == second_root


def check_link(anchor: dict[str, Any]) -> str | None:
    """An anchor's link to the one before it: None if it holds (or there is none), else why not."""
    previous = anchor.get("previous")
    if previous is None:
        return None
    try:
        ok = verify_consistency(
            previous["tree_size"],
            anchor["tree_size"],
            bytes.fromhex(previous["root"]),
            bytes.fromhex(anchor["root"]),
            [bytes.fromhex(h) for h in previous["consistency"]],
        )
    except (KeyError, TypeError, ValueError) as exc:
        return f"its link to the anchor before it is malformed ({exc!r})"
    if not ok:
        return f"its consistency proof does not show it extends the anchor of {previous['tree_size']} before it"
    return None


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


def check_anchor(
    z: zipfile.ZipFile, entries: list[dict[str, Any]], report: Report, copy: bytes | None
) -> tuple[int, int] | None:
    """Each covered entry proven in the anchored tree. Returns (tree size, entries proven)."""
    if "anchor/anchor.json" not in z.namelist():
        report.note("No anchor in the bundle: nothing places these entries in S2's chain.")
        return None
    body = z.read("anchor/anchor.json")
    anchor = json.loads(body)
    proofs = {p["seq"]: p for p in json.loads(z.read("anchor/proofs.json"))["proofs"]}
    size, tree_root = anchor["tree_size"], bytes.fromhex(anchor["root"])
    if copy is not None and copy != body:
        report.fail("the bundle's anchor differs from the copy fetched from the bucket")
    broken = check_link(anchor)
    if broken:
        report.fail(f"the anchor: {broken}")
    proven = 0
    for entry in entries:
        seq = entry["seq"]
        if entry.get("tenant_id") != anchor["tenant_id"]:
            report.fail(f"seq {seq}: the anchor is for another tenant")
            continue
        if seq > size:
            report.note(f"seq {seq} is newer than the anchor (tree of {size}): not proven in the chain")
            continue
        proof = proofs.get(seq)
        if proof is None:
            report.fail(f"seq {seq}: no inclusion proof against the anchor")
            continue
        if proof["entry_hash"] != entry["entry_hash"]:
            report.fail(f"seq {seq}: its proof is for another entry hash")
            continue
        path = [bytes.fromhex(h) for h in proof["path"]]
        if not verify_inclusion(seq - 1, size, leaf_hash(bytes.fromhex(entry["entry_hash"])), path, tree_root):
            report.fail(f"seq {seq}: its inclusion proof does not reach the anchored root")
            continue
        if seq == size and entry["entry_hash"] != anchor["head_hash"]:
            report.fail(f"seq {seq}: is the anchor's head, but its hash is not the anchor's head_hash")
            continue
        proven += 1
    return size, proven


def check_documents(z: zipfile.ZipFile, entries: list[dict[str, Any]], report: Report) -> tuple[int, int]:
    """Each document the entries name, present and hashing to its digest. Returns (named, by the chain).

    The entries' references are what count: their hashes are checked and anchored, so a
    digest named there is one the chain commits to. Those named only in record/flight.json
    (the state at export) are checked too, and said to be.
    """
    by_chain = set(DOCUMENT_REF.findall(json.dumps(entries)))
    record = set(DOCUMENT_REF.findall(z.read("record/flight.json").decode())) if "record/flight.json" in z.namelist() else set()
    named = by_chain | record
    names = set(z.namelist())
    for sha in sorted(named):
        path = f"documents/{sha}"
        if path not in names:
            report.fail(f"document {sha[:16]}… is named {'by the audit chain' if sha in by_chain else 'by the record'} but not in the bundle")
            continue
        if hashlib.sha256(z.read(path)).hexdigest() != sha:
            report.fail(f"document {sha[:16]}…: its bytes do not hash to the digest the record names")
    extra = sorted(n.removeprefix("documents/") for n in names if n.startswith("documents/") and n != "documents/index.json") 
    unnamed = [sha for sha in extra if sha not in named]
    if unnamed:
        report.note(f"{len(unnamed)} document(s) in the bundle that nothing names: {[u[:16] for u in unnamed]}")
    if record - by_chain:
        report.note(
            f"{len(record - by_chain)} document(s) named only by record/flight.json, not by a bundled entry:"
            " checked against their digests, but the chain does not commit to them here"
        )
    return len(named), len(by_chain)


def policy_revision(sources: list[str]) -> str:
    """A bundle's revision: SHA-256 of its modules' sources, sorted, as a compact JSON list.
    A copy of S2's packages/s2-common/src/s2_common/policy_bundle.py."""
    listed = json.dumps(sorted(sources), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(listed.encode()).hexdigest()


def check_revisions(z: zipfile.ZipFile, entries: list[dict[str, Any]], report: Report) -> dict[str, list[str]]:
    """The policies of every revision a decision cites, each checked against its name."""
    kept: dict[str, list[str]] = {}
    for name in z.namelist():
        if name.startswith("policy-bundles/") and name.endswith(".json"):
            rev = name.removeprefix("policy-bundles/").removesuffix(".json")
            doc = json.loads(z.read(name))
            sources = list((doc.get("modules") or {}).values())
            if doc.get("revision") != rev or policy_revision(sources) != rev:
                report.fail(f"{name}: its modules do not give revision {rev[:12]}…")
                continue
            kept[rev] = sources
    for entry in entries:
        rev = (policy_of(entry) or {}).get("revision")
        if rev and rev not in kept:
            report.fail(f"seq {entry['seq']}: cites policy revision {rev[:12]}…, which the bundle lacks")
    return kept


def rerun(
    z: zipfile.ZipFile,
    entries: list[dict[str, Any]],
    inputs: dict[str, bytes],
    revisions: dict[str, list[str]],
    report: Report,
) -> tuple[int, int]:
    """Re-run each decision on the policies that made it: its revision's, or, for decisions
    recorded before S2 kept revisions, the policies served at export. Returns (on its own
    revision, on the export-time policies)."""
    groups: dict[str | None, list[dict[str, Any]]] = {}
    for entry in entries:
        policy = policy_of(entry)
        if policy is None or policy.get("input") not in inputs:
            continue
        rev = policy.get("revision")
        if rev is not None and rev not in revisions:
            continue  # already reported missing
        groups.setdefault(rev, []).append(entry)
    counts = {True: 0, False: 0}
    for rev, group in groups.items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "policies"
            if rev is None:
                for name in z.namelist():
                    if name.startswith("policies/") and name.endswith(".rego"):
                        target = Path(tmp) / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(z.read(name))
            else:
                root.mkdir()
                for i, source in enumerate(revisions[rev]):
                    (root / f"module-{i:03d}.rego").write_text(source)
            opa = Opa(root)
            try:
                cache: dict[tuple[str, str], tuple[bool, list[str]]] = {}
                for entry in group:
                    policy = policy_of(entry) or {}
                    key = (policy["path"], policy["input"])
                    if key not in cache:
                        cache[key] = opa.decide(policy["path"], inputs[policy["input"]])
                    allowed, reasons = cache[key]
                    recorded = (entry.get("details") or {}).get("reasons")
                    if entry["event_type"] == "action.denied":
                        if allowed or sorted(recorded or []) != reasons:
                            report.fail(
                                f"seq {entry['seq']}: refused for {recorded}, but re-run gives {reasons or 'allow'}"
                            )
                    elif not allowed:
                        report.fail(f"seq {entry['seq']}: {entry['event_type']}, but re-run refuses it: {reasons}")
                    counts[rev is not None] += 1
            finally:
                opa.close()
    return counts[True], counts[False]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--no-rerun", action="store_true", help="skip re-running decisions (no opa or Docker)")
    parser.add_argument(
        "--anchor-copy",
        type=Path,
        help="the anchor as fetched from the locked bucket (tools/evidence/fetch_anchor.py), to compare",
    )
    args = parser.parse_args()

    report = Report()
    with zipfile.ZipFile(args.bundle) as z:
        manifest = check_files(z, report)
        entries = sorted(json.loads(z.read("audit/entries.json")), key=lambda e: e["seq"])
        links = check_entries(entries, report)
        inputs = check_inputs(z, entries, report)
        copy = args.anchor_copy.read_bytes() if args.anchor_copy else None
        anchored = check_anchor(z, entries, report, copy)
        anchor_doc = json.loads(z.read("anchor/anchor.json")) if anchored else {}
        decisions = [e for e in entries if policy_of(e)]
        legacy = [
            e["seq"]
            for e in entries
            if not policy_of(e) and e["event_type"] in {"action.requested", "action.executed", "action.denied"}
        ]
        revisions = check_revisions(z, entries, report)
        documented = check_documents(z, entries, report)
        reran = (0, 0) if args.no_rerun or not inputs else rerun(z, entries, inputs, revisions, report)

    flight = manifest.get("flight")
    print(f"{args.bundle}: flight {flight}, exported {manifest.get('exported_at')} by {manifest.get('exported_by')}")
    print(f"  files            {len(manifest.get('files', {}))} listed, digests checked")
    print(f"  audit entries    {len(entries)} re-hashed; {links} consecutive links checked")
    if anchored:
        size, proven = anchored
        against = "the bucket's copy" if args.anchor_copy else "the bundle's copy (not compared with the bucket)"
        print(f"  anchor           {proven} of {len(entries)} entries proven in the tree of {size}, against {against}")
        if anchor_doc.get("previous"):
            print(f"                   extends the anchor of {anchor_doc['previous']['tree_size']} before it (consistency proof checked)")
    print(f"  policy inputs    {len(inputs)} present and matching their digests")
    if documented[0]:
        print(f"  documents        {documented[0]} named ({documented[1]} by the audit chain), each checked against its digest")
    if args.no_rerun:
        print(f"  decisions        {len(decisions)} cite kept inputs; not re-run (--no-rerun)")
    else:
        own, export_time = reran
        print(
            f"  decisions        {own + export_time} of {len(decisions)} re-run, same outcome:"
            f" {own} on the policy revision that made them ({len(revisions)} revision(s) checked),"
            f" {export_time} on the policies served at export"
        )
    if legacy:
        report.note(f"{len(legacy)} decisions predate S2 keeping inputs and cannot be re-run: seq {legacy[:10]}…")
    for e in entries:
        d = e.get("details") or {}
        if (d.get("parameters") or {}).get("flightId") == flight and e["event_type"] in {"action.executed", "action.denied"}:
            print(f"    seq {e['seq']:>6} {e['event_type']:<16} {d.get('action') or e['resource_id']}")
    if anchored and not args.anchor_copy:
        report.note(
            "The anchor was not compared with the locked bucket's copy: fetch it with"
            " tools/evidence/fetch_anchor.py and pass --anchor-copy to close that."
        )
    if reran[1]:
        report.note(
            f"{reran[1]} decision(s) predate S2 recording policy revisions: re-run on the policies served at"
            " export, which need not be those that made them."
        )
    if anchored:
        report.note(
            "That every earlier anchor of this chain is consistent with this one is not checked here:"
            " tools/evidence/check_history.py walks the locked bucket for that."
        )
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
