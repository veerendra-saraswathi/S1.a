"""check_history: an anchored history that only grew passes; every way of rewriting it fails.

    make test-evidence
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import verify
from check_history import Stored, check
from test_verify import _consistency, _mth

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-0000000000ff"
LATER = datetime(2027, 1, 1, tzinfo=UTC)


def leaves(n: int, rewritten_at: int | None = None) -> list[bytes]:
    out = []
    for i in range(n):
        h = hashlib.sha256(str(i).encode()).digest()
        if i == rewritten_at:
            h = hashlib.sha256(b"rewritten").digest()
        out.append(verify.leaf_hash(h))
    return out


def doc(size: int, ls: list[bytes], previous: int | None, *, fmt: int = 2, tenant: str = TENANT) -> bytes:
    d: dict = {
        "format": f"s2-audit-anchor/{fmt}",
        "tenant_id": tenant,
        "tree_size": size,
        "root": _mth(ls[:size]).hex(),
        "head_hash": "00" * 32,
        "anchored_at": "2026-12-02T12:00:00Z",
    }
    if previous is not None and fmt >= 2:
        d["previous"] = {
            "tree_size": previous,
            "root": _mth(ls[:previous]).hex(),
            "consistency": [p.hex() for p in _consistency(previous, ls[:size])],
        }
    return json.dumps(d, sort_keys=True, separators=(",", ":")).encode()


def stored(size: int, body: bytes, *, tenant: str = TENANT, lock: str = "COMPLIANCE", version: str = "v1") -> Stored:
    return Stored(f"audit-anchors/{tenant}/{size:012d}.json", version, body, lock, LATER)


def history(sizes: list[int], ls: list[bytes], *, unlinked: int = 0) -> list[Stored]:
    """Anchors at `sizes`, each linked to the one before, except the first `unlinked` (format /1)."""
    out, before = [], None
    for i, size in enumerate(sizes):
        fmt = 1 if i < unlinked else 2
        out.append(stored(size, doc(size, ls, before, fmt=fmt)))
        before = size
    return out


def test_a_history_that_only_grew_is_append_only() -> None:
    ls = leaves(50)
    h = check(TENANT, history([3, 8, 9, 16, 31, 50], ls), since=doc(9, ls, 8))
    assert h.failures == [] and h.unproven == []
    assert (h.anchors, h.first, h.last, h.linked, h.since) == (6, 3, 50, 5, 9)


def test_unlinked_anchors_are_reported_and_proven_with_s2s_proofs() -> None:
    ls = leaves(40)
    anchors = history([5, 12, 20, 40], ls, unlinked=2)
    h = check(TENANT, anchors)
    assert h.failures == [] and h.unproven == [(5, 12)] and h.linked == 2

    def honest(first: int, second: int):
        return _mth(ls[:first]), _mth(ls[:second]), _consistency(first, ls[:second])

    h = check(TENANT, anchors, prove=honest)
    assert h.failures == [] and h.unproven == [] and h.proven_by_s2 == 1

    # S2 hands over a proof for a history in which entry 2 changed: the bucket's roots catch it.
    def lying(first: int, second: int):
        other = leaves(40, rewritten_at=2)
        return _mth(ls[:first]), _mth(ls[:second]), _consistency(first, other[:second])

    h = check(TENANT, anchors, prove=lying)
    assert h.failures == ["anchors of 5 and 12: S2's consistency proof does not join their roots"]


def test_an_anchor_over_a_rewritten_chain_fails_its_link() -> None:
    """Entry 4 rewritten after the anchor of 8: the anchorer, made to anchor anyway, cannot link."""
    ls, rewritten = leaves(30), leaves(30, rewritten_at=4)
    good = history([8], ls)
    forged = json.loads(doc(30, rewritten, 8))
    forged["previous"]["root"] = _mth(ls[:8]).hex()  # names the real anchor before it
    h = check(TENANT, [*good, stored(30, json.dumps(forged, sort_keys=True, separators=(",", ":")).encode())])
    assert h.failures == [
        "anchor of 30: its consistency proof does not show it extends the anchor of 8 before it"
    ]


def test_an_anchor_that_skips_or_names_another_fails() -> None:
    ls = leaves(30)
    # Anchor 20 names 8, but the bucket holds 12 between them: a fork, or one hidden.
    h = check(TENANT, [*history([8, 12], ls), stored(20, doc(20, ls, 8))])
    assert h.failures == [
        (
            f"anchor of 20: names the anchor of 8 (root {_mth(ls[:8]).hex()[:16]}) before it,"
            f" but the bucket's is of 12 (root {_mth(ls[:12]).hex()[:16]})"
        )
    ]


def test_the_bucket_itself_must_hold_each_anchor_once_and_locked() -> None:
    ls = leaves(20)
    anchors = history([4, 10, 20], ls)
    again = stored(10, doc(10, leaves(20, rewritten_at=1), 4), version="v2")
    unlocked = stored(20, anchors[2].body, lock="GOVERNANCE")
    h = check(TENANT, [anchors[0], anchors[1], again, unlocked])
    assert f"audit-anchors/{TENANT}/000000000010.json: 2 versions; an anchor is written once" in h.failures
    assert f"audit-anchors/{TENANT}/000000000020.json (version v1): not locked in compliance mode" in h.failures

    marker = Stored(f"audit-anchors/{TENANT}/000000000010.json", "dm", b"", "DELETE-MARKER", None)
    h = check(TENANT, [*anchors, marker])
    assert h.failures == [f"audit-anchors/{TENANT}/000000000010.json: has a delete marker; an anchor is never deleted"]


def test_an_anchor_must_agree_with_its_key() -> None:
    ls = leaves(10)
    wrong_size = Stored(f"audit-anchors/{TENANT}/000000000007.json", "v1", doc(10, ls, None), "COMPLIANCE", LATER)
    wrong_tenant = Stored(
        f"audit-anchors/{TENANT}/000000000010.json", "v1", doc(10, ls, None, tenant=OTHER), "COMPLIANCE", LATER
    )
    h = check(TENANT, [wrong_size, wrong_tenant])
    assert h.failures == [
        f"audit-anchors/{TENANT}/000000000007.json: holds an anchor of 10 entries",
        f"audit-anchors/{TENANT}/000000000010.json: holds an anchor for tenant {OTHER}",
    ]


def test_the_anchor_you_kept_must_be_there_unchanged() -> None:
    ls = leaves(20)
    kept = json.loads(doc(10, ls, 4))
    kept["anchored_at"] = "2026-12-01T00:00:00Z"
    h = check(TENANT, history([4, 10, 20], ls), since=json.dumps(kept).encode())
    assert h.failures == ["the anchor of 10 you kept is not in the bucket as you kept it"]


def test_expired_and_missing_predecessors_are_said() -> None:
    ls = leaves(20)
    anchors = [stored(10, doc(10, ls, 4)), stored(20, doc(20, ls, 10))]
    h = check(TENANT, anchors, now=LATER + timedelta(days=1))
    assert h.failures == [] and h.linked == 1
    assert any("past their retention" in n for n in h.notes)
    assert any("names one of 4 that is no longer there" in n for n in h.notes)


def test_an_anchor_kept_longer_than_the_bucket_is_joined_by_s2s_proof() -> None:
    ls = leaves(30)
    kept = doc(6, ls, None)  # deleted from the bucket after its retention
    anchors = history([10, 20, 30], ls)

    def honest(first: int, second: int):
        return _mth(ls[:first]), _mth(ls[:second]), _consistency(first, ls[:second])

    h = check(TENANT, anchors, since=kept, prove=honest)
    assert h.failures == [] and h.since == 6

    h = check(TENANT, anchors, since=kept)
    assert h.failures == [] and h.since is None and any("--s2 joins them" in n for n in h.notes)

    rewritten = doc(6, leaves(30, rewritten_at=1), None)
    h = check(TENANT, anchors, since=rewritten, prove=honest)
    assert h.failures == ["the anchor of 6 you kept is not a prefix of the bucket's oldest (10)"]
