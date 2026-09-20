#!/usr/bin/env python3
"""
bsky_thread.py — Reconstruct a Bluesky thread bypassing block relationships.

Instead of using the AppView (which enforces blocks), this script:
  1. Fetches the root post and its known replies from the host's PDS
  2. For each reply author, fetches their PDS directly to get the post
  3. Recursively expands the thread

This mirrors how Constellation works: reading from individual PDSes
rather than the centralised AppView.

Usage:
    python3 bsky_thread.py <post-url-or-at-uri> [--depth N] [--no-color]

Examples:
    python3 bsky_thread.py https://bsky.app/profile/shibbi.me/post/3m2agljtsl22p
    python3 bsky_thread.py at://did:plc:hu35oubkccqrxl4ldgczpgw7/app.bsky.feed.post/3m2agljtsl22p
    python3 bsky_thread.py https://bsky.app/profile/shibbi.me/post/3m2agljtsl22p --depth 20 --no-color

Requirements:
    pip install httpx
"""

import sys
import json
import re
import hashlib
import textwrap
import argparse
from datetime import datetime, timezone
from collections import defaultdict
from typing import Optional

try:
    import httpx
except ImportError:
    print("Missing dependency: pip install httpx", file=sys.stderr)
    sys.exit(1)

# ── ANSI colours ──────────────────────────────────────────────────────────────

RESET  = "\033[0m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
CYAN    = "\033[36m"
YELLOW  = "\033[33m"
GREEN   = "\033[32m"
RED     = "\033[31m"
BLUE    = "\033[34m"
MAGENTA = "\033[35m"

BRIGHT_CYAN    = "\033[96m"
BRIGHT_YELLOW  = "\033[93m"
BRIGHT_GREEN   = "\033[92m"
BRIGHT_RED     = "\033[91m"
BRIGHT_BLUE    = "\033[94m"
BRIGHT_MAGENTA = "\033[95m"

# Cycled by reply depth (1 = direct reply to root, 2 = reply to that, ...)
DEPTH_COLORS = [CYAN, YELLOW, GREEN, MAGENTA, RED, BLUE]

# Hashed by author DID, so a given user keeps the same colour everywhere
# in the thread, independent of depth.
AUTHOR_COLORS = [
    CYAN, YELLOW, GREEN, MAGENTA, RED, BLUE,
    BRIGHT_CYAN, BRIGHT_YELLOW, BRIGHT_GREEN, BRIGHT_MAGENTA, BRIGHT_RED, BRIGHT_BLUE,
]

USE_COLOR = True  # disabled by --no-color

def c(code, text):
    return f"{code}{text}{RESET}" if USE_COLOR else text


def depth_color(depth: int) -> str:
    """Colour for a given reply depth (root = depth 0)."""
    if depth <= 0:
        return CYAN
    return DEPTH_COLORS[(depth - 1) % len(DEPTH_COLORS)]


def author_color(did: str) -> str:
    """Deterministic, stable colour for a given author DID."""
    idx = int(hashlib.sha256(did.encode()).hexdigest(), 16) % len(AUTHOR_COLORS)
    return AUTHOR_COLORS[idx]


def colored_bar(indent: int) -> str:
    """
    Indentation guide: blank space for ancestor levels, with only the
    final '│ ' (this post's own depth) drawn, coloured to match.
    """
    if indent <= 0:
        return ""
    return "  " * (indent - 1) + c(depth_color(indent), "│ ")


# ── AT Protocol helpers ───────────────────────────────────────────────────────

PLC_DIRECTORY = "https://plc.directory"
BSKY_APPVIEW  = "https://public.api.bsky.app"
CONSTELLATION = "https://constellation.microcosm.blue"

_pds_cache: dict[str, str] = {}
_handle_cache: dict[str, str] = {}
_profile_cache: dict[str, dict] = {}

client = httpx.Client(
    timeout=15,
    follow_redirects=True,
    headers={"User-Agent": "bsky-thread-viewer/1.0"},
)


def resolve_did(did: str) -> str:
    """Return the PDS base URL for a DID."""
    if did in _pds_cache:
        return _pds_cache[did]

    if did.startswith("did:plc:"):
        url = f"{PLC_DIRECTORY}/{did}"
    elif did.startswith("did:web:"):
        host = did[len("did:web:"):]
        url = f"https://{host}/.well-known/did.json"
    else:
        raise ValueError(f"Unknown DID method: {did}")

    try:
        r = client.get(url)
        r.raise_for_status()
        doc = r.json()
    except Exception as e:
        raise RuntimeError(f"Could not resolve DID {did}: {e}")

    pds = None
    for svc in doc.get("service", []):
        if svc.get("type") == "AtprotoPersonalDataServer":
            pds = svc["serviceEndpoint"].rstrip("/")
            break
    if not pds:
        raise RuntimeError(f"No PDS found in DID doc for {did}")

    _pds_cache[did] = pds
    return pds


def resolve_handle(handle: str) -> str:
    """Resolve a handle to a DID via DNS or HTTP well-known."""
    if handle in _handle_cache:
        return _handle_cache[handle]

    # Try AppView resolve first (fast)
    try:
        r = client.get(f"{BSKY_APPVIEW}/xrpc/com.atproto.identity.resolveHandle",
                        params={"handle": handle})
        r.raise_for_status()
        did = r.json()["did"]
        _handle_cache[handle] = did
        return did
    except Exception:
        pass

    # Fallback: HTTP well-known
    try:
        r = client.get(f"https://{handle}/.well-known/atproto-did")
        r.raise_for_status()
        did = r.text.strip()
        _handle_cache[handle] = did
        return did
    except Exception:
        pass

    raise RuntimeError(f"Could not resolve handle: {handle}")


def parse_post_url(url_or_uri: str) -> tuple[str, str]:
    """
    Parse a bsky.app URL or AT URI into (did, rkey).

    Accepts:
        https://bsky.app/profile/<handle-or-did>/post/<rkey>
        at://<did>/<collection>/<rkey>
    """
    url_or_uri = url_or_uri.strip()

    # AT URI
    if url_or_uri.startswith("at://"):
        parts = url_or_uri[len("at://"):].split("/")
        if len(parts) < 3:
            raise ValueError(f"Bad AT URI: {url_or_uri}")
        authority = parts[0]
        rkey = parts[-1]
        if authority.startswith("did:"):
            return authority, rkey
        else:
            return resolve_handle(authority), rkey

    # bsky.app URL
    m = re.match(
        r"https?://bsky\.app/profile/([^/]+)/post/([^/?#]+)",
        url_or_uri,
    )
    if m:
        actor, rkey = m.group(1), m.group(2)
        if actor.startswith("did:"):
            return actor, rkey
        return resolve_handle(actor), rkey

    raise ValueError(f"Cannot parse as post URL or AT URI: {url_or_uri}")


def get_record(did: str, collection: str, rkey: str) -> Optional[dict]:
    """Fetch a single record from the author's own PDS."""
    try:
        pds = resolve_did(did)
        r = client.get(
            f"{pds}/xrpc/com.atproto.repo.getRecord",
            params={"repo": did, "collection": collection, "rkey": rkey},
        )
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def get_profile(did: str) -> dict:
    """Fetch profile (handle + displayName) from AppView."""
    if did in _profile_cache:
        return _profile_cache[did]
    try:
        r = client.get(f"{BSKY_APPVIEW}/xrpc/app.bsky.actor.getProfile",
                        params={"actor": did})
        r.raise_for_status()
        p = r.json()
        _profile_cache[did] = p
        return p
    except Exception:
        return {"handle": did, "displayName": ""}


def appview_thread(did: str, rkey: str, depth: int = 10) -> Optional[dict]:
    """
    Get thread from AppView. This enforces block relationships but is
    useful to discover reply URIs.
    """
    uri = f"at://{did}/app.bsky.feed.post/{rkey}"
    try:
        r = client.get(
            f"{BSKY_APPVIEW}/xrpc/app.bsky.feed.getPostThread",
            params={"uri": uri, "depth": depth, "parentHeight": 5},
        )
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


# ── Thread node ───────────────────────────────────────────────────────────────

class Post:
    def __init__(self, did: str, rkey: str, record: dict, raw: Optional[dict] = None):
        self.did    = did
        self.rkey   = rkey
        self.record = record          # the lexicon record (text, reply, embed…)
        self.raw    = raw or {}       # raw AppView post object if available
        self.replies: list["Post"] = []
        self.blocked = False          # True if only visible via PDS bypass

    @property
    def uri(self) -> str:
        return f"at://{self.did}/app.bsky.feed.post/{self.rkey}"

    @property
    def created_at(self) -> str:
        return self.record.get("createdAt", "")

    @property
    def text(self) -> str:
        return self.record.get("text", "")

    @property
    def reply_parent_uri(self) -> Optional[str]:
        r = self.record.get("reply")
        if r:
            return r.get("parent", {}).get("uri")
        return None

    def web_url(self) -> str:
        profile = get_profile(self.did)
        handle = profile.get("handle", self.did)
        return f"https://bsky.app/profile/{handle}/post/{self.rkey}"

    def author_label(self) -> str:
        profile = get_profile(self.did)
        handle = profile.get("handle", self.did)
        name   = profile.get("displayName", "").strip()
        if name:
            return f"{name} (@{handle})"
        return f"@{handle}"

    def fmt_time(self) -> str:
        try:
            dt = datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))
            dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            return self.created_at


# ── Thread reconstruction ─────────────────────────────────────────────────────

def fetch_post_direct(did: str, rkey: str) -> Optional[Post]:
    """Fetch a post directly from the author's PDS, bypassing AppView."""
    rec = get_record(did, "app.bsky.feed.post", rkey)
    if rec and "value" in rec:
        return Post(did, rkey, rec["value"])
    return None


def collect_reply_uris_from_appview(thread_node: dict, uris: set):
    """Walk the AppView thread tree and collect all reply AT URIs we can see."""
    if not thread_node:
        return
    t = thread_node.get("$type", "")
    if t == "app.bsky.feed.defs#threadViewPost":
        post = thread_node.get("post", {})
        uri = post.get("uri")
        if uri:
            uris.add(uri)
        for reply in thread_node.get("replies", []):
            collect_reply_uris_from_appview(reply, uris)
    elif t in ("app.bsky.feed.defs#blockedPost", "app.bsky.feed.defs#notFoundPost"):
        uri = thread_node.get("uri")
        if uri:
            uris.add(uri)


def constellation_reply_uris(target_uri: str) -> list[str]:
    """
    Find all posts whose `reply.parent.uri` points at target_uri, via
    Constellation's backlink index. Unlike the AppView, Constellation
    isn't block-aware, so this finds replies the AppView hides entirely
    (it omits blocked replies from `replies` rather than stubbing them).
    """
    uris = []
    cursor = None
    while True:
        params = {
            "target": target_uri,
            "collection": "app.bsky.feed.post",
            "path": ".reply.parent.uri",
        }
        if cursor:
            params["cursor"] = cursor
        try:
            r = client.get(f"{CONSTELLATION}/links", params=params)
            r.raise_for_status()
            data = r.json()
        except Exception:
            break
        for rec in data.get("linking_records", []):
            uris.append(f"at://{rec['did']}/{rec['collection']}/{rec['rkey']}")
        cursor = data.get("cursor")
        if not cursor:
            break
    return uris


def parse_at_uri(uri: str) -> tuple[str, str, str]:
    """at://did/collection/rkey -> (did, collection, rkey)"""
    parts = uri[len("at://"):].split("/")
    return parts[0], parts[1], parts[2]


def find_thread_root(did: str, rkey: str, max_depth: int = 50) -> tuple[str, str]:
    """
    Walk up reply.parent links from a given post to find the thread root,
    fetching each ancestor directly from its author's PDS (bypasses
    blocks, same as the rest of this script).
    """
    for _ in range(max_depth):
        post = fetch_post_direct(did, rkey)
        if not post:
            break
        parent_uri = post.reply_parent_uri
        if not parent_uri:
            break
        try:
            p_did, collection, p_rkey = parse_at_uri(parent_uri)
        except Exception:
            break
        if collection != "app.bsky.feed.post":
            break
        did, rkey = p_did, p_rkey
    return did, rkey


def build_thread(
    root_did: str,
    root_rkey: str,
    max_depth: int = 15,
) -> Post:
    """
    Reconstruct the thread, bypassing blocks by fetching from each
    author's PDS when the AppView returns a blockedPost node.
    """
    root_uri = f"at://{root_did}/app.bsky.feed.post/{root_rkey}"

    print(c(DIM, "  Fetching thread from AppView…"), file=sys.stderr)

    # 1. Get what AppView can give us (visible posts + blocked stubs)
    av_thread = appview_thread(root_did, root_rkey, depth=max_depth)

    # Collect all URIs the AppView knows about (including blocked stubs)
    known_uris: set[str] = {root_uri}
    if av_thread and "thread" in av_thread:
        collect_reply_uris_from_appview(av_thread["thread"], known_uris)

    print(c(DIM, f"  AppView returned {len(known_uris)} URI(s)"), file=sys.stderr)

    # 1b. Expand via Constellation's backlink index. The AppView simply
    # omits replies it doesn't want to show (e.g. across a block) rather
    # than stubbing them out, so it can't be relied on alone to discover
    # every reply. Constellation isn't block-aware and indexes
    # reply.parent.uri backlinks directly from the network.
    print(c(DIM, "  Expanding via Constellation…"), file=sys.stderr)
    frontier = list(known_uris)
    depth = 0
    while frontier and depth <= max_depth:
        next_frontier = []
        for uri in frontier:
            for reply_uri in constellation_reply_uris(uri):
                if reply_uri not in known_uris:
                    known_uris.add(reply_uri)
                    next_frontier.append(reply_uri)
        frontier = next_frontier
        depth += 1

    print(c(DIM, f"  {len(known_uris)} URI(s) known after Constellation expansion"), file=sys.stderr)

    # 2. For each URI, fetch the actual record from the author's PDS
    posts_by_uri: dict[str, Post] = {}

    for uri in known_uris:
        try:
            did, collection, rkey = parse_at_uri(uri)
        except Exception:
            continue
        if collection != "app.bsky.feed.post":
            continue
        p = fetch_post_direct(did, rkey)
        if p:
            posts_by_uri[uri] = p

    # Make sure root is present
    if root_uri not in posts_by_uri:
        root_post = fetch_post_direct(root_did, root_rkey)
        if not root_post:
            raise RuntimeError("Could not fetch root post")
        posts_by_uri[root_uri] = root_post

    # 3. Build parent→children map
    children: dict[str, list[str]] = defaultdict(list)
    for uri, post in posts_by_uri.items():
        parent = post.reply_parent_uri
        if parent:
            children[parent].append(uri)

    # 4. Sort children by createdAt
    for parent_uri in children:
        children[parent_uri].sort(
            key=lambda u: posts_by_uri[u].created_at if u in posts_by_uri else ""
        )

    # 5. Attach children recursively
    def attach(post: Post, depth: int = 0):
        if depth > max_depth:
            return
        for child_uri in children.get(post.uri, []):
            child = posts_by_uri.get(child_uri)
            if child:
                post.replies.append(child)
                attach(child, depth + 1)

    root = posts_by_uri[root_uri]
    attach(root)

    total = len(posts_by_uri)
    print(c(DIM, f"  Reconstructed {total} post(s) total"), file=sys.stderr)

    return root


# ── Display ───────────────────────────────────────────────────────────────────

def render_post(post: Post, indent: int = 0, is_root: bool = False):
    bar    = colored_bar(indent)
    a_color = author_color(post.did)

    # Author line
    author = post.author_label()
    time   = post.fmt_time()
    url    = post.web_url()

    if is_root:
        print(f"\n{c(BOLD+a_color, author)}  {c(DIM, time)}")
        print(c(BLUE, url))
        print(c(DIM, "─" * 72))
    else:
        connector = "├─ " if indent > 0 else ""
        print(f"\n{bar}{c(BOLD+a_color, connector + author)}  {c(DIM, time)}")
        print(f"{bar}{c(BLUE, url)}")

    # Post text (wrapped)
    width = max(40, 76 - indent * 2)
    lines = post.text.split("\n")
    for line in lines:
        if line:
            wrapped = textwrap.fill(line, width=width)
            for wl in wrapped.split("\n"):
                print(f"{bar}{wl}")
        else:
            print(bar)

    # Recurse into replies
    for reply in post.replies:
        render_post(reply, indent + 1)


def render_thread(root: Post):
    print(c(BOLD + GREEN, "\n═══ Thread ════════════════════════════════════════════════════════════"))
    render_post(root, indent=0, is_root=True)
    print(c(BOLD + GREEN, "\n═══════════════════════════════════════════════════════════════════════\n"))


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    global USE_COLOR

    parser = argparse.ArgumentParser(
        description="Reconstruct a Bluesky thread, bypassing block relationships.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("url", help="Post URL (bsky.app) or AT URI")
    parser.add_argument("--depth", type=int, default=15,
                        help="Maximum reply depth to fetch (default: 15)")
    parser.add_argument("--no-color", action="store_true",
                        help="Disable ANSI colour output")
    parser.add_argument("--json", action="store_true",
                        help="Output raw JSON instead of formatted text")

    args = parser.parse_args()
    USE_COLOR = not args.no_color

    print(c(DIM, f"Resolving: {args.url}"), file=sys.stderr)

    try:
        did, rkey = parse_post_url(args.url)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    print(c(DIM, f"DID: {did}  rkey: {rkey}"), file=sys.stderr)

    print(c(DIM, "  Walking up to thread root…"), file=sys.stderr)
    root_did, root_rkey = find_thread_root(did, rkey)
    if (root_did, root_rkey) != (did, rkey):
        print(c(DIM, f"  Root: at://{root_did}/app.bsky.feed.post/{root_rkey}"), file=sys.stderr)

    try:
        root = build_thread(root_did, root_rkey, max_depth=args.depth)
    except Exception as e:
        print(f"Error building thread: {e}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        def to_dict(p: Post) -> dict:
            return {
                "uri": p.uri,
                "url": p.web_url(),
                "author": p.author_label(),
                "createdAt": p.created_at,
                "text": p.text,
                "replies": [to_dict(r) for r in p.replies],
            }
        print(json.dumps(to_dict(root), indent=2, ensure_ascii=False))
    else:
        render_thread(root)


if __name__ == "__main__":
    main()