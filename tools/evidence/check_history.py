# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3>=1.35", "httpx>=0.27"]
# ///
"""Check that a chain's anchored history only ever grew, from the locked bucket alone.

    uv run tools/evidence/check_history.py                      # the dev tenant
    uv run tools/evidence/check_history.py --bundle evidence/FLT-DEMO-0009-....zip
    make check-history BUNDLE=evidence/FLT-DEMO-0009-....zip

S2 anchors each tenant's audit chain in a write-once bucket: the Merkle root of its first
`tree_size` entries, every minute it has grown. Since format s2-audit-anchor/2 each anchor
also names the anchor before it and carries a consistency proof that its tree extends that
one (RFC 9162 2.1.4; the incremental proof of Crosby and Wallach's history tree). This reads
every anchor of the tenant straight from the bucket, with the reader's own credentials and
not through S2, and fails on any of:

1. an anchor not locked in compliance mode, or written twice at one size (two versions of
   one key: the lock keeps each version, not the key);
2. an anchor whose content disagrees with its key (another tenant, another size);
3. an anchor that names, as the one before it, anything but the bucket's anchor before it,
   or whose consistency proof does not show it extends it;
4. with --bundle or --since: that anchor not in the bucket byte for byte.

If they all hold, every anchored entry is still in every later anchor, unchanged: nothing
anchored was dropped or rewritten, though S2's database and its anchorer are not trusted.

Anchors written before format /2 carry no link. With --s2 the proof for each such gap is
fetched from S2 (GET /v1/audit/consistency) and checked against the two roots from the
bucket, so S2 is still not trusted; without it, the gaps are reported, not proven.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from verify import check_link, verify_consistency

DEV_TENANT = "00000000-0000-0000-0000-000000000001"
PREFIX = "audit-anchors/"
KEY = re.compile(r"(?P<tenant>[0-9a-f-]{36})/(?P<size>\d+)\.json$")


@dataclass(frozen=True)
class Stored:
    """One version of one object in the bucket."""

    key: str
    version: str | None
    body: bytes
    lock_mode: str | None
    retain_until: datetime | None


@dataclass
class History:
    anchors: int = 0
    first: int | None = None
    last: int | None = None
    linked: int = 0  # consecutive pairs proven by the later anchor's own link
    proven_by_s2: int = 0  # unlinked pairs proven with a proof fetched from S2
    unproven: list[tuple[int, int]] = field(default_factory=list)
    since: int | None = None
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


Prove = Callable[[int, int], tuple[bytes, bytes, list[bytes]] | None]


def check(
    tenant: str,
    stored: list[Stored],
    *,
    since: bytes | None = None,
    prove: Prove | None = None,
    now: datetime | None = None,
) -> History:
    """Walk one tenant's anchors in tree-size order and check every link between them."""
    h = History()
    now = now or datetime.now(UTC)
    by_key: dict[str, list[Stored]] = {}
    for s in stored:
        by_key.setdefault(s.key, []).append(s)

    docs: dict[int, tuple[dict[str, Any], bytes]] = {}
    expired = 0
    for key, versions in sorted(by_key.items()):
        if any(v.lock_mode == "DELETE-MARKER" for v in versions):
            h.failures.append(f"{key}: has a delete marker; an anchor is never deleted")
            versions = [v for v in versions if v.lock_mode != "DELETE-MARKER"]
            if not versions:
                continue
        if len(versions) > 1:
            h.failures.append(f"{key}: {len(versions)} versions; an anchor is written once")
        m = KEY.search(key)
        if not m:
            h.failures.append(f"{key}: not an anchor's key")
            continue
        for v in versions:
            if v.lock_mode != "COMPLIANCE":
                h.failures.append(f"{key} (version {v.version}): not locked in compliance mode")
            elif v.retain_until and v.retain_until < now:
                expired += 1
        body = versions[0].body
        try:
            doc = json.loads(body)
        except ValueError:
            h.failures.append(f"{key}: not JSON")
            continue
        if doc.get("tenant_id") != m["tenant"] or m["tenant"] != tenant:
            h.failures.append(f"{key}: holds an anchor for tenant {doc.get('tenant_id')}")
            continue
        if doc.get("tree_size") != int(m["size"]):
            h.failures.append(f"{key}: holds an anchor of {doc.get('tree_size')} entries")
            continue
        docs[doc["tree_size"]] = (doc, body)

    sizes = sorted(docs)
    h.anchors = len(sizes)
    if not sizes:
        h.notes.append(f"no anchors for tenant {tenant} in the bucket")
        return h
    h.first, h.last = sizes[0], sizes[-1]
    if expired:
        h.notes.append(f"{expired} anchor(s) past their retention: they could now be deleted, though not changed")

    first_doc = docs[sizes[0]][0]
    if first_doc.get("previous"):
        broken = check_link(first_doc)
        if broken:
            h.failures.append(f"anchor of {sizes[0]}: {broken}")
        h.notes.append(
            f"the oldest anchor in the bucket ({sizes[0]}) names one of {first_doc['previous']['tree_size']}"
            " that is no longer there (past its retention, or kept elsewhere)"
        )

    for before, after in pairwise(sizes):
        prev, cur = docs[before][0], docs[after][0]
        link = cur.get("previous")
        if link is not None:
            if (link.get("tree_size"), link.get("root")) != (before, prev["root"]):
                h.failures.append(
                    f"anchor of {after}: names the anchor of {link.get('tree_size')} (root {str(link.get('root'))[:16]})"
                    f" before it, but the bucket's is of {before} (root {prev['root'][:16]})"
                )
                continue
            broken = check_link(cur)
            if broken:
                h.failures.append(f"anchor of {after}: {broken}")
                continue
            h.linked += 1
            continue
        got = prove(before, after) if prove else None
        if got is None:
            h.unproven.append((before, after))
            continue
        first_root, second_root, path = got
        old, new = bytes.fromhex(prev["root"]), bytes.fromhex(cur["root"])
        if (first_root, second_root) != (old, new) or not verify_consistency(before, after, old, new, path):
            h.failures.append(f"anchors of {before} and {after}: S2's consistency proof does not join their roots")
            continue
        h.proven_by_s2 += 1

    if since is not None:
        kept = json.loads(since)
        size = kept.get("tree_size")
        if size in docs:
            if docs[size][1] != since:
                h.failures.append(f"the anchor of {size} you kept is not in the bucket as you kept it")
            else:
                h.since = size
        elif kept.get("tenant_id") != tenant or not isinstance(size, int) or size > sizes[0]:
            h.failures.append(f"the anchor of {size} you kept is not in the bucket")
        else:
            # Older than anything the bucket still keeps: join it to the oldest that is there.
            oldest = docs[sizes[0]][0]
            got = prove(size, sizes[0]) if prove else None
            old, new = bytes.fromhex(kept["root"]), bytes.fromhex(oldest["root"])
            if got is None:
                h.notes.append(
                    f"the anchor of {size} you kept is older than the bucket's oldest ({sizes[0]}): --s2 joins them"
                )
            elif (got[0], got[1]) != (old, new) or not verify_consistency(size, sizes[0], old, new, got[2]):
                h.failures.append(f"the anchor of {size} you kept is not a prefix of the bucket's oldest ({sizes[0]})")
            else:
                h.since = size
    return h


def read_bucket(s3: Any, bucket: str, tenant: str) -> list[Stored]:
    stored = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=f"{PREFIX}{tenant}/"):
        for marker in page.get("DeleteMarkers", []):
            stored.append(Stored(marker["Key"], marker.get("VersionId"), b"", "DELETE-MARKER", None))
        for v in page.get("Versions", []):
            obj = s3.get_object(Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"])
            stored.append(
                Stored(
                    v["Key"],
                    v.get("VersionId"),
                    obj["Body"].read(),
                    obj.get("ObjectLockMode"),
                    obj.get("ObjectLockRetainUntilDate"),
                )
            )
    return stored


def s2_prover(args: argparse.Namespace) -> Prove:
    from export import S2

    s2 = S2(args.api, args.token_url, args.client_id, args.user)

    def prove(first: int, second: int) -> tuple[bytes, bytes, list[bytes]] | None:
        got = s2.get("/v1/audit/consistency", first=first, second=second).json()
        return (
            bytes.fromhex(got["first_root"]),
            bytes.fromhex(got["second_root"]),
            [bytes.fromhex(p) for p in got["path"]],
        )

    return prove


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", help=f"the tenant whose anchors to walk (default: the bundle's, else {DEV_TENANT})")
    parser.add_argument("--bundle", type=Path, help="an evidence bundle: its tenant, and its anchor as --since")
    parser.add_argument("--since", type=Path, help="an anchor document you kept: it must be in the bucket unchanged")
    parser.add_argument("--bucket", default="s2-audit-anchors")
    parser.add_argument("--endpoint", default="http://localhost:8333")
    parser.add_argument("--access-key", default="s2dev")
    parser.add_argument("--secret-key", default="s2devsecret")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--s2", action="store_true", help="fetch proofs from S2 for anchors without a link")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--token-url", default="http://localhost:8080/realms/s2/protocol/openid-connect/token")
    parser.add_argument("--client-id", default="s2-cli")
    parser.add_argument("--user", default="auditor")
    args = parser.parse_args()

    since = args.since.read_bytes() if args.since else None
    tenant = args.tenant
    if args.bundle:
        with zipfile.ZipFile(args.bundle) as z:
            if "anchor/anchor.json" not in z.namelist():
                sys.exit(f"{args.bundle} has no anchor")
            body = z.read("anchor/anchor.json")
        since = since or body
        tenant = tenant or json.loads(body)["tenant_id"]
    tenant = tenant or DEV_TENANT

    import boto3

    s3 = boto3.client(
        "s3",
        endpoint_url=args.endpoint,
        aws_access_key_id=args.access_key,
        aws_secret_access_key=args.secret_key,
        region_name=args.region,
    )
    h = check(tenant, read_bucket(s3, args.bucket, tenant), since=since, prove=s2_prover(args) if args.s2 else None)

    print(f"s3://{args.bucket}/{PREFIX}{tenant}/: {h.anchors} anchors, trees of {h.first} to {h.last} entries")
    pairs = max(h.anchors - 1, 0)
    print(f"  links            {h.linked} of {pairs} consecutive pairs proven by the later anchor's own link")
    if h.proven_by_s2:
        print(f"                   {h.proven_by_s2} more by S2's consistency proof, checked against the bucket's roots")
    if h.since is not None:
        print(f"  since            your anchor of {h.since} is in the bucket unchanged")
    if h.unproven:
        spans = ", ".join(f"{a}→{b}" for a, b in h.unproven[:5]) + ("…" if len(h.unproven) > 5 else "")
        h.notes.append(
            f"{len(h.unproven)} pair(s) of anchors written before format /2 carry no link ({spans}); --s2 proves them"
        )
    for note in h.notes:
        print(f"  note: {note}")
    if h.failures:
        print(f"FAILED: {len(h.failures)} problem(s)")
        for failure in h.failures:
            print(f"  - {failure}")
        sys.exit(1)
    if h.unproven:
        print(f"APPEND-ONLY where linked; {len(h.unproven)} unlinked pair(s) not proven")
    else:
        print(f"APPEND-ONLY: every anchor from {h.first} to {h.last} extends the one before it")


if __name__ == "__main__":
    main()
