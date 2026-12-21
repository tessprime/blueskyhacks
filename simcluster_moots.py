#!/usr/bin/env python3
"""
How many of an account's mutuals are in a starter pack's list (BH-485).

    python3 simcluster_moots.py [handle] [starter-pack-url]

Defaults: eigenvalue.bsky.social and the simcluster starter pack
(https://bsky.app/starter-pack/mods.ver.ooo/3simcluster22).

A mutual is an account the user follows that also follows the user. Uses the
public AppView only; no login.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlparse

APPVIEW = "https://public.api.bsky.app/xrpc"
DEFAULT_HANDLE = "eigenvalue.bsky.social"
DEFAULT_PACK = "https://bsky.app/starter-pack/mods.ver.ooo/3simcluster22"

USER_AGENT = "blueskyhacks-simcluster-moots/0.1"


def xrpc(method: str, **params) -> dict:
    req = urllib.request.Request(f"{APPVIEW}/{method}?{urlencode(params)}", headers={"User-Agent": USER_AGENT})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 4:
                raise
            time.sleep(2 ** attempt)


def paginate(method: str, key: str, **params) -> list[dict]:
    out, cursor = [], None
    while True:
        data = xrpc(method, limit=100, **params, **({"cursor": cursor} if cursor else {}))
        out.extend(data.get(key, []))
        cursor = data.get("cursor")
        if not cursor or not data.get(key):
            return out


def pack_uri(arg: str) -> str:
    """at:// URI for a starter pack, from a bsky.app URL or an at:// URI."""
    if arg.startswith("at://"):
        return arg
    parts = urlparse(arg).path.strip("/").split("/")
    if len(parts) != 3 or parts[0] not in ("starter-pack", "start"):
        raise ValueError(f"Unrecognised starter pack URL: {arg}")
    return f"at://{parts[1]}/app.bsky.graph.starterpack/{parts[2]}"


def pack_members(arg: str) -> tuple[str, dict[str, str]]:
    """(pack name, {did: handle}) for every account on the pack's list."""
    sp = xrpc("app.bsky.graph.getStarterPack", starterPack=pack_uri(arg))["starterPack"]
    items = paginate("app.bsky.graph.getList", "items", list=sp["record"]["list"])
    return sp["record"].get("name", ""), {i["subject"]["did"]: i["subject"]["handle"] for i in items}


def mutuals(actor: str) -> dict[str, str]:
    """{did: handle} of accounts the actor follows that follow them back."""
    follows = {p["did"]: p["handle"] for p in paginate("app.bsky.graph.getFollows", "follows", actor=actor)}
    followers = {p["did"] for p in paginate("app.bsky.graph.getFollowers", "followers", actor=actor)}
    return {did: h for did, h in follows.items() if did in followers}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("handle", nargs="?", default=DEFAULT_HANDLE)
    ap.add_argument("starter_pack", nargs="?", default=DEFAULT_PACK, help="bsky.app starter pack URL or at:// URI")
    args = ap.parse_args()
    handle = args.handle.lstrip("@")

    name, members = pack_members(args.starter_pack)
    moots = mutuals(handle)
    hits = sorted(moots[did] for did in moots if did in members)

    print(f"{handle}: {len(moots)} mutuals; {len(hits)} of them are in '{name}' ({len(members)} accounts)")
    for h in hits:
        print(f"  {h}")


if __name__ == "__main__":
    try:
        main()
    except (urllib.error.URLError, ValueError, KeyError) as e:
        sys.exit(f"error: {e}")
