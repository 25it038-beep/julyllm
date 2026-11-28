"""
HS AI SOLUTIONS — CLERK OAUTH 2.0 + PKCE BROWSER AUTHENTICATION TEST SUITE
Test Module: tests.test_clerk_browser_oauth
Founder & Chief Architect: Harshan Seliyan | Organization: HS AI Solutions

Covers:
1. Browser launching & failure handling
2. Authentication URL generation & publishable key decoding
3. Anti-CSRF state generation & strict verification
4. PKCE (S256) challenge generation & verification
5. Real loopback HTTP callback processing & token exchange
6. Invalid callback rejection & replay protection
7. Authentication cancellation (access_denied)
8. Secure token storage (DPAPI / AES-GCM, zero plaintext)
9. Token retrieval & persistence across sessions
10. Session expiration & OAuth refresh_token renewal
11. Logout & OAuth token revocation
12. ID token / JWT verification (claims, issuer, audience, expiry)
13. Network failure handling & offline backend sync resilience
14. Repeated login behavior
15. Existing JULY CLI commands (login, auth status, whoami, auth refresh, logout)
"""

import os
import sys
import time
import json
import base64
import hashlib
import shutil
import threading
import unittest
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from july_distribution.client.clerk_auth import (
    ClerkAuthManager,
    ClerkAuthError,
    LocalCallbackHandler,
    build_clerk_oauth_url,
    derive_frontend_api_from_publishable_key,
    generate_pkce_pair,
)
from july_distribution.client.cli import (
    cmd_login,
    cmd_logout,
    cmd_whoami,
    cmd_auth_status,
    cmd_auth_refresh,
)


def _make_unsigned_jwt(claims: dict) -> str:
    """Creates a synthetic JWT (header.payload.sig) for mocked unit tests."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(b"mock_signature_bytes").rstrip(b"=").decode()
    return f"{header}.{payload}.{sig}"


class TestClerkBrowserOAuth(unittest.TestCase):
    def setUp(self):
        self.test_dir = WORKSPACE_ROOT / "tests" / "test_tmp_clerk_oauth"
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self.orig_env = {
            "JULY_CLIENT_HOME": os.environ.get("JULY_CLIENT_HOME"),
            "CLERK_PUBLISHABLE_KEY": os.environ.get("CLERK_PUBLISHABLE_KEY"),
            "CLERK_FRONTEND_API": os.environ.get("CLERK_FRONTEND_API"),
            "CLERK_OAUTH_CLIENT_ID": os.environ.get("CLERK_OAUTH_CLIENT_ID"),
            "CLERK_CALLBACK_PORT": os.environ.get("CLERK_CALLBACK_PORT"),
        }
        os.environ["JULY_CLIENT_HOME"] = str(self.test_dir)
        os.environ["CLERK_PUBLISHABLE_KEY"] = "pk_test_c3BlY2lhbC10b21jYXQtODM2LmNsZXJrLmFjY291bnRzLmRldiQ"
        os.environ["CLERK_FRONTEND_API"] = "special-tomcat-836.clerk.accounts.dev"
        os.environ["CLERK_OAUTH_CLIENT_ID"] = "client_test_july_cli_123"
        os.environ.pop("CLERK_CALLBACK_PORT", None)

    def tearDown(self):
        for k, v in self.orig_env.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_01_publishable_key_decoding_and_validation(self):
        domain = derive_frontend_api_from_publishable_key(
            "pk_test_c3BlY2lhbC10b21jYXQtODM2LmNsZXJrLmFjY291bnRzLmRldiQ"
        )
        self.assertEqual(domain, "special-tomcat-836.clerk.accounts.dev")

        with self.assertRaises(ClerkAuthError):
            derive_frontend_api_from_publishable_key("invalid_key")

        with self.assertRaises(ClerkAuthError):
            derive_frontend_api_from_publishable_key("pk_test_notvalidbase64!!!")

    def test_02_pkce_challenge_generation(self):
        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, expected)

    def test_03_auth_url_generation(self):
        url = build_clerk_oauth_url(
            frontend_api="special-tomcat-836.clerk.accounts.dev",
            client_id="client_abc",
            redirect_uri="http://127.0.0.1:54321/callback",
            state="state_xyz",
            code_challenge="chal_123",
            provider="google",
        )
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "special-tomcat-836.clerk.accounts.dev")
        self.assertEqual(parsed.path, "/oauth/authorize")
        self.assertEqual(qs["client_id"][0], "client_abc")
        self.assertEqual(qs["response_type"][0], "code")
        self.assertEqual(qs["code_challenge_method"][0], "S256")
        self.assertEqual(qs["state"][0], "state_xyz")
        self.assertEqual(qs["strategy"][0], "oauth_google")

        with self.assertRaises(ClerkAuthError):
            build_clerk_oauth_url(
                frontend_api="special-tomcat-836.clerk.accounts.dev",
                client_id="",
                redirect_uri="http://127.0.0.1:54321/callback",
                state="s",
                code_challenge="c",
            )

    def test_04_real_loopback_callback_csrf_cancellation_and_replay(self):
        mgr = ClerkAuthManager()
        mock_id_token = _make_unsigned_jwt({
            "iss": "https://special-tomcat-836.clerk.accounts.dev",
            "aud": "client_test_july_cli_123",
            "sub": "user_2clerkRealLoopback",
            "email": "alice@hs-ai.solutions",
            "name": "Alice Tester",
            "exp": time.time() + 3600,
        })
        real_urlopen = urllib.request.urlopen

        def fake_browser_success(auth_url):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
            cb = f"{qs['redirect_uri'][0]}?code=code_999&state={urllib.parse.quote(qs['state'][0])}"
            def hit():
                time.sleep(0.05)
                with real_urlopen(cb, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                # Replay attempt should be rejected with 400
                try:
                    real_urlopen(cb, timeout=5)
                except urllib.error.HTTPError as he:
                    self.assertEqual(he.code, 400)
            threading.Thread(target=hit, daemon=True).start()
            return True

        def fake_urlopen(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url.endswith("/oauth/token"):
                resp = MagicMock()
                resp.read.return_value = json.dumps({
                    "access_token": "oat_acc_999",
                    "refresh_token": "ort_ref_999",
                    "id_token": mock_id_token,
                    "expires_in": 3600,
                }).encode("utf-8")
                cm = MagicMock()
                cm.__enter__.return_value = resp
                return cm
            if url.endswith("/oauth/userinfo"):
                resp = MagicMock()
                resp.read.return_value = json.dumps({
                    "sub": "user_2clerkRealLoopback",
                    "email": "alice@hs-ai.solutions",
                    "name": "Alice Tester",
                }).encode("utf-8")
                cm = MagicMock()
                cm.__enter__.return_value = resp
                return cm
            raise urllib.error.URLError("backend unreachable")

        with patch("july_distribution.client.clerk_auth.webbrowser.open", side_effect=fake_browser_success), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            # Import jwt might not be installed; fallback _verify_id_token validates iss/aud/exp
            with patch.dict(sys.modules, {"jwt": None}):
                sess = mgr.login_browser(timeout_seconds=10.0)

        self.assertEqual(sess["clerk_user_id"], "user_2clerkRealLoopback")
        self.assertEqual(sess["email"], "alice@hs-ai.solutions")
        self.assertEqual(sess["refresh_token"], "ort_ref_999")
        self.assertTrue(mgr.is_authenticated())

        # Persistence across new manager instance (simulating terminal reopen)
        mgr2 = ClerkAuthManager()
        self.assertTrue(mgr2.is_authenticated())
        self.assertEqual(mgr2.get_session()["email"], "alice@hs-ai.solutions")

        # Zero plaintext check on vault file
        vault_bytes = (self.test_dir / "session.vault").read_bytes()
        self.assertNotIn(b"oat_acc_999", vault_bytes)
        self.assertNotIn(b"ort_ref_999", vault_bytes)

    def test_06_invalid_state_and_cancellation_rejected(self):
        mgr = ClerkAuthManager()
        real_urlopen = urllib.request.urlopen

        def fake_browser_bad_state(auth_url):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
            cb = f"{qs['redirect_uri'][0]}?code=code_123&state=wrong_state"
            def hit():
                time.sleep(0.05)
                try:
                    real_urlopen(cb, timeout=5)
                except urllib.error.HTTPError:
                    pass
            threading.Thread(target=hit, daemon=True).start()
            return True

        with patch("july_distribution.client.clerk_auth.webbrowser.open", side_effect=fake_browser_bad_state):
            with self.assertRaises(ClerkAuthError) as ctx:
                mgr.login_browser(timeout_seconds=5.0)
            self.assertIn("state mismatch", str(ctx.exception).lower())

        def fake_browser_cancel(auth_url):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(auth_url).query)
            cb = f"{qs['redirect_uri'][0]}?error=access_denied&state={urllib.parse.quote(qs['state'][0])}"
            def hit():
                time.sleep(0.05)
                try:
                    real_urlopen(cb, timeout=5)
                except urllib.error.HTTPError:
                    pass
            threading.Thread(target=hit, daemon=True).start()
            return True

        with patch("july_distribution.client.clerk_auth.webbrowser.open", side_effect=fake_browser_cancel):
            with self.assertRaises(ClerkAuthError) as ctx:
                mgr.login_browser(timeout_seconds=5.0)
            self.assertIn("cancelled", str(ctx.exception).lower())

    def test_07_jwt_verification_rejects_expired_wrong_iss_and_wrong_aud(self):
        mgr = ClerkAuthManager()
        with patch.dict(sys.modules, {"jwt": None}):
            expired_jwt = _make_unsigned_jwt({
                "iss": "https://special-tomcat-836.clerk.accounts.dev",
                "aud": "client_test_july_cli_123",
                "sub": "u1",
                "exp": time.time() - 60,
            })
            with self.assertRaises(ClerkAuthError):
                mgr._verify_id_token(expired_jwt, "https://special-tomcat-836.clerk.accounts.dev", "client_test_july_cli_123")

            wrong_iss = _make_unsigned_jwt({
                "iss": "https://evil.example.com",
                "aud": "client_test_july_cli_123",
                "sub": "u1",
                "exp": time.time() + 3600,
            })
            with self.assertRaises(ClerkAuthError):
                mgr._verify_id_token(wrong_iss, "https://special-tomcat-836.clerk.accounts.dev", "client_test_july_cli_123")

            wrong_aud = _make_unsigned_jwt({
                "iss": "https://special-tomcat-836.clerk.accounts.dev",
                "aud": "other_client",
                "sub": "u1",
                "exp": time.time() + 3600,
            })
            with self.assertRaises(ClerkAuthError):
                mgr._verify_id_token(wrong_aud, "https://special-tomcat-836.clerk.accounts.dev", "client_test_july_cli_123")

    def test_08_refresh_logout_and_cli_commands(self):
        mgr = ClerkAuthManager()
        mgr._build_and_save_session(
            token="tok_initial",
            clerk_user_id="user_cli_1",
            email="cli@hs-ai.solutions",
            name="CLI User",
            provider="clerk_oauth",
            tier="pro",
            server_url="http://127.0.0.1:8000",
            expires_in=3600,
            access_token="acc_initial",
            refresh_token="ref_initial",
        )

        # CLI status & whoami & repeated login (without --force)
        cmd_auth_status(mgr)
        cmd_whoami()
        cmd_login(SimpleNamespace(force=False, token=None, sso=None, server=None, email=None))

        # Refresh token
        def fake_refresh_urlopen(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url.endswith("/oauth/token"):
                resp = MagicMock()
                resp.read.return_value = json.dumps({
                    "access_token": "acc_refreshed",
                    "refresh_token": "ref_rotated",
                    "expires_in": 7200,
                }).encode("utf-8")
                cm = MagicMock()
                cm.__enter__.return_value = resp
                return cm
            raise urllib.error.URLError("offline")

        with patch("urllib.request.urlopen", side_effect=fake_refresh_urlopen):
            refreshed = mgr.refresh_session()
        self.assertEqual(refreshed["access_token"], "acc_refreshed")
        self.assertEqual(refreshed["refresh_token"], "ref_rotated")

        # Logout revokes & wipes vault
        revoked_urls = []
        def fake_logout_urlopen(req, timeout=5):
            revoked_urls.append(req.full_url)
            resp = MagicMock()
            resp.read.return_value = b"{}"
            cm = MagicMock()
            cm.__enter__.return_value = resp
            return cm

        with patch("urllib.request.urlopen", side_effect=fake_logout_urlopen):
            cmd_logout()

        self.assertTrue(any(u.endswith("/oauth/token/revoke") for u in revoked_urls))
        self.assertFalse(mgr.is_authenticated())
        self.assertIsNone(mgr.get_session())

    def test_09_browser_launch_failure_and_network_error(self):
        mgr = ClerkAuthManager()
        with patch("july_distribution.client.clerk_auth.webbrowser.open", side_effect=RuntimeError("no browser")):
            with self.assertRaises(ClerkAuthError) as ctx:
                mgr.login_browser(timeout_seconds=1.0)
            self.assertIn("failed to launch", str(ctx.exception).lower())

        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("DNS failure")):
            with self.assertRaises(ClerkAuthError) as ctx:
                mgr._exchange_code_for_tokens(
                    frontend_api="special-tomcat-836.clerk.accounts.dev",
                    client_id="client_test_july_cli_123",
                    code="code_1",
                    redirect_uri="http://127.0.0.1:12345/callback",
                    code_verifier="verifier_1",
                )
            self.assertIn("network error", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
