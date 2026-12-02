"""The offline verifier: re-hashing as PostgreSQL does, and catching every kind of tampering.

    make test-evidence

Re-running decisions needs a policy engine; `make verify-evidence` does that on a real bundle.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import verify

REAL = json.loads((Path(__file__).parent / "testdata" / "entries.json").read_text())


# What PostgreSQL 18 printed for `'<json>'::jsonb::text`, captured from the S2 stack.
@pytest.mark.parametrize(
    ("value", "postgres"),
    [
        (
            {"b": 1, "a": 2, "aa": 3, "B": 4, "é": 5, "ab": [1, 2.5, -0.0001, 1e-07, 1e20, 3.0, 12345678901234567890]},
            (
                '{"B": 4, "a": 2, "b": 1, "aa": 3, "ab": [1, 2.5, -0.0001, 0.0000001, 100000000000000000000, 3.0,'
                ' 12345678901234567890], "é": 5}'
            ),
        ),
        (
            {"text": 'quote " slash \\ tab \t newline \n bell \x07 del \x7f slash / ünïcode 🚁'},
            '{"text": "quote \\" slash \\\\ tab \\t newline \\n bell \\u0007 del \x7f slash / ünïcode 🚁"}',
        ),
        (
            {"nested": {"list": [], "obj": {}, "null": None, "t": True, "f": False}},
            '{"nested": {"f": false, "t": true, "obj": {}, "list": [], "null": null}}',
        ),
        (["x", {"zz": 1, "z": 2}], '["x", {"z": 2, "zz": 1}]'),
        (0.1, "0.1"),
    ],
)
def test_renders_jsonb_as_postgres_does(value: Any, postgres: str) -> None:
    assert verify.jsonb_text(value) == postgres


def test_real_entries_rehash_and_link() -> None:
    report = verify.Report()
    assert verify.check_entries(REAL, report) == len(REAL) - 1
    assert report.failures == []


def test_a_changed_entry_no_longer_hashes() -> None:
    entries = copy.deepcopy(REAL)
    entries[0]["details"]["changes"][0]["after"]["plannedCeilingM"] = 120
    entries[2]["actor_id"] = "someone-else"
    report = verify.Report()
    verify.check_entries(entries, report)
    assert report.failures == [
        f"seq {entries[0]['seq']}: its content does not hash to its entry_hash",
        f"seq {entries[2]['seq']}: its content does not hash to its entry_hash",
    ]


def test_a_removed_entry_breaks_the_link_only_where_it_is_checked() -> None:
    entries = copy.deepcopy(REAL)
    del entries[1]  # seq n, n+2: not consecutive, so nothing claims they link
    report = verify.Report()
    assert verify.check_entries(entries, report) == len(entries) - 2
    assert report.failures == []

    forged = copy.deepcopy(REAL)
    forged[1]["prev_hash"] = "00" * 32  # re-hashed to match, so linked to neither neighbour
    forged[1]["entry_hash"] = verify.entry_hash(forged[1])
    report = verify.Report()
    verify.check_entries(forged, report)
    assert report.failures == [
        f"seq {forged[1]['seq']}: does not link to seq {forged[0]['seq']}",
        f"seq {forged[2]['seq']}: does not link to seq {forged[1]['seq']}",
    ]


def test_a_redacted_entry_cannot_be_checked() -> None:
    entries = copy.deepcopy(REAL[:1])
    entries[0]["redacted"] = True
    report = verify.Report()
    verify.check_entries(entries, report)
    assert report.failures == [f"seq {entries[0]['seq']}: redacted, so it cannot be re-hashed"]


# --------------------------------------------------------------------------- #
# A whole bundle: built here, then tampered with
# --------------------------------------------------------------------------- #


def _chain(inputs: dict[str, bytes]) -> list[dict[str, Any]]:
    """Three entries, hashed with the verifier's own function (checked above against real ones)."""
    prev = "00" * 32
    entries = []
    for seq, (event, digest) in enumerate(
        [("action.executed", next(iter(inputs))), ("action.denied", list(inputs)[1]), ("object.upserted", None)],
        start=1,
    ):
        details: dict[str, Any] = {"parameters": {"flightId": "FLT-T"}}
        if digest:
            details["policy"] = {"path": "s2/compliance/authorise", "input": digest}
        entry = {
            "id": f"00000000-0000-0000-0000-00000000000{seq}",
            "tenant_id": "00000000-0000-0000-0000-0000000000aa",
            "seq": seq,
            "occurred_at": f"2026-11-30T12:00:0{seq}.000001Z",
            "actor_type": "user",
            "actor_id": "user-operator",
            "on_behalf_of": None,
            "event_type": event,
            "resource_type": "action_type",
            "resource_id": "authoriseFlight",
            "outcome": "denied" if event == "action.denied" else "success",
            "policy_decision_id": None,
            "trace_id": None,
            "details": details,
            "prev_hash": prev,
        }
        entry["entry_hash"] = prev = verify.entry_hash(entry)
        entries.append(entry)
    return entries


def _bundle(files: dict[str, bytes], *, extra: dict[str, bytes] | None = None) -> zipfile.ZipFile:
    manifest = {
        "format": verify.FORMAT,
        "flight": "FLT-T",
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        for name, body in {**files, **(extra or {})}.items():
            z.writestr(name, body)
    return zipfile.ZipFile(io.BytesIO(buffer.getvalue()))


@pytest.fixture
def files() -> dict[str, bytes]:
    inputs = {}
    for doc in ({"stage": "request", "n": 1}, {"stage": "request", "n": 2}):
        body = json.dumps({"input": doc}, sort_keys=True, separators=(",", ":")).encode()
        inputs[hashlib.sha256(body).hexdigest()] = body
    out = {f"policy-inputs/{d}.json": b for d, b in inputs.items()}
    out["audit/entries.json"] = json.dumps(_chain(inputs)).encode()
    out["policies/s2/compliance/authorise.rego"] = b"package s2.compliance.authorise\n"
    return out


def _check(z: zipfile.ZipFile) -> list[str]:
    report = verify.Report()
    verify.check_files(z, report)
    entries = json.loads(z.read("audit/entries.json"))
    verify.check_entries(entries, report)
    verify.check_inputs(z, entries, report)
    return report.failures


def test_an_intact_bundle_passes(files: dict[str, bytes]) -> None:
    assert _check(_bundle(files)) == []


def test_files_must_be_the_manifests(files: dict[str, bytes]) -> None:
    assert _check(_bundle(files, extra={"notes.txt": b"trust me"})) == ["notes.txt: in the bundle but not in its manifest"]

    z = _bundle(files)
    swapped = {**files, "policies/s2/compliance/authorise.rego": b"package s2.compliance.authorise\nallow := true\n"}
    manifest = json.loads(z.read("manifest.json"))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        out.writestr("manifest.json", json.dumps(manifest))
        for name, body in swapped.items():
            out.writestr(name, body)
    assert _check(zipfile.ZipFile(io.BytesIO(buffer.getvalue()))) == [
        "policies/s2/compliance/authorise.rego: its SHA-256 is not the manifest's"
    ]


def test_inputs_must_be_present_and_be_what_was_cited(files: dict[str, bytes]) -> None:
    name = next(n for n in files if n.startswith("policy-inputs/"))
    digest = name.removeprefix("policy-inputs/").removesuffix(".json")

    missing = {n: b for n, b in files.items() if n != name}
    assert _check(_bundle(missing)) == [f"seq 1: cites policy input {digest[:12]}…, which the bundle lacks"]

    # Re-listed in the manifest, so only the digest the entry cites can catch it.
    altered = {**files, name: files[name].replace(b'"n":1', b'"n":9')}
    assert _check(_bundle(altered)) == [f"{name}: does not hash to its digest"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"result": {"allow": True, "deny": []}}, (True, [])),
        ({"result": {"allow": True, "deny": ["b", "a"]}}, (False, ["a", "b"])),
        ({"result": {"allow": False}}, (False, ["not allowed by policy"])),
        ({"result": {"deny": "oops"}}, (False, ["malformed deny set"])),
        ({}, (False, ["policy returned no decision"])),
    ],
)
def test_reads_a_decision_as_s2_does(body: dict[str, Any], expected: tuple[bool, list[str]]) -> None:
    assert verify.outcome(body) == expected


# --------------------------------------------------------------------------- #
# The anchor: each entry proven in the tree whose root was written to the locked bucket
# --------------------------------------------------------------------------- #


def _mth(leaves: list[bytes]) -> bytes:
    if len(leaves) == 1:
        return leaves[0]
    k = 1
    while k * 2 < len(leaves):
        k *= 2
    return verify.node_hash(_mth(leaves[:k]), _mth(leaves[k:]))


def _path(index: int, leaves: list[bytes]) -> list[bytes]:
    if len(leaves) == 1:
        return []
    k = 1
    while k * 2 < len(leaves):
        k *= 2
    if index < k:
        return [*_path(index, leaves[:k]), _mth(leaves[k:])]
    return [*_path(index - k, leaves[k:]), _mth(leaves[:k])]


def _anchored(files: dict[str, bytes], size: int | None = None) -> dict[str, bytes]:
    """The bundle's files plus an anchor over its chain (of `size` entries) and the proofs."""
    entries = json.loads(files["audit/entries.json"])
    size = size or len(entries)
    leaves = [verify.leaf_hash(bytes.fromhex(e["entry_hash"])) for e in entries[:size]]
    anchor = {
        "format": "s2-audit-anchor/1",
        "tenant_id": entries[0]["tenant_id"],
        "tree_size": size,
        "root": _mth(leaves).hex(),
        "head_hash": entries[size - 1]["entry_hash"],
        "anchored_at": "2026-11-30T12:01:00Z",
    }
    proofs = [
        {"seq": e["seq"], "entry_hash": e["entry_hash"], "path": [p.hex() for p in _path(e["seq"] - 1, leaves)]}
        for e in entries[:size]
    ]
    return {
        **files,
        "anchor/anchor.json": json.dumps(anchor, sort_keys=True, separators=(",", ":")).encode(),
        "anchor/proofs.json": json.dumps({"tree_size": size, "root": anchor["root"], "proofs": proofs}).encode(),
    }


def _anchor_check(files: dict[str, bytes], copy: bytes | None = None) -> tuple[tuple[int, int] | None, verify.Report]:
    z = _bundle(files)
    report = verify.Report()
    result = verify.check_anchor(z, json.loads(z.read("audit/entries.json")), report, copy)
    return result, report


def test_every_entry_proves_against_the_anchor(files: dict[str, bytes]) -> None:
    anchored = _anchored(files)
    result, report = _anchor_check(anchored, copy=anchored["anchor/anchor.json"])
    assert result == (3, 3) and report.failures == []


def test_the_anchor_must_be_the_buckets(files: dict[str, bytes]) -> None:
    anchored = _anchored(files)
    _, report = _anchor_check(anchored, copy=anchored["anchor/anchor.json"].replace(b'"tree_size":3', b'"tree_size":4'))
    assert report.failures == ["the bundle's anchor differs from the copy fetched from the bucket"]


def test_a_forged_proof_or_entry_fails(files: dict[str, bytes]) -> None:
    anchored = _anchored(files)
    proofs = json.loads(anchored["anchor/proofs.json"])
    proofs["proofs"][1]["path"][0] = "00" * 32
    _, report = _anchor_check({**anchored, "anchor/proofs.json": json.dumps(proofs).encode()})
    assert report.failures == ["seq 2: its inclusion proof does not reach the anchored root"]

    # An entry swapped for another, re-hashed so it checks on its own: no longer in the tree.
    entries = json.loads(files["audit/entries.json"])
    forged = {**files}
    entries[0]["actor_id"] = "someone-else"
    entries[0]["entry_hash"] = verify.entry_hash(entries[0])
    forged["audit/entries.json"] = json.dumps(entries).encode()
    honest = _anchored(files)
    _, report = _anchor_check({**forged, "anchor/anchor.json": honest["anchor/anchor.json"], "anchor/proofs.json": honest["anchor/proofs.json"]})
    assert report.failures == ["seq 1: its proof is for another entry hash"]


def test_entries_newer_than_the_anchor_are_not_proven(files: dict[str, bytes]) -> None:
    result, report = _anchor_check(_anchored(files, size=2))
    assert result == (2, 2) and report.failures == []
    assert any("seq 3 is newer than the anchor" in n for n in report.notes)


def test_no_anchor_is_said_not_assumed(files: dict[str, bytes]) -> None:
    result, report = _anchor_check(files)
    assert result is None and any("No anchor" in n for n in report.notes)


# --------------------------------------------------------------------------- #
# Policy revisions: each decision names the policies that made it
# --------------------------------------------------------------------------- #


def _revisioned(files: dict[str, bytes], sources: list[str], cite: str | None = None) -> dict[str, bytes]:
    rev = verify.policy_revision(sources)
    entries = json.loads(files["audit/entries.json"])
    for e in entries:
        if verify.policy_of(e):
            e["details"]["policy"]["revision"] = cite or rev
    # Re-hash the chain so only the revision checks are under test.
    prev = "00" * 32
    for e in entries:
        e["prev_hash"] = prev
        e["entry_hash"] = prev = verify.entry_hash(e)
    body = json.dumps({"modules": {f"m{i}.rego": s for i, s in enumerate(sources)}, "revision": rev}).encode()
    return {**files, "audit/entries.json": json.dumps(entries).encode(), f"policy-bundles/{rev}.json": body}


def _revision_check(files: dict[str, bytes]) -> tuple[dict[str, list[str]], list[str]]:
    z = _bundle(files)
    report = verify.Report()
    kept = verify.check_revisions(z, json.loads(z.read("audit/entries.json")), report)
    return kept, report.failures


def test_a_cited_revision_is_present_and_hashes_to_its_name(files: dict[str, bytes]) -> None:
    sources = ["package s2.compliance.authorise\nallow := true\n"]
    kept, failures = _revision_check(_revisioned(files, sources))
    assert failures == [] and list(kept.values()) == [sources]


def test_altered_policies_no_longer_give_their_revision(files: dict[str, bytes]) -> None:
    sources = ["package s2.compliance.authorise\nallow := true\n"]
    good = _revisioned(files, sources)
    name = next(n for n in good if n.startswith("policy-bundles/"))
    doc = json.loads(good[name])
    doc["modules"]["m0.rego"] = "package s2.compliance.authorise\nallow := false\n"
    _, failures = _revision_check({**good, name: json.dumps(doc).encode()})
    rev = name.removeprefix("policy-bundles/").removesuffix(".json")
    assert failures[0] == f"{name}: its modules do not give revision {rev[:12]}…"


def test_a_cited_revision_the_bundle_lacks_fails(files: dict[str, bytes]) -> None:
    missing = "ab" * 32
    bad = _revisioned(files, ["package a\n"], cite=missing)
    _, failures = _revision_check(bad)
    assert failures == [
        f"seq 1: cites policy revision {missing[:12]}…, which the bundle lacks",
        f"seq 2: cites policy revision {missing[:12]}…, which the bundle lacks",
    ]


def _consistency(m: int, leaves: list[bytes], whole: bool = True) -> list[bytes]:
    """RFC 9162 2.1.4.1's SUBPROOF, recursively: what S2's anchorer writes as `consistency`."""
    n = len(leaves)
    if m == n:
        return [] if whole else [_mth(leaves)]
    k = 1
    while k * 2 < n:
        k *= 2
    if m <= k:
        return [*_consistency(m, leaves[:k], whole), _mth(leaves[k:])]
    return [*_consistency(m - k, leaves[k:], False), _mth(leaves[:k])]


def test_consistency_proofs_verify_for_every_prefix() -> None:
    leaves = [verify.leaf_hash(hashlib.sha256(str(i).encode()).digest()) for i in range(40)]
    for n in range(1, 40):
        for m in range(1, n + 1):
            path = _consistency(m, leaves[:n])
            assert verify.verify_consistency(m, n, _mth(leaves[:m]), _mth(leaves[:n]), path), (m, n)
    path = _consistency(6, leaves[:21])
    assert not verify.verify_consistency(6, 21, _mth(leaves[:5]), _mth(leaves[:21]), path)
    assert not verify.verify_consistency(6, 21, _mth(leaves[:6]), _mth(leaves[:20]), path)
    assert not verify.verify_consistency(6, 21, _mth(leaves[:6]), _mth(leaves[:21]), path[:-1])


def _linked(files: dict[str, bytes], previous: int) -> dict[str, bytes]:
    """An anchor over the whole chain that names the anchor of `previous` entries before it."""
    anchored = _anchored(files)
    anchor = json.loads(anchored["anchor/anchor.json"])
    leaves = [verify.leaf_hash(bytes.fromhex(e["entry_hash"])) for e in json.loads(files["audit/entries.json"])]
    anchor["format"] = "s2-audit-anchor/2"
    anchor["previous"] = {
        "tree_size": previous,
        "root": _mth(leaves[:previous]).hex(),
        "consistency": [p.hex() for p in _consistency(previous, leaves)],
    }
    return {**anchored, "anchor/anchor.json": json.dumps(anchor, sort_keys=True, separators=(",", ":")).encode()}


def test_an_anchor_linked_to_the_one_before_proves_it_extends_it(files: dict[str, bytes]) -> None:
    result, report = _anchor_check(_linked(files, 2))
    assert report.failures == [] and result == (3, 3)


def test_an_anchor_whose_link_does_not_hold_fails(files: dict[str, bytes]) -> None:
    linked = _linked(files, 2)
    anchor = json.loads(linked["anchor/anchor.json"])
    anchor["previous"]["consistency"][0] = hashlib.sha256(b"another subtree").hexdigest()
    forged = {**linked, "anchor/anchor.json": json.dumps(anchor, sort_keys=True, separators=(",", ":")).encode()}
    _, report = _anchor_check(forged)
    assert report.failures == [
        "the anchor: its consistency proof does not show it extends the anchor of 2 before it"
    ]


# --------------------------------------------------------------------------- #
# Documents: each named by its SHA-256 in the record, carried in the bundle
# --------------------------------------------------------------------------- #

DOC = b"SAMANVAYA DEMO DOCUMENT\nNot issued by any authority.\n"
DOC_SHA = hashlib.sha256(DOC).hexdigest()


def _with_document(files: dict[str, bytes], in_chain: bool = True) -> dict[str, bytes]:
    record = {"flight": {}, "links": {"insurance": [{"properties": {"document": f"s2-document:sha256:{DOC_SHA}"}}]}}
    out = {**files, f"documents/{DOC_SHA}": DOC, "record/flight.json": json.dumps(record).encode()}
    if in_chain:
        entries = json.loads(files["audit/entries.json"])
        entries[0]["details"]["parameters"] = {"document": f"s2-document:sha256:{DOC_SHA}"}
        out["audit/entries.json"] = json.dumps(entries).encode()
    return out


def _documents(files: dict[str, bytes]) -> tuple[tuple[int, int], verify.Report]:
    z = _bundle(files)
    report = verify.Report()
    return verify.check_documents(z, json.loads(z.read("audit/entries.json")), report), report


def test_a_named_document_is_checked_against_its_digest(files: dict[str, bytes]) -> None:
    counts, report = _documents(_with_document(files))
    assert counts == (1, 1) and report.failures == [] and report.notes == []


def test_a_missing_document_fails(files: dict[str, bytes]) -> None:
    bundle = _with_document(files)
    del bundle[f"documents/{DOC_SHA}"]
    _, report = _documents(bundle)
    assert report.failures == [f"document {DOC_SHA[:16]}… is named by the audit chain but not in the bundle"]


def test_a_changed_document_fails(files: dict[str, bytes]) -> None:
    # The manifest is rebuilt with the changed file, as someone repacking the bundle would.
    bundle = {**_with_document(files), f"documents/{DOC_SHA}": DOC.replace(b"Not", b"Now")}
    _, report = _documents(bundle)
    assert report.failures == [f"document {DOC_SHA[:16]}…: its bytes do not hash to the digest the record names"]


def test_a_document_named_only_by_the_record_is_said_to_be(files: dict[str, bytes]) -> None:
    counts, report = _documents(_with_document(files, in_chain=False))
    assert counts == (1, 0) and report.failures == []
    assert any("named only by record/flight.json" in n for n in report.notes)
