# /// script
# requires-python = ">=3.11"
# dependencies = ["boto3>=1.35"]
# ///
"""Fetch a bundle's anchor from the write-once bucket itself, to compare with the bundle.

    uv run tools/evidence/fetch_anchor.py evidence/FLT-DEMO-0008-....zip
    make verify-evidence BUNDLE=... ANCHOR_COPY=evidence/....anchor.json

S2 wrote the anchor to a bucket with S3 Object Lock; the bundle names the bucket, key and
version (anchor/store.json). This reads that version straight from the bucket, with the
reader's own credentials, not through S2, and checks it is locked in compliance mode.
The copy it saves is what `verify.py --anchor-copy` compares the bundle's anchor with.

Credentials and endpoint come from the usual AWS settings (AWS_ACCESS_KEY_ID, ...), or
--endpoint/--access-key/--secret-key; the defaults are the Compose stack's object store.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import boto3


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--endpoint", default="http://localhost:8333")
    parser.add_argument("--access-key", default="s2dev")
    parser.add_argument("--secret-key", default="s2devsecret")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--out", type=Path, help="where to save it (default: beside the bundle)")
    args = parser.parse_args()

    with zipfile.ZipFile(args.bundle) as z:
        if "anchor/store.json" not in z.namelist():
            sys.exit(f"{args.bundle} has no anchor")
        where = json.loads(z.read("anchor/store.json"))

    s3 = boto3.client(
        "s3",
        endpoint_url=args.endpoint,
        aws_access_key_id=args.access_key,
        aws_secret_access_key=args.secret_key,
        region_name=args.region,
    )
    params = {"Bucket": where["store_bucket"], "Key": where["store_key"]}
    if where.get("store_version"):
        params["VersionId"] = where["store_version"]
    obj = s3.get_object(**params)
    body = obj["Body"].read()
    mode, until = obj.get("ObjectLockMode"), obj.get("ObjectLockRetainUntilDate")
    print(f"s3://{where['store_bucket']}/{where['store_key']} version {where.get('store_version')}")
    print(f"  lock: {mode or 'none'}, until {until}")
    if mode != "COMPLIANCE":
        sys.exit("  not locked in compliance mode: this anchor could have been rewritten")
    if until and until < datetime.now(UTC):
        print("  its retention has ended: from now on it could be deleted, though not changed in place")

    out = args.out or args.bundle.with_suffix(".anchor.json")
    out.write_bytes(body)
    print(f"  saved {out}; verify with --anchor-copy {out}")


if __name__ == "__main__":
    main()
