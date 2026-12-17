#!/usr/bin/env python3
"""
Minimal atproto OAuth client for command-line scripts.

Signs in as a *loopback client* (client_id "http://localhost?..."), the
atproto profile for native apps: no client metadata to host, no client secret.
The flow is PAR + PKCE (S256) + DPoP (ES256), with the sign-in link printed for you to open, and the redirect caught by a
one-shot HTTP server on 127.0.0.1.

The session (access/refresh tokens, and the DPoP private key they are bound
to) is kept in supersecret, scope "bluesky-oauth", key = the account DID, so
later runs reuse and refresh it instead of signing in again.

Usage from a script:

    from atproto_oauth import get_session
    s = get_session("alice.bsky.social", scope="atproto space:*?authority=*&action=read_self")
    data = s.get("com.atproto.space.listSpaces", {"limit": 50})

CLI (sign in, or show the stored session):

    python3 atproto_oauth.py login <handle> [--scope "..."]
    python3 atproto_oauth.py whoami <handle>
    python3 atproto_oauth.py logout <handle>
"""

import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

import supersecret
from repo_cache import resolve_pds, to_did

SECRET_SCOPE = "bluesky-oauth"
USER_AGENT = "blueskyhacks-oauth/0.1"
DEFAULT_SCOPE = "atproto"
LOGIN_TIMEOUT = 300  # seconds to wait for the browser redirect


class OAuthError(Exception):
    pass


class XRPCError(Exception):
    def __init__(self, status: int, error: str, message: str):
        super().__init__(f"{status} {error}: {message}")
        self.status, self.error, self.message = status, error, message


# ── Small crypto helpers ──────────────────────────────────────────────────────

def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class DPoPKey:
    """An ES256 (P-256) key that signs DPoP proofs."""

    def __init__(self, key: ec.EllipticCurvePrivateKey | None = None):
        self.key = key or ec.generate_private_key(ec.SECP256R1())
        nums = self.key.public_key().public_numbers()
        self.jwk = {
            "kty": "EC", "crv": "P-256",
            "x": b64url(nums.x.to_bytes(32, "big")),
            "y": b64url(nums.y.to_bytes(32, "big")),
        }

    def to_pem(self) -> str:
        return self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()

    @classmethod
    def from_pem(cls, pem: str) -> "DPoPKey":
        return cls(serialization.load_pem_private_key(pem.encode(), None))

    def proof(self, method: str, url: str, nonce: str | None = None,
              access_token: str | None = None) -> str:
        u = urlparse(url)
        claims = {
            "jti": str(uuid.uuid4()),
            "htm": method.upper(),
            "htu": f"{u.scheme}://{u.netloc}{u.path}",  # no query or fragment
            "iat": int(time.time()),
        }
        if nonce:
            claims["nonce"] = nonce
        if access_token:
            claims["ath"] = b64url(hashlib.sha256(access_token.encode()).digest())
        header = {"typ": "dpop+jwt", "alg": "ES256", "jwk": self.jwk}
        signing_input = (b64url(json.dumps(header, separators=(",", ":")).encode()) + "." +
                         b64url(json.dumps(claims, separators=(",", ":")).encode()))
        r, s = decode_dss_signature(self.key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
        return signing_input + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


# ── DPoP-aware HTTP ───────────────────────────────────────────────────────────

class DPoPClient:
    """Sends DPoP-signed requests, retrying once when a server asks for a nonce.

    Nonces are kept per origin: the authorization server and the PDS issue
    their own.
    """

    def __init__(self, key: DPoPKey, nonces: dict | None = None):
        self.key = key
        self.nonces = nonces if nonces is not None else {}
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT

    @staticmethod
    def _origin(url: str) -> str:
        u = urlparse(url)
        return f"{u.scheme}://{u.netloc}"

    @staticmethod
    def _wants_nonce(resp: requests.Response) -> bool:
        if resp.status_code == 400:  # authorization server
            try:
                return resp.json().get("error") == "use_dpop_nonce"
            except ValueError:
                return False
        if resp.status_code == 401:  # resource server
            return "use_dpop_nonce" in resp.headers.get("WWW-Authenticate", "")
        return False

    def request(self, method: str, url: str, access_token: str | None = None,
                **kwargs) -> requests.Response:
        origin = self._origin(url)
        for _ in range(2):
            headers = dict(kwargs.pop("headers", None) or {})
            headers["DPoP"] = self.key.proof(method, url, self.nonces.get(origin), access_token)
            if access_token:
                headers["Authorization"] = f"DPoP {access_token}"
            resp = self.http.request(method, url, headers=headers, timeout=30, **kwargs)
            if resp.headers.get("DPoP-Nonce"):
                self.nonces[origin] = resp.headers["DPoP-Nonce"]
            if not self._wants_nonce(resp):
                return resp
        return resp


# ── Discovery ─────────────────────────────────────────────────────────────────

def discover(actor: str) -> dict:
    """handle/DID → {did, pds, issuer, metadata of the authorization server}."""
    did = to_did(actor)
    pds = resolve_pds(did).rstrip("/")
    pr = requests.get(f"{pds}/.well-known/oauth-protected-resource", timeout=30,
                      headers={"User-Agent": USER_AGENT})
    pr.raise_for_status()
    issuer = pr.json()["authorization_servers"][0].rstrip("/")
    asm = requests.get(f"{issuer}/.well-known/oauth-authorization-server", timeout=30,
                       headers={"User-Agent": USER_AGENT})
    asm.raise_for_status()
    meta = asm.json()
    if meta.get("issuer", "").rstrip("/") != issuer:
        raise OAuthError(f"authorization server metadata names issuer {meta.get('issuer')!r}, "
                         f"expected {issuer!r}")
    return {"did": did, "pds": pds, "issuer": issuer, "meta": meta}


# ── Loopback redirect ─────────────────────────────────────────────────────────

class _Callback(http.server.BaseHTTPRequestHandler):
    result: dict | None = None
    done = threading.Event()

    def do_GET(self):
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        if "code" not in q and "error" not in q:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = q
        ok = "code" in q
        body = ("<h2>Signed in. You can close this tab.</h2>" if ok else
                f"<h2>Sign-in failed: {q.get('error')}</h2><p>{q.get('error_description', '')}</p>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())
        type(self).done.set()

    def log_message(self, *args):
        pass


def _token_request(dpop: DPoPClient, meta: dict, form: dict) -> dict:
    resp = dpop.request("POST", meta["token_endpoint"], data=form)
    if resp.status_code != 200:
        raise OAuthError(f"token endpoint: {resp.status_code} {resp.text}")
    return resp.json()


def login(actor: str, scope: str = DEFAULT_SCOPE) -> "OAuthSession":
    """Interactive sign-in: prints a link to open, returns a stored session."""
    info = discover(actor)
    meta = info["meta"]

    server = http.server.HTTPServer(("127.0.0.1", 0), _Callback)
    _Callback.result, _Callback.done = None, threading.Event()
    redirect_uri = f"http://127.0.0.1:{server.server_port}/callback"
    client_id = "http://localhost?" + urlencode({"redirect_uri": redirect_uri, "scope": scope})

    key = DPoPKey()
    dpop = DPoPClient(key)
    verifier = b64url(secrets.token_bytes(32))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state = b64url(secrets.token_bytes(16))

    par = dpop.request("POST", meta["pushed_authorization_request_endpoint"], data={
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "login_hint": actor,
    })
    if par.status_code not in (200, 201):
        server.server_close()
        detail = par.text
        try:
            if par.json().get("error") == "invalid_scope":
                detail += ("\n(The authorization server doesn't accept this scope. "
                           "It may not support the permissions it names yet.)")
        except ValueError:
            pass
        raise OAuthError(f"pushed authorization request: {par.status_code} {detail}")
    request_uri = par.json()["request_uri"]

    auth_url = meta["authorization_endpoint"] + "?" + urlencode(
        {"client_id": client_id, "request_uri": request_uri})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"Open this in your browser (one browser only) to sign in as {actor}:\n  {auth_url}",
          file=sys.stderr)
    try:
        if not _Callback.done.wait(LOGIN_TIMEOUT):
            raise OAuthError("timed out waiting for the browser redirect")
    finally:
        server.shutdown()
        server.server_close()

    q = _Callback.result or {}
    if "error" in q:
        raise OAuthError(f"authorization refused: {q['error']} {q.get('error_description', '')}")
    if q.get("state") != state:
        raise OAuthError("state mismatch in redirect")
    if q.get("iss", "").rstrip("/") != info["issuer"]:
        raise OAuthError(f"redirect came from issuer {q.get('iss')!r}, expected {info['issuer']!r}")

    tok = _token_request(dpop, meta, {
        "grant_type": "authorization_code",
        "code": q["code"],
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "client_id": client_id,
    })
    if tok.get("sub") != info["did"]:
        raise OAuthError(f"token is for {tok.get('sub')!r}, expected {info['did']!r}")

    session = OAuthSession({
        "did": info["did"], "handle": actor, "pds": info["pds"], "issuer": info["issuer"],
        "token_endpoint": meta["token_endpoint"],
        "revocation_endpoint": meta.get("revocation_endpoint"),
        "client_id": client_id,
        "dpop_key": key.to_pem(), "nonces": dpop.nonces,
        **_token_fields(tok),
    })
    session.save()
    return session


def _token_fields(tok: dict) -> dict:
    return {
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token"),
        "scope": tok.get("scope", ""),
        "expires_at": time.time() + tok.get("expires_in", 300),
    }


# ── Session ───────────────────────────────────────────────────────────────────

class OAuthSession:
    def __init__(self, data: dict):
        self.data = data
        self.dpop = DPoPClient(DPoPKey.from_pem(data["dpop_key"]), data.setdefault("nonces", {}))

    did = property(lambda self: self.data["did"])
    pds = property(lambda self: self.data["pds"])
    scopes = property(lambda self: set(self.data.get("scope", "").split()))

    def save(self) -> None:
        supersecret.storeSecret(SECRET_SCOPE, self.did, json.dumps(self.data))

    @classmethod
    def load(cls, did: str) -> "OAuthSession | None":
        if not supersecret.hasSecret(SECRET_SCOPE, did):
            return None
        data = json.loads(supersecret.getSecret(SECRET_SCOPE, did))
        return cls(data) if data else None  # {} means logged out

    def refresh(self) -> None:
        if not self.data.get("refresh_token"):
            raise OAuthError("session has no refresh token")
        tok = _token_request(self.dpop, {"token_endpoint": self.data["token_endpoint"]}, {
            "grant_type": "refresh_token",
            "refresh_token": self.data["refresh_token"],
            "client_id": self.data["client_id"],
        })
        if tok.get("sub") != self.did:
            raise OAuthError(f"refreshed token is for {tok.get('sub')!r}, expected {self.did!r}")
        self.data.update(_token_fields(tok))
        self.save()

    def _xrpc(self, method: str, nsid: str, **kwargs):
        if time.time() > self.data["expires_at"] - 30:
            self.refresh()
        url = f"{self.pds}/xrpc/{nsid}"
        nonces_before = dict(self.dpop.nonces)
        resp = self.dpop.request(method, url, access_token=self.data["access_token"], **kwargs)
        if resp.status_code == 401 and "invalid_token" in resp.headers.get("WWW-Authenticate", ""):
            self.refresh()
            resp = self.dpop.request(method, url, access_token=self.data["access_token"], **kwargs)
        if self.dpop.nonces != nonces_before:
            self.save()  # keep the latest nonces
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            raise XRPCError(resp.status_code, body.get("error", "HTTPError"),
                            body.get("message", resp.text[:200]))
        return resp.json() if resp.content else None

    def get(self, nsid: str, params: dict | None = None):
        return self._xrpc("GET", nsid, params={k: v for k, v in (params or {}).items() if v is not None})

    def post(self, nsid: str, body: dict | None = None):
        return self._xrpc("POST", nsid, json=body or {})

    def logout(self) -> None:
        endpoint = self.data.get("revocation_endpoint")
        if endpoint and self.data.get("refresh_token"):
            self.dpop.request("POST", endpoint, data={
                "token": self.data["refresh_token"], "client_id": self.data["client_id"]})
        supersecret.storeSecret(SECRET_SCOPE, self.did, json.dumps({}))


def get_session(actor: str, scope: str = DEFAULT_SCOPE) -> OAuthSession:
    """A stored session for actor that covers scope; signs in if needed."""
    session = OAuthSession.load(to_did(actor))
    if session and set(scope.split()) <= session.scopes:
        try:
            if time.time() > session.data["expires_at"] - 30:
                session.refresh()
            return session
        except OAuthError as e:
            print(f"Stored session couldn't be refreshed ({e}); signing in again.", file=sys.stderr)
    return login(actor, scope)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("login", help="sign in and store the session")
    p.add_argument("actor")
    p.add_argument("--scope", default=DEFAULT_SCOPE)
    sub.add_parser("whoami", help="show the stored session").add_argument("actor")
    sub.add_parser("logout", help="revoke and forget the stored session").add_argument("actor")
    args = ap.parse_args()

    if args.cmd == "login":
        s = login(args.actor, args.scope)
        print(f"Signed in as {s.did} on {s.pds}; granted scope: {s.data['scope']}")
    elif args.cmd == "whoami":
        s = OAuthSession.load(to_did(args.actor))
        if not s:
            print("No stored session.")
            return 1
        left = int(s.data["expires_at"] - time.time())
        print(f"{s.did} on {s.pds}\n  scope: {s.data['scope']}\n  access token "
              f"{'expires in %ds' % left if left > 0 else 'expired (will refresh)'}")
    elif args.cmd == "logout":
        s = OAuthSession.load(to_did(args.actor))
        if s:
            s.logout()
        print("Logged out.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
