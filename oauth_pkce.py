#!/usr/bin/env python3
"""PKCE loopback login for the personal Antigravity OAuth client.

Run: python3 oauth_pkce.py --login [--out ~/.gemini/accounts/pkce.json]
Headless: add --code CODE (or paste the callback URL at the prompt).
The token file has the app's shape: {"token": {...}, "auth_method": "consumer", "id_token": ""}.
"""
import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
AUTH_URL = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
    "https://www.googleapis.com/auth/aicode",
)
DEFAULT_OUT = os.path.expanduser("~/.gemini/accounts/pkce.json")


def pkce_pair():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(client_id, redirect_uri, state, challenge):
    params = {
        "access_type": "offline",
        "client_id": client_id,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "consent",
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
    }
    # The app writes the query keys in name order.
    return AUTH_URL + "?" + urllib.parse.urlencode(sorted(params.items()))


def token_envelope(resp):
    expires = int(resp.get("expires_in") or 3600)
    expiry = datetime.fromtimestamp(int(time.time()) + expires, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "token": {
            "access_token": resp.get("access_token", ""),
            "token_type": resp.get("token_type", "Bearer"),
            "refresh_token": resp.get("refresh_token", ""),
            "expiry": expiry,
        },
        "auth_method": "consumer",
        "id_token": resp.get("id_token", ""),
    }


def exchange_code(code, verifier, redirect_uri, client_id, client_secret=None, open_url=urllib.request.urlopen):
    form = {
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if client_secret:
        form["client_secret"] = client_secret
    data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with open_url(req, timeout=30) as resp:
        return token_envelope(json.load(resp))


def store_token(path, envelope):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(envelope, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _load_client():
    import agy_bridge
    try:
        return agy_bridge.load_oauth_client()
    except Exception:
        return {"client_id": CLIENT_ID, "client_secret": ""}


class _Callback(http.server.BaseHTTPRequestHandler):
    code = None
    state = None
    got = threading.Event()

    def log_message(self, *a):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.path != "/oauth-callback":
            self.send_error(404)
            return
        if q.get("state", [None])[0] == self.state:
            self.code = q.get("code", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<html><body>Signed in. You can close this window.</body></html>")
        self.got.set()


def _wait_for_code(server, timeout=300):
    server.got.wait(timeout)
    return server.code


def login(out_path=DEFAULT_OUT, pasted=None, open_browser=False, timeout=300, client=None, open_url=urllib.request.urlopen):
    client = client or _load_client()
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    handler = type("_H", (_Callback,), {"state": state, "code": None, "got": threading.Event()})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    redirect_uri = f"http://127.0.0.1:{server.server_port}/oauth-callback"
    url = authorize_url(client["client_id"], redirect_uri, state, challenge)
    print(url, flush=True)
    print(f"redirect_uri: {redirect_uri}", flush=True)
    code = pasted
    if code:
        server.server_close()
    if not code:
        if open_browser:
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            code = _wait_for_code(server, timeout)
        finally:
            server.shutdown()
    if isinstance(code, str) and ("code=" in code or "://" in code):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(code).query)
        code = q.get("code", [code])[0]
    if not code:
        raise RuntimeError("no authorization code received")
    envelope = exchange_code(code, verifier, redirect_uri, client["client_id"],
                             client.get("client_secret") or None, open_url=open_url)
    store_token(out_path, envelope)
    return out_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="PKCE login for the Antigravity bridge")
    ap.add_argument("--login", action="store_true", help="start the loopback PKCE login")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--code", default=None, help="pasted authorization code or callback URL")
    ap.add_argument("--open", action="store_true", help="open the URL in the browser")
    a = ap.parse_args(argv)
    if not a.login:
        ap.print_help()
        return 1
    if a.code is None and not sys.stdin.isatty():
        print("paste the authorization code or callback URL:", flush=True)
        a.code = sys.stdin.readline().strip() or None
    path = login(a.out, pasted=a.code, open_browser=a.open)
    print(f"token stored: {path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
