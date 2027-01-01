#!/usr/bin/env python3

import argparse
import json
import os
import tempfile
import urllib.parse
import urllib.request


def get_json(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "sync_repo.py/1.0"},
    )

    with urllib.request.urlopen(req) as response:
        return json.load(response)


def resolve_handle(handle):
    url = (
        "https://public.api.bsky.app/xrpc/"
        "com.atproto.identity.resolveHandle"
        "?handle=" + urllib.parse.quote(handle)
    )

    return get_json(url)["did"]


def get_did_document(did):
    if did.startswith("did:plc:"):
        url = "https://plc.directory/" + urllib.parse.quote(
            did,
            safe=":",
        )

    elif did.startswith("did:web:"):
        domain = did[len("did:web:"):].replace(":", "/")

        if "/" in domain:
            url = f"https://{domain}/did.json"
        else:
            url = f"https://{domain}/.well-known/did.json"

    else:
        raise RuntimeError(f"Unsupported DID method: {did}")

    return get_json(url)


def get_pds_url(did_document):
    for service in did_document.get("service", []):
        if (
            service.get("id") == "#atproto_pds"
            or service.get("type") == "AtprotoPersonalDataServer"
        ):
            endpoint = service.get("serviceEndpoint")

            if endpoint:
                return endpoint.rstrip("/")

    raise RuntimeError("Could not find PDS in DID document")


def download_repo(pds, did, destination):
    url = (
        f"{pds}/xrpc/com.atproto.sync.getRepo"
        "?did=" + urllib.parse.quote(did)
    )

    directory = os.path.dirname(os.path.abspath(destination))
    basename = os.path.basename(destination)

    fd, temp_path = tempfile.mkstemp(
        prefix=basename + ".",
        suffix=".tmp",
        dir=directory,
    )

    try:
        with os.fdopen(fd, "wb") as output:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "sync_repo.py/1.0",
                    "Accept": "application/vnd.ipld.car",
                },
            )

            with urllib.request.urlopen(req) as response:
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)

            output.flush()
            os.fsync(output.fileno())

        os.replace(temp_path, destination)

    except Exception:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass

        raise


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Download an AT Protocol repository from its PDS "
            "and store it as a CAR file."
        )
    )

    parser.add_argument(
        "handle",
        metavar="HANDLE",
        help="AT Protocol handle, e.g. eigenvalue.bsky.social",
    )

    return parser.parse_args()


def main():
    args = parse_args()

    handle = args.handle.removeprefix("@")
    filename = f"{handle}.car"

    print(f"Resolving {handle}...")
    did = resolve_handle(handle)
    print(f"DID: {did}")

    print("Finding PDS...")
    did_document = get_did_document(did)
    pds = get_pds_url(did_document)
    print(f"PDS: {pds}")

    action = "Updating" if os.path.exists(filename) else "Creating"
    print(f"{action} {filename}...")

    download_repo(pds, did, filename)

    size = os.path.getsize(filename)
    print(f"Done: {filename} ({size:,} bytes)")


if __name__ == "__main__":
    main()