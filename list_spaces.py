#!/usr/bin/env python3
"""
List the atproto spaces (permissioned data) of an account you can sign in as.

Usage:
    python3 list_spaces.py <handle-or-did> [--space-did DID] [--type NSID] [--raw]

Calls com.atproto.space.listSpaces on the account's own PDS, over OAuth: the
spaces the account has a repo in or is the authority of. The endpoint only
lists the signed-in account's spaces, so <handle> must be an account you can
sign in as; the first run prints a sign-in link (see atproto_oauth.py).

Spaces come from atproto's permissioned-data proposal (0016), which is not on
every PDS yet: the script says so when the PDS doesn't implement it.
"""

import argparse
import base64
import json
import sys

from atproto_oauth import OAuthError, XRPCError, get_session

SCOPE = "atproto space:*?authority=*&action=read_self"
NOT_IMPLEMENTED = {"MethodNotImplemented", "XRPCNotSupported", "NotImplemented"}


def list_spaces(session, space_did=None, space_type=None):
    cursor = None
    while True:
        page = session.get("com.atproto.space.listSpaces", {
            "spaceDid": space_did, "spaceType": space_type, "limit": 100, "cursor": cursor})
        yield from page.get("spaces", [])
        cursor = page.get("cursor")
        if not cursor:
            return


def short_bytes(v) -> str:
    if isinstance(v, dict) and "$bytes" in v:
        raw = base64.b64decode(v["$bytes"] + "=" * (-len(v["$bytes"]) % 4))
        return raw.hex()[:16] + "…"
    return str(v)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("actor", help="handle or DID of an account you can sign in as")
    ap.add_argument("--space-did", help="only spaces with this authority DID")
    ap.add_argument("--type", dest="space_type", help="only spaces of this type (NSID)")
    ap.add_argument("--raw", action="store_true", help="print the spaceView JSON")
    args = ap.parse_args()

    try:
        session = get_session(args.actor, SCOPE)
        spaces = list(list_spaces(session, args.space_did, args.space_type))
    except XRPCError as e:
        if e.error in NOT_IMPLEMENTED or e.status in (404, 501):
            print(f"This PDS doesn't implement spaces yet ({e}).", file=sys.stderr)
            return 2
        print(f"listSpaces failed: {e}", file=sys.stderr)
        return 1
    except OAuthError as e:
        print(f"Sign-in failed: {e}", file=sys.stderr)
        return 1

    if args.raw:
        print(json.dumps(spaces, indent=2))
        return 0
    print(f"{len(spaces)} space(s) for {session.did} on {session.pds}")
    for sp in spaces:
        print(f"  {sp['space']}")
        if sp.get("repoRev"):
            print(f"      repo rev {sp['repoRev']}  data {short_bytes(sp.get('data'))}")
        if sp.get("spaceRev"):
            print(f"      space rev {sp['spaceRev']}  (you are the authority)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
