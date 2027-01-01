#!/usr/bin/env python3

import argparse
from pathlib import Path

import requests

def resolve_handle(handle: str):
    """
    Resolve a Bluesky handle -> DID
    """
    url = "https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle"
    r = requests.get(url, params={"handle": handle}, timeout=10)
    r.raise_for_status()
    return r.json()["did"]


def get_did_doc(did: str):
    """
    Fetch DID document from PLC directory
    """
    if not did.startswith("did:plc:"):
        raise ValueError("Only did:plc supported in this simple example")

    plc_id = did.split(":")[-1]
    url = f"https://plc.directory/{did}"
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    return r.json()


def extract_pds(did_doc: dict):
    """
    Find the PDS endpoint from service entries
    """
    for svc in did_doc.get("service", []):
        if svc.get("type") == "AtprotoPersonalDataServer":
            return svc.get("serviceEndpoint")
    return None

def download_repo(did: str, pds: str, out_path: str) -> None:
    """
    Download the user's ATProto repo as a CAR file from their PDS.
    """
    url = f"{pds.rstrip('/')}/xrpc/com.atproto.sync.getRepo"

    with requests.get(url, params={"did": did}, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)

def grab_one(handle: str, out_path: str) -> None:
    did = resolve_handle(handle)
    did_doc = get_did_doc(did)
    pds = extract_pds(did_doc)

    print(f"handle: {handle}")
    print(f"did:    {did}")
    print(f"pds:    {pds or 'not found'}")

    if not pds:
        raise RuntimeError("No PDS endpoint found in DID document")

    download_repo(did, pds, out_path)
    print(f"saved:  {out_path}")

def main():
    parser = argparse.ArgumentParser(
        description="Download a Bluesky user's ATProto repo as a CAR file."
    )
    parser.add_argument(
        "handles",
        metavar="handle.bsky.social",
        nargs="+",
        help="One or more Bluesky handles to grab repos for",
    )
    parser.add_argument(
        "-o", "--output-dir",
        default=".",
        help="Directory to save the .car files to (default: current directory)",
    )
    args = parser.parse_args()

    handles = [h.lstrip("@") for h in args.handles]

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    for handle in handles:
        out_path = out_dir / f"{handle}.car"
        try:
            grab_one(handle, out_path)
        except Exception as e:
            print(f"failed: {handle}: {e}")

if __name__ == "__main__":
    main()
