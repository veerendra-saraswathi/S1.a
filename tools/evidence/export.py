# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
# ///
"""Export one flight's evidence bundle from S2: a zip that can be verified offline.

    uv run tools/evidence/export.py FLT-DEMO-0008
    make evidence FLIGHT=FLT-DEMO-0008

It signs in as an auditor, who must be cleared for every marking on the record (the
pilot's record carries personal data, marked pii), and collects:

* every audit entry for an action on the flight: planned, refused, authorised, tracked,
  closed, with each request and approval;
* every audit entry that wrote an object the gate's decisions saw (the aircraft's
  registration, certificates, insurance, maintenance, the pilot's certificates, the
  permit, the track), with each one's request and approval, so the bundle shows who
  entered each piece of evidence and who checked it;
* the exact input each of those decisions was given, as S2 keeps it, by its SHA-256;
* every document (certificate, permit, insurance policy) a bundled entry or the record
  names by `s2-document:sha256:<hex>`, the file itself, checked against its digest, with
  the entry that records who stored it;
* the alerts S1.a's flight monitor recorded on the flight (FlightAlert), with the entries
  that opened, closed and acknowledged them, so the bundle shows what was seen in the air
  beside what the closer found afterwards;
* the Rego modules S2's policy engine is serving;
* the flight and its linked objects as they stand now, and the audit chain's head.

`tools/evidence/verify.py` checks it without S2. The bundle holds personal data; handle
it as the record it came from is handled.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

FORMAT = "s2-flight-evidence/1"
DECISIONS = {"action.requested", "action.executed", "action.denied", "action.failed", "action.rejected"}
DOCUMENT_REF = re.compile(r"s2-document:sha256:([0-9a-f]{64})")
FLIGHT_LINKS = ["flownBy", "pilotedBy", "flewBuild", "authorisedBy", "tracks", "occurrences", "alerts"]


class S2:
    def __init__(self, api: str, token_url: str, client_id: str, user: str) -> None:
        response = httpx.post(
            token_url,
            data={"grant_type": "password", "client_id": client_id, "username": user, "password": f"{user}-dev"},
            timeout=10,
        )
        if response.status_code != 200:
            sys.exit(f"no token for '{user}' from {token_url}: {response.status_code} {response.text[:200]}")
        self.client = httpx.Client(
            base_url=api, timeout=60, headers={"Authorization": f"Bearer {response.json()['access_token']}"}
        )

    def get(self, path: str, **params: Any) -> httpx.Response:
        response = self.client.get(path, params=params)
        if response.status_code == 403:
            sys.exit(
                f"GET {path} -> 403: {response.text[:300]}\n"
                "The exporter must be an auditor cleared for every marking on the record; on the dev"
                " stack, `make dev-markings` in S2 gives the auditor marking:pii, then sign in again."
            )
        if response.status_code != 200:
            sys.exit(f"GET {path} -> {response.status_code}\n{response.text[:300]}")
        return response

    def audit(self) -> list[dict[str, Any]]:
        """The whole chain this tenant can see, oldest first."""
        entries: list[dict[str, Any]] = []
        before: int | None = None
        while True:
            params: dict[str, Any] = {"limit": 1000}
            if before is not None:
                params["before_seq"] = before
            page = self.get("/v1/audit", **params).json()
            if not page:
                break
            entries += page
            before = page[-1]["seq"]
            if before <= 1:
                break
        return sorted(entries, key=lambda e: e["seq"])


def labels_in(doc: Any, out: set[str]) -> set[str]:
    """Every object snapshot in a policy input, as "Type/key"."""
    if isinstance(doc, dict):
        if isinstance(doc.get("object_type"), str) and isinstance(doc.get("primary_key"), str):
            out.add(f"{doc['object_type']}/{doc['primary_key']}")
        for value in doc.values():
            labels_in(value, out)
    elif isinstance(doc, list):
        for value in doc:
            labels_in(value, out)
    return out


def changes_of(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The change records an entry holds: an action's `changes`, or a direct write's own details."""
    details = entry.get("details") or {}
    found = [c for c in details.get("changes") or [] if isinstance(c, dict)]
    return found + ([details] if "object" in details else [])


def touches(entry: dict[str, Any], evidence: set[str], subjects: set[str]) -> bool:
    """Whether an entry wrote a piece of evidence, or linked one to evidence or a subject.

    Subjects (the flight, its aircraft) are not evidence of themselves: the policy input
    holds their state as the gate saw it, so their own writes (an aircraft's position
    updates) are left out, and so are links from other flights to the same aircraft.
    """
    if entry.get("resource_type") and f"{entry['resource_type']}/{entry['resource_id']}" in evidence:
        return True
    for change in changes_of(entry):
        near, far = change.get("object"), change.get("target")
        if far is None:
            if near in evidence:
                return True
        elif (near in evidence or far in evidence) and {near, far} <= evidence | subjects:
            return True
    return False


def select(
    entries: list[dict[str, Any]], flight: str, inputs: dict[str, bytes], linked: dict[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The flight's decisions, then every entry that wrote the evidence those decisions saw.

    The flight's linked objects count as evidence too: for decisions made before S2 kept
    inputs, they are the only way to find it.
    """

    def label(o: dict[str, Any]) -> str:
        return f"{o['object_type']}/{o['primary_key']}"

    def params(e: dict[str, Any]) -> dict[str, Any]:
        return (e.get("details") or {}).get("parameters") or {}

    subjects = {f"Flight/{flight}", *(label(o) for o in linked.get("flownBy", []))}
    seen = {label(o) for objects in linked.values() for o in objects}
    chosen = {e["seq"] for e in entries if e["event_type"] in DECISIONS and params(e).get("flightId") == flight}
    for e in entries:
        if e["seq"] in chosen:
            digest = ((e.get("details") or {}).get("policy") or {}).get("input")
            if digest and digest in inputs:
                labels_in(json.loads(inputs[digest]), seen)
    evidence = seen - subjects
    chosen |= {e["seq"] for e in entries if touches(e, evidence, subjects)}
    # Each chosen execution's other entries: its request, approval, rejection or failure.
    executions = {e["resource_id"] for e in entries if e["seq"] in chosen and e["resource_type"] == "action_execution"}
    chosen |= {e["seq"] for e in entries if e["resource_type"] == "action_execution" and e["resource_id"] in executions}
    return [e for e in entries if e["seq"] in chosen]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("flight")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--opa", default="http://localhost:8181", help="S2's policy engine, for the Rego it serves")
    parser.add_argument("--token-url", default="http://localhost:8080/realms/s2/protocol/openid-connect/token")
    parser.add_argument("--client-id", default="s2-cli")
    parser.add_argument("--user", default="auditor")
    parser.add_argument("--out", type=Path, default=Path("evidence"))
    parser.add_argument(
        "--wait-anchor",
        type=float,
        default=180,
        help="seconds to wait for S2 to anchor the newest entries (0: export without waiting)",
    )
    args = parser.parse_args()

    s2 = S2(args.api, args.token_url, args.client_id, args.user)
    flight = s2.get(f"/v1/objects/Flight/{args.flight}").json()
    linked = {link: s2.get(f"/v1/objects/Flight/{args.flight}/links/{link}").json() for link in FLIGHT_LINKS}

    entries = s2.audit()
    redacted = [e["seq"] for e in entries if e.get("redacted")]
    inputs: dict[str, bytes] = {}

    def fetch_inputs(es: list[dict[str, Any]]) -> None:
        for e in es:
            digest = ((e.get("details") or {}).get("policy") or {}).get("input")
            if digest and digest not in inputs:
                inputs[digest] = s2.get(f"/v1/audit/policy-inputs/{digest}").content

    own = [e for e in entries if (e.get("details") or {}).get("parameters", {}).get("flightId") == args.flight]
    if not own:
        sys.exit(f"no audit entries name flight {args.flight}")
    fetch_inputs(own)
    bundle_entries = select(entries, args.flight, inputs, linked)
    fetch_inputs(bundle_entries)
    inputs = {d: b for d, b in inputs.items() if any(((e.get("details") or {}).get("policy") or {}).get("input") == d for e in bundle_entries)}
    hidden = sorted(set(redacted) & {e["seq"] for e in bundle_entries})
    if hidden:
        sys.exit(f"entries {hidden} are redacted for '{args.user}': the bundle needs every clearance the record carries")

    # The documents the entries and the record name, and the entries that stored them. The
    # chain commits to each digest through the parameters that named it; the bytes go in
    # the bundle so the verifier can check them against it.
    named = set(DOCUMENT_REF.findall(json.dumps([bundle_entries, flight, linked])))
    stored_by = [e for e in entries if e["event_type"] == "document.stored" and e.get("resource_id") in named]
    bundle_entries = sorted({e["seq"]: e for e in [*bundle_entries, *stored_by]}.values(), key=lambda e: e["seq"])
    documents: dict[str, bytes] = {}
    index: dict[str, Any] = {}
    for sha in sorted(named):
        info = s2.get(f"/v1/documents/{sha}/info").json()
        body = s2.get(f"/v1/documents/{sha}").content
        if hashlib.sha256(body).hexdigest() != sha:
            sys.exit(f"S2 served bytes for document {sha} that do not hash to it")
        documents[sha] = body
        index[sha] = {k: info[k] for k in ("media_type", "filename", "size_bytes", "markings", "stored_at")}

    modules = httpx.get(f"{args.opa}/v1/policies", timeout=10).json()["result"]
    # Module ids are the paths OPA loaded them from (policies/s2/...): kept as they are.
    policies = {m["id"].removeprefix("policies/"): m["raw"] for m in modules if not m["id"].endswith("_test.rego")}
    head = entries[-1]
    verified = s2.get("/v1/audit/verify").json()
    anchor, proofs = anchor_and_proofs(s2, max(e["seq"] for e in bundle_entries), [e["seq"] for e in bundle_entries], args.wait_anchor)

    files: dict[str, bytes] = {
        "record/flight.json": json.dumps({"flight": flight, "links": linked}, indent=2, ensure_ascii=False).encode(),
        "audit/entries.json": json.dumps(bundle_entries, indent=2, ensure_ascii=False).encode(),
    }
    files |= {f"policy-inputs/{d}.json": b for d, b in inputs.items()}
    files |= {f"policies/{name}": raw.encode() for name, raw in policies.items()}
    # The policies of every revision a decision cites, as S2 kept them.
    revisions = sorted({r for e in bundle_entries if (r := ((e.get("details") or {}).get("policy") or {}).get("revision"))})
    files |= {f"policy-bundles/{r}.json": s2.get(f"/v1/audit/policy-bundles/{r}").content for r in revisions}
    files |= {f"documents/{sha}": body for sha, body in documents.items()}
    if documents:
        files["documents/index.json"] = json.dumps(index, indent=2, ensure_ascii=False).encode()
    files["README.md"] = readme(args.flight, flight, bundle_entries).encode()
    if anchor is not None:
        # The anchor exactly as written to the locked bucket, where it was written, and
        # each entry's inclusion proof against it.
        files["anchor/anchor.json"] = anchor["body"].encode()
        store = {k: anchor[k] for k in ("store_bucket", "store_key", "store_version", "retain_until", "anchored_at")}
        files["anchor/store.json"] = json.dumps(store, indent=2).encode()
        files["anchor/proofs.json"] = json.dumps(proofs, indent=2).encode()

    manifest = {
        "format": FORMAT,
        "flight": args.flight,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "exported_by": args.user,
        "source": args.api,
        "chain": {
            "head_seq": head["seq"],
            "head_hash": head["entry_hash"],
            "verified_by_source": verified["verified"],
            "entries_checked_by_source": verified["entries"],
            "anchor": {"tree_size": anchor["tree_size"], "root": anchor["root"]} if anchor else None,
        },
        "files": {path: hashlib.sha256(body).hexdigest() for path, body in sorted(files.items())},
    }
    manifest_bytes = json.dumps(manifest, indent=2).encode()

    args.out.mkdir(parents=True, exist_ok=True)
    stamp = manifest["exported_at"].replace(":", "").replace("-", "")
    path = args.out / f"{args.flight}-{stamp}.zip"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", manifest_bytes)
        for name, body in sorted(files.items()):
            z.writestr(name, body)
    path.write_bytes(buffer.getvalue())

    decisions = [e for e in bundle_entries if e.get("details", {}).get("policy")]
    print(f"{path}: {len(bundle_entries)} audit entries, {len(decisions)} of them decisions with kept inputs,")
    print(f"  {len(documents)} document(s) the record names, each checked against its SHA-256")
    print(
        f"  {len(inputs)} policy inputs, {len(revisions)} policy revision(s), {len(policies)} modules served at"
        f" export, chain head seq {head['seq']}"
    )
    if anchor:
        print(f"  anchored: every entry proven in the tree of {anchor['tree_size']} anchored at {anchor['store_key']}")
    else:
        print("  NOT anchored: no anchor covers these entries yet; the verifier cannot place them in the chain")
    print(f"  manifest sha256 {hashlib.sha256(manifest_bytes).hexdigest()}")
    if len(decisions) < sum(1 for e in bundle_entries if e["event_type"] in DECISIONS - {"action.rejected"}):
        print("  some decisions predate S2 keeping policy inputs; the verifier says which and cannot re-run them")


def anchor_and_proofs(
    s2: S2, newest: int, seqs: list[int], wait_s: float
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The newest anchor covering every bundled entry, and each entry's proof in its tree.

    S2 anchors on an interval, so the newest entries may wait for the next anchor.
    """
    deadline = time.monotonic() + wait_s
    while True:
        anchors = s2.get("/v1/audit/anchors", limit=1).json()
        if anchors and anchors[0]["tree_size"] >= newest:
            anchor = anchors[0]
            break
        if time.monotonic() >= deadline:
            print(f"  no anchor covers seq {newest} yet", file=sys.stderr)
            return None, None
        print(f"  waiting for S2 to anchor seq {newest}…", file=sys.stderr)
        time.sleep(10)
    proofs = s2.get("/v1/audit/proofs", tree_size=anchor["tree_size"], seq=sorted(set(seqs))).json()
    if proofs["root"] != anchor["root"]:
        sys.exit(f"S2's tree of {anchor['tree_size']} no longer has the root it anchored: the chain has changed")
    return anchor, proofs


def readme(key: str, flight: dict[str, Any], entries: list[dict[str, Any]]) -> str:
    p = flight["properties"]
    lines = [
        f"# Evidence for flight {key}",
        "",
        f"{p.get('purpose', '')}: {p.get('plannedZone', '?')} zone, status {p.get('status', '?')}.",
        "",
        "Verify it, offline: `uv run tools/evidence/verify.py <this zip>` (from the S1.a repository).",
        "",
        "## The flight's decisions",
        "",
    ]
    for e in entries:
        d = e.get("details") or {}
        if (d.get("parameters") or {}).get("flightId") != key:
            continue
        what = d.get("action") or e["resource_id"]
        extra = f": {'; '.join(d['reasons'])}" if d.get("reasons") else ""
        lines.append(f"- seq {e['seq']} {e['occurred_at']} {e['event_type']} {what} by {e['actor_id']}{extra}")
    lines += [
        "",
        "## Contents",
        "",
        "- `manifest.json`: the SHA-256 of every other file, and the chain head at export",
        "- `anchor/`: the chain's anchor as written to a write-once bucket, where, and each entry's proof",
        "- `audit/entries.json`: the audit entries, unredacted, each re-hashable",
        "- `policy-inputs/<sha256>.json`: what each decision was asked, byte for byte",
        "- `policy-bundles/<revision>.json`: the policies each decision's revision names, as S2 kept them",
        "- `policies/`: the Rego the policy engine served at export, for decisions older than revisions",
        "- `record/flight.json`: the flight and its linked objects as they stood at export",
        "- `documents/<sha256>`: each certificate, permit or policy document the record names, and",
        "  `documents/index.json`: its media type, file name and markings",
        "",
        "This bundle holds personal data.",
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
