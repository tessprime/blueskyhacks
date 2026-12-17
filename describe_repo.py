#!/usr/bin/env python3
"""
Run com.atproto.repo.describeRepo for a user, against their own PDS.

Usage:
    python3 describe_repo.py <handle-or-did> [--raw]

Resolves the handle to a DID, the DID to its PDS, then prints the PDS's
describeRepo answer: handle, whether the handle is correct, the collections
present in the repo, and (with --raw) the full DID document too.
"""

import argparse
import json
import sys

from repo_cache import http_get, resolve_pds, to_did


def describe_repo(actor: str) -> tuple[str, dict]:
    did = to_did(actor)
    pds = resolve_pds(did)
    data = http_get(f"{pds}/xrpc/com.atproto.repo.describeRepo",
                    {"repo": did}, timeout=30).json()
    return pds, data


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("actor", help="handle (alice.bsky.social) or DID")
    ap.add_argument("--raw", action="store_true", help="print the full JSON response")
    args = ap.parse_args()

    pds, data = describe_repo(args.actor)

    if args.raw:
        print(json.dumps({"pds": pds, **data}, indent=2))
        return 0

    print(f"DID:            {data.get('did')}")
    print(f"Handle:         {data.get('handle')}"
          f"{'' if data.get('handleIsCorrect') else '  (handle NOT verified)'}")
    print(f"PDS:            {pds}")
    collections = data.get("collections", [])
    print(f"Collections ({len(collections)}):")
    for c in collections:
        print(f"  {c}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
