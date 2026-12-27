"""Offline tests for the device profile, installed-version detection, and PKCE login."""
import io
import json
import os
import plistlib
import stat
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import agy_bridge  # noqa: E402
import device  # noqa: E402
import identity  # noqa: E402
import oauth_pkce  # noqa: E402


class DeviceTests(unittest.TestCase):
    def test_profile_persists_and_hostname(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(agy_bridge, "CONFIG_DIR", td):
                device.reset()
                first = device.load()
                self.assertRegex(first["installation_id"], r"^[0-9a-f-]{36}$")
                device.reset()
                second = device.load()
                self.assertEqual(first["installation_id"], second["installation_id"])
                self.assertEqual(device.hostname(first), f"{first['user_name']}s-MacBook-Pro.local")
                device.reset()


class InstalledVersionTests(unittest.TestCase):
    def test_detect_and_cache(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = os.path.join(td, "Antigravity.app")
            os.makedirs(os.path.join(bundle, "Contents", "Resources", "bin"))
            with open(os.path.join(bundle, "Contents", "Info.plist"), "wb") as f:
                plistlib.dump({"CFBundleShortVersionString": "9.9.9", "CFBundleVersion": "1"}, f)
            with open(os.path.join(bundle, "Contents", "Resources", "bin", "language_server"), "wb") as f:
                f.write(b"junk" * 100 + b"changelist 123456789 with baseline 1000" + b"x" * 100)
            found = identity.detect_installed_version(bundle)
            self.assertEqual(found, {"version": "9.9.9", "build": "123456789"})
            state = os.path.join(td, "state")
            with mock.patch.object(identity, "_state_dir", lambda: state):
                identity.refresh_installed_version(bundle)
                with mock.patch.dict(os.environ, {"AGY_BRIDGE_APP_VERSION": "", "AGY_BRIDGE_BUILD": ""}):
                    self.assertEqual(identity.app_version(), "9.9.9")
                    self.assertEqual(identity.app_build(), "123456789")
                    self.assertTrue(identity.spaced_json())
                with mock.patch.dict(os.environ, {"AGY_BRIDGE_APP_VERSION": "1.0.0", "AGY_BRIDGE_BUILD": "2"}):
                    self.assertEqual(identity.app_version(), "1.0.0")
                    self.assertEqual(identity.app_build(), "2")
                    self.assertFalse(identity.spaced_json())

    def test_missing_bundle_returns_empty(self):
        self.assertEqual(identity.detect_installed_version("/nonexistent.app"), {})


class PkceTests(unittest.TestCase):
    def test_pair_and_url(self):
        verifier, challenge = oauth_pkce.pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        import base64
        import hashlib
        want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(challenge, want)
        url = oauth_pkce.authorize_url("cid", "http://127.0.0.1:9/oauth-callback", "st", challenge)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["access_type"], ["offline"])
        self.assertEqual(q["state"], ["st"])
        self.assertEqual(q["response_type"], ["code"])
        self.assertEqual(q["redirect_uri"], ["http://127.0.0.1:9/oauth-callback"])
        keys = [k for k, _ in urllib.parse.parse_qsl(urllib.parse.urlparse(url).query)]
        self.assertEqual(keys, sorted(keys))

    def test_exchange_and_store(self):
        captured = {}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=30):
            captured["url"] = req.full_url
            captured["body"] = urllib.parse.parse_qs(req.data.decode())
            return Resp(json.dumps({"access_token": "a", "refresh_token": "r", "expires_in": 3600,
                                    "token_type": "Bearer"}).encode())

        env = oauth_pkce.exchange_code("code1", "ver", "http://127.0.0.1:9/oauth-callback",
                                       "cid", "sec", open_url=fake_open)
        self.assertEqual(captured["url"], oauth_pkce.TOKEN_URL)
        self.assertEqual(captured["body"]["grant_type"], ["authorization_code"])
        self.assertEqual(captured["body"]["code_verifier"], ["ver"])
        self.assertEqual(captured["body"]["client_secret"], ["sec"])
        self.assertEqual(captured["body"]["redirect_uri"], ["http://127.0.0.1:9/oauth-callback"])
        self.assertEqual(env["auth_method"], "consumer")
        self.assertEqual(env["token"]["refresh_token"], "r")
        self.assertTrue(env["token"]["expiry"].endswith("Z"))
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tok.json")
            oauth_pkce.store_token(path, env)
            self.assertEqual(json.load(open(path))["token"]["access_token"], "a")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_login_paste_flow(self):
        seen = {}

        def fake_open(req, timeout=30):
            seen["body"] = urllib.parse.parse_qs(req.data.decode())
            return io.BytesIO(json.dumps({"access_token": "a", "refresh_token": "r"}).encode())

        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "tok.json")
            path = oauth_pkce.login(out, pasted="http://127.0.0.1:9/oauth-callback?code=abc&state=x",
                                    client={"client_id": "cid", "client_secret": ""}, open_url=fake_open)
            self.assertEqual(path, out)
            self.assertEqual(seen["body"]["code"], ["abc"])
            self.assertTrue(os.path.exists(out))


if __name__ == "__main__":
    unittest.main()
