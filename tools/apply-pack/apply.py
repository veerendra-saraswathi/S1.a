# /// script
# requires-python = ">=3.10"
# dependencies = ["httpx>=0.27", "pyyaml>=6"]
# ///
"""Apply one ontology pack to a running S2 engine, as the dev realm's `admin`.

    uv run tools/apply-pack/apply.py ontologies/flight-compliance/pack.yaml
    uv run tools/apply-pack/apply.py PACK --dry-run     # check the file, send nothing

Applying the same pack again changes nothing. S2 refuses a pack whose `requires` are not
applied yet; the flight-compliance pack needs core-fleet (`make seed` in the S2 repo)
and drone-engineering (`make seed` here).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import httpx
import yaml


def fetch_token(token_url: str, client_id: str, user: str, attempts: int = 5) -> str:
    """A password-grant token, retried while Keycloak warms up (5xx or no connection)."""
    last = ""
    for attempt in range(1, attempts + 1):
        try:
            response = httpx.post(
                token_url,
                data={"grant_type": "password", "client_id": client_id, "username": user, "password": f"{user}-dev"},
                timeout=10,
            )
        except httpx.TransportError as exc:
            last = f"{type(exc).__name__}: {exc}"
        else:
            if response.status_code == 200:
                return response.json()["access_token"]
            last = f"{response.status_code} {response.text[:200]}"
            if response.status_code < 500:
                break
        if attempt < attempts:
            delay = 2 ** (attempt - 1)
            print(f"token for '{user}': {last}; retrying in {delay}s")
            time.sleep(delay)
    sys.exit(f"could not get a token for '{user}' from {token_url}: {last}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("pack", type=Path, help="the pack's YAML file")
    parser.add_argument("--api", default="http://localhost:8000", help="S2 ontology engine base URL")
    parser.add_argument(
        "--token-url", default="http://localhost:8080/realms/s2/protocol/openid-connect/token", help="OIDC token endpoint"
    )
    parser.add_argument("--client-id", default="s2-cli")
    parser.add_argument("--dry-run", action="store_true", help="parse and summarise the pack, send nothing")
    args = parser.parse_args()

    pack = yaml.safe_load(args.pack.read_text())
    summary = (
        f"{pack['name']} {pack['version']}: {len(pack.get('object_types', []))} object types, "
        f"{len(pack.get('link_types', []))} links, {len(pack.get('action_types', []))} actions; "
        f"requires {', '.join(pack.get('requires', [])) or 'nothing'}"
    )
    if args.dry_run:
        print(summary)
        return

    token = fetch_token(args.token_url, args.client_id, "admin")
    response = httpx.post(
        f"{args.api}/v1/ontology/packs:apply", json=pack, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )
    if response.status_code >= 400:
        sys.exit(f"POST /v1/ontology/packs:apply -> {response.status_code}\n{response.text}")
    result = response.json()
    print(summary)
    for key in ("created", "updated", "unchanged"):
        if result.get(key):
            print(f"  {key}: {len(result[key])}")


if __name__ == "__main__":
    main()
