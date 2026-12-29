import logging
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from supabase import create_client as real_create_client
from supabase_auth.errors import AuthApiError, AuthWeakPasswordError
from supabase_auth.helpers import generate_pkce_challenge

from app import create_app
from app.routes.auth import _verifier_key
from app.session_store import SensitiveQueryFilter


class AuthTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = os.path.join(temporary.name, "sessions.sqlite3")
        self.config = {
            "TESTING": True,
            "SECRET_KEY": "test-secret-with-sufficient-length",
            "SITE_URL": "http://localhost:5000/",
            "SESSION_COOKIE_SECURE": False,
            "SESSION_DATABASE_PATH": self.database,
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
        }
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.user = SimpleNamespace(
            id="user-1", email="user@example.com", email_confirmed_at="2026-01-01",
            identities=[SimpleNamespace(provider="email")],
        )
        self.auth_session = SimpleNamespace(access_token="access-token-sensitive", refresh_token="refresh-token-sensitive")
        self.result = SimpleNamespace(user=self.user, session=self.auth_session)
        self.provider = MagicMock()
        self.provider.auth.sign_in_with_password.return_value = self.result
        self.provider.auth.get_user.return_value = SimpleNamespace(user=self.user)
        self.provider.auth.exchange_code_for_session.return_value = self.result
        self.provider.auth.set_session.return_value = self.result
        self.provider.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data = {
            "id": self.user.id, "email": self.user.email, "full_name": "사용자", "phone": None,
            "grade": "BRONZE", "role": "customer",
        }
        history = self.provider.table.return_value.select.return_value.eq.return_value.order.return_value.order.return_value.range.return_value.execute.return_value
        history.data = []
        history.count = 0

    def token(self, client, path):
        response = client.get(path)
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))
        self.assertIsNotNone(match)
        return match.group(1)

    def login(self, client=None):
        client = client or self.client
        token = self.token(client, "/auth/login")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            return client.post("/auth/login", data={
                "csrf_token": token, "email": self.user.email, "password": "password1!",
            })

    def test_login_logout_and_protected_mypage(self):
        token = self.token(self.client, "/auth/login")
        previous_cookie = self.client.get_cookie("session").value
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/login", data={
                "csrf_token": token, "email": self.user.email, "password": "password1!",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/mypage")
        self.assertNotEqual(previous_cookie, self.client.get_cookie("session").value)
        replay = self.app.test_client()
        replay.set_cookie("session", previous_cookie)
        self.assertEqual(replay.get("/mypage").location, "/auth/login")
        with self.client.session_transaction() as state:
            self.assertEqual(state["user"]["id"], "user-1")
            token = state["csrf_token"] if "csrf_token" in state else None
        self.assertIsNone(token)
        cookie = self.client.get_cookie("session")
        self.assertNotIn("access-token-sensitive", cookie.value)
        self.assertNotIn("refresh-token-sensitive", cookie.value)
        with open(self.database, "rb") as file:
            raw = file.read()
        self.assertNotIn(b"access-token-sensitive", raw)
        self.assertNotIn(b"refresh-token-sensitive", raw)
        self.assertNotIn(cookie.value.encode(), raw)
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            page = self.client.get("/mypage")
        self.assertEqual(page.status_code, 200)
        self.assertIn("user@example.com", page.get_data(as_text=True))
        query = self.provider.table.return_value.select.return_value.eq.return_value.maybe_single.return_value
        query.execute.return_value = None
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            page = self.client.get("/mypage")
        self.assertIn("프로필 정보가 없습니다", page.get_data(as_text=True))
        self.provider.auth.set_session.assert_called_with("access-token-sensitive", "refresh-token-sensitive")
        self.assertEqual(self.client.post("/auth/logout").status_code, 400)
        with self.client.session_transaction() as state:
            token = state["csrf_token"]
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            result = self.client.post("/auth/logout", data={"csrf_token": token})
        self.assertEqual(result.status_code, 302)
        self.provider.auth.sign_out.assert_called_with({"scope": "local"})
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")
        self.assertEqual(self.login().location, "/mypage")

    def test_unconfirmed_and_invalid_login_are_not_authenticated(self):
        token = self.token(self.client, "/auth/login")
        self.assertEqual(self.client.post("/auth/login", data={"csrf_token": "wrong"}).status_code, 400)
        self.assertEqual(self.client.post("/auth/login", data={"csrf_token": "잘못된토큰"}).status_code, 400)
        self.provider.auth.sign_in_with_password.side_effect = AuthApiError("not confirmed", 400, "email_not_confirmed")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/login", data={
                "csrf_token": token, "email": self.user.email, "password": "wrong",
            })
        self.assertIn("이메일 인증", response.get_data(as_text=True))
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")
        self.provider.auth.sign_in_with_password.side_effect = AuthApiError("private detail", 400, "invalid_credentials")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/login", data={
                "csrf_token": token, "email": self.user.email, "password": "wrong",
            })
        self.assertIn("이메일 또는 비밀번호를 확인", response.get_data(as_text=True))
        self.assertNotIn("private detail", response.get_data(as_text=True))
        unconfirmed = SimpleNamespace(id="user-1", email=self.user.email, email_confirmed_at=None)
        self.provider.auth.sign_in_with_password.side_effect = None
        self.provider.auth.sign_in_with_password.return_value = SimpleNamespace(user=unconfirmed, session=self.auth_session)
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/login", data={
                "csrf_token": token, "email": self.user.email, "password": "password1!",
            })
        self.assertIn("이메일 인증", response.get_data(as_text=True))
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")

    def test_signup_validation_and_email_confirmation(self):
        token = self.token(self.client, "/auth/signup")
        with patch("app.routes.auth.get_supabase_client") as factory:
            for password, confirm in [("password", "password"), ("password1", "password1"), ("password1!", "different")]:
                result = self.client.post("/auth/signup", data={
                    "csrf_token": token, "email": self.user.email, "password": password, "password_confirm": confirm,
                })
                self.assertEqual(result.status_code, 200)
            factory.assert_not_called()
        with patch("app.routes.auth.get_supabase_client") as factory:
            response = self.client.post("/auth/signup", data={
                "csrf_token": token, "email": "same1!@example.com",
                "password": "same1!@example.com", "password_confirm": "same1!@example.com",
            })
            self.assertIn("이메일과 달라야", response.get_data(as_text=True))
            factory.assert_not_called()

        def create(storage=None):
            self.provider.auth.sign_up.side_effect = lambda credentials: storage.set_item(_verifier_key, "signup-verifier")
            return self.provider

        with patch("app.routes.auth.get_supabase_client", side_effect=create):
            response = self.client.post("/auth/signup", data={
                "csrf_token": token, "email": self.user.email,
                "password": "password1!", "password_confirm": "password1!",
            })
        self.assertEqual(response.location, "/auth/signup-complete")
        args = self.provider.auth.sign_up.call_args.args[0]
        self.assertEqual(args["options"]["email_redirect_to"], "http://localhost:5000/auth/confirm")
        with self.client.session_transaction() as state:
            flow_id = state["pending_signup"]
        with self.app.app_context():
            flow = self.app.session_interface.get_flow(flow_id, "signup")
        self.assertEqual(flow["verifier"], "signup-verifier")
        with open(self.database, "rb") as file:
            self.assertNotIn(b"signup-verifier", file.read())

        def exchange(storage=None):
            self.assertEqual(storage.get_item(_verifier_key), "signup-verifier")
            return self.provider

        with patch("app.routes.auth.get_supabase_client", side_effect=exchange):
            confirmation = self.client.get("/auth/confirm?code=private-auth-code")
        self.assertEqual(confirmation.location, "/mypage")
        with self.client.session_transaction() as state:
            self.assertNotIn("password_login_user_id", state)
        self.assertNotIn("private-auth-code", confirmation.location)
        self.provider.auth.exchange_code_for_session.assert_called_with({"auth_code": "private-auth-code"})
        with self.app.app_context():
            self.assertIsNone(self.app.session_interface.get_flow(flow_id, "signup"))
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.client.get("/auth/confirm?code=private-auth-code")
            factory.assert_not_called()

    def test_installed_sdk_signup_and_exchange_offline(self):
        requests = []
        user = {
            "id": "00000000-0000-0000-0000-000000000001",
            "aud": "authenticated",
            "app_metadata": {},
            "user_metadata": {},
            "created_at": "2026-01-01T00:00:00Z",
            "email_confirmed_at": "2026-01-01T00:00:00Z",
            "email": "user@example.com",
        }

        def handler(request):
            body = json.loads(request.content) if request.content else {}
            requests.append((request.url.path, dict(request.url.params), body))
            if request.url.path.endswith("/signup"):
                return httpx.Response(200, json=user)
            if request.url.path.endswith("/token"):
                return httpx.Response(200, json={
                    "user": user, "access_token": "fake-access", "refresh_token": "fake-refresh",
                    "expires_in": 3600, "expires_at": int(time.time()) + 3600, "token_type": "bearer",
                })
            if request.url.path.endswith("/user"):
                return httpx.Response(200, json=user)
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        token = self.token(self.client, "/auth/signup")
        with patch("app.supabase.create_client", side_effect=create):
            response = self.client.post("/auth/signup", data={
                "csrf_token": token, "email": self.user.email,
                "password": "password1!", "password_confirm": "password1!",
            })
            self.assertEqual(response.location, "/auth/signup-complete")
            with self.client.session_transaction() as state:
                flow_id = state["pending_signup"]
            with self.app.app_context():
                verifier = self.app.session_interface.get_flow(flow_id, "signup")["verifier"]
            self.assertEqual(requests[0][1]["redirect_to"], "http://localhost:5000/auth/confirm")
            self.assertEqual(requests[0][2]["code_challenge"], generate_pkce_challenge(verifier))
            self.assertEqual(requests[0][2]["code_challenge_method"], "s256")
            response = self.client.get("/auth/confirm?code=test-code")
        self.assertEqual(response.location, "/mypage")
        self.assertEqual(requests[1][1]["grant_type"], "pkce")
        self.assertEqual(requests[1][2], {"auth_code": "test-code", "code_verifier": verifier})

    def test_existing_account_and_password_reset_use_generic_messages(self):
        token = self.token(self.client, "/auth/signup")
        self.provider.auth.sign_up.side_effect = AuthApiError("account exists", 400, "user_already_exists")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/signup", data={
                "csrf_token": token, "email": self.user.email,
                "password": "password1!", "password_confirm": "password1!",
            })
        self.assertEqual(response.location, "/auth/signup-complete")
        token = self.token(self.client, "/auth/forgot-password")
        self.provider.auth.reset_password_for_email.side_effect = AuthApiError("account missing", 400, "user_not_found")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/forgot-password", data={"csrf_token": token, "email": self.user.email})
        self.assertIn("계정이 있다면", response.get_data(as_text=True))
        self.assertNotIn("account missing", response.get_data(as_text=True))

    def test_provider_password_policy_failure_is_not_reported_as_success(self):
        token = self.token(self.client, "/auth/signup")
        self.provider.auth.sign_up.side_effect = AuthWeakPasswordError("private policy", 422, ["weak"])
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/signup", data={
                "csrf_token": token, "email": self.user.email,
                "password": "password1!", "password_confirm": "password1!",
            })
        self.assertEqual(response.status_code, 400)
        self.assertIn("가입 정책", response.get_data(as_text=True))
        self.assertNotIn("private policy", response.get_data(as_text=True))

    def test_oauth_providers_and_one_time_pkce(self):
        for endpoint, provider in [("microsoft", "azure"), ("kakao", "kakao")]:
            browser = self.app.test_client()
            response = browser.get("/auth/" + endpoint)
            self.assertEqual(response.status_code, 302)
            target = urlsplit(response.location)
            params = parse_qs(target.query)
            self.assertEqual(params["provider"], [provider])
            self.assertEqual(params["redirect_to"], ["http://localhost:5000/auth/callback"])
            self.assertEqual(params["code_challenge_method"], ["s256"])
            if provider == "azure":
                self.assertEqual(params["scopes"], ["email"])
            with browser.session_transaction() as state:
                flow_id = state["pending_oauth"]
            with self.app.app_context():
                flow = self.app.session_interface.get_flow(flow_id, "oauth")
            self.assertTrue(flow["verifier"])
            with open(self.database, "rb") as file:
                self.assertNotIn(flow["verifier"].encode(), file.read())

            def exchange(storage=None):
                self.assertEqual(storage.get_item(_verifier_key), flow["verifier"])
                return self.provider

            with patch("app.routes.auth.get_supabase_client", side_effect=exchange):
                callback = browser.get("/auth/callback?code=one-time-code")
            self.assertEqual(callback.location, "/mypage")
            with browser.session_transaction() as state:
                self.assertNotIn("password_login_user_id", state)
            with self.app.app_context():
                self.assertIsNone(self.app.session_interface.get_flow(flow_id, "oauth"))
            with patch("app.routes.auth.get_supabase_client") as factory:
                self.assertEqual(browser.get("/auth/callback?code=one-time-code").location, "/auth/login")
                factory.assert_not_called()

    def test_invalid_or_expired_oauth_does_not_exchange(self):
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.assertEqual(self.client.get("/auth/callback?code=bad").location, "/auth/login")
            factory.assert_not_called()
        self.client.get("/auth/kakao")
        with closing(sqlite3.connect(self.database)) as db:
            with db:
                db.execute("UPDATE auth_flows SET expires=0")
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.assertEqual(self.client.get("/auth/callback?code=expired").location, "/auth/login")
            factory.assert_not_called()
        self.client.get("/auth/kakao")
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.assertEqual(self.client.get("/auth/callback?error=access_denied").location, "/auth/login")
            factory.assert_not_called()
        self.client.get("/auth/kakao")
        self.provider.auth.exchange_code_for_session.side_effect = AuthApiError("sensitive provider error", 400, "bad_code_verifier")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.get("/auth/callback?code=invalid")
        self.assertEqual(response.location, "/auth/login")
        self.assertNotIn("sensitive", response.location)
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.client.get("/auth/callback?code=invalid")
            factory.assert_not_called()

    def test_password_recovery_is_single_use(self):
        token = self.token(self.client, "/auth/forgot-password")

        def start(storage=None):
            self.provider.auth.reset_password_for_email.side_effect = (
                lambda email, options: storage.set_item(_verifier_key, "recovery-verifier/PASSWORD_RECOVERY")
            )
            return self.provider

        with patch("app.routes.auth.get_supabase_client", side_effect=start):
            response = self.client.post("/auth/forgot-password", data={"csrf_token": token, "email": self.user.email})
        self.assertIn("계정이 있다면", response.get_data(as_text=True))
        self.provider.auth.reset_password_for_email.assert_called_with(
            self.user.email, {"redirect_to": "http://localhost:5000/auth/reset-password"}
        )

        def exchange(storage=None):
            self.assertEqual(storage.get_item(_verifier_key), "recovery-verifier/PASSWORD_RECOVERY")
            return self.provider

        with patch("app.routes.auth.get_supabase_client", side_effect=exchange):
            redirect_response = self.client.get("/auth/reset-password?code=recovery-code")
        self.assertEqual(redirect_response.location, "/auth/reset-password")
        token = self.token(self.client, "/auth/reset-password")
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = self.client.post("/auth/reset-password", data={
                "csrf_token": token, "password": "newpass1!", "password_confirm": "newpass1!",
            })
        self.assertEqual(response.location, "/auth/login")
        self.provider.auth.update_user.assert_called_once_with({"password": "newpass1!"})
        self.assertEqual(self.client.get("/auth/reset-password").location, "/auth/login")
        self.provider.auth.update_user.assert_called_once()

    def test_installed_sdk_recovery_and_update_offline(self):
        requests = []
        user = {
            "id": "00000000-0000-0000-0000-000000000001",
            "aud": "authenticated", "app_metadata": {}, "user_metadata": {},
            "created_at": "2026-01-01T00:00:00Z",
            "email_confirmed_at": "2026-01-01T00:00:00Z", "email": self.user.email,
        }

        def handler(request):
            body = json.loads(request.content) if request.content else {}
            requests.append((request.method, request.url.path, dict(request.url.params), body))
            if request.url.path.endswith("/recover"):
                return httpx.Response(200, json={})
            if request.url.path.endswith("/token"):
                return httpx.Response(200, json={
                    "user": user, "access_token": "fake-access", "refresh_token": "fake-refresh",
                    "expires_in": 3600, "expires_at": int(time.time()) + 3600, "token_type": "bearer",
                })
            if request.url.path.endswith("/user"):
                return httpx.Response(200, json=user)
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        token = self.token(self.client, "/auth/forgot-password")
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}), \
             patch("supabase_auth._sync.gotrue_client.SyncGoTrueClient.sign_out") as sign_out:
            response = self.client.post("/auth/forgot-password", data={"csrf_token": token, "email": self.user.email})
            self.assertEqual(response.status_code, 200)
            with self.client.session_transaction() as state:
                flow_id = state["pending_recovery"]
            with self.app.app_context():
                verifier = self.app.session_interface.get_flow(flow_id, "recovery")["verifier"].split("/")[0]
            self.assertEqual(requests[0][2]["redirect_to"], "http://localhost:5000/auth/reset-password")
            self.assertEqual(requests[0][3]["code_challenge"], generate_pkce_challenge(verifier))
            response = self.client.get("/auth/reset-password?code=recovery-code")
            self.assertEqual(response.location, "/auth/reset-password")
            self.assertEqual(requests[1][3], {"auth_code": "recovery-code", "code_verifier": verifier})
            token = self.token(self.client, "/auth/reset-password")
            response = self.client.post("/auth/reset-password", data={
                "csrf_token": token, "password": "newpass1!", "password_confirm": "newpass1!",
            })
        self.assertEqual(response.location, "/auth/login")
        self.assertTrue(any(method == "PUT" and path.endswith("/user") and body.get("password") == "newpass1!"
                            for method, path, _, body in requests))
        sign_out.assert_called_once_with({"scope": "local"})

    def test_expired_recovery_cannot_change_password(self):
        with self.app.app_context():
            flow = self.app.session_interface.create_flow("reset", {
                "id": "user-1", "email": self.user.email,
                "access_token": "temporary", "refresh_token": "temporary",
            })
        with self.client.session_transaction() as state:
            state["recovery_flow"] = flow
        with closing(sqlite3.connect(self.database)) as db:
            with db:
                db.execute("UPDATE auth_flows SET expires=0")
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.assertEqual(self.client.get("/auth/reset-password").location, "/auth/login")
            factory.assert_not_called()

    def test_pkce_callback_on_other_worker(self):
        self.client.get("/auth/kakao")
        cookie = self.client.get_cookie("session")
        second_app = create_app(self.config)
        worker = second_app.test_client()
        worker.set_cookie("session", cookie.value)
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            response = worker.get("/auth/callback?code=worker-code")
        self.assertEqual(response.location, "/mypage")
        self.provider.auth.exchange_code_for_session.assert_called_with({"auth_code": "worker-code"})

    def test_pkce_callback_in_separate_process(self):
        self.client.get("/auth/kakao")
        cookie = self.client.get_cookie("session").value
        worker_code = """
import json, socket, sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from app import create_app
data = json.load(sys.stdin)
app = create_app(data['config'])
client = app.test_client()
client.set_cookie('session', data['cookie'])
user = SimpleNamespace(id='user-1', email='user@example.com', email_confirmed_at='2026-01-01')
provider = MagicMock()
provider.auth.exchange_code_for_session.return_value = SimpleNamespace(
    user=user, session=SimpleNamespace(access_token='fake-access', refresh_token='fake-refresh'))
provider.auth.get_user.return_value = SimpleNamespace(user=user)
with patch.object(socket.socket, 'connect', side_effect=AssertionError('Network forbidden')), \\
     patch('app.routes.auth.get_supabase_client', return_value=provider):
    response = client.get('/auth/callback?code=worker-code')
assert response.location == '/mypage'
print('ok')
"""
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [sys.executable, "-c", worker_code],
            input=json.dumps({"config": self.config, "cookie": cookie}),
            text=True, capture_output=True, timeout=20, env=environment,
        )
        self.assertEqual(result.returncode, 0, "다른 프로세스에서 PKCE 콜백을 처리하지 못했습니다.")
        self.assertEqual(result.stdout.strip(), "ok")
        with patch("app.routes.auth.get_supabase_client") as factory:
            self.assertEqual(self.client.get("/auth/callback?code=worker-code").location, "/auth/login")
            factory.assert_not_called()

    def test_logout_clears_session_when_provider_unavailable(self):
        self.login()
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            self.client.get("/mypage")
        with self.client.session_transaction() as state:
            token = state["csrf_token"]
        with patch("app.routes.auth.get_supabase_client", side_effect=httpx.ConnectError("private-error-marker")):
            result = self.client.post("/auth/logout", data={"csrf_token": token})
        self.assertEqual(result.location, "/")
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")

    def test_logout_revokes_protected_part_five_routes_and_old_cookie(self):
        self.assertEqual(self.login().location, "/mypage")
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
        old_cookie = self.client.get_cookie("session").value
        with patch("app.routes.auth.get_supabase_client", return_value=self.provider):
            self.assertEqual(self.client.post("/auth/logout", data={"csrf_token": token}).location, "/")
        replay = self.app.test_client()
        replay.set_cookie("session", old_cookie)
        order_id = "40000000-0000-0000-0000-000000000001"
        for browser in (self.client, replay):
            for method, path in (
                ("get", "/mypage"), ("get", "/cart"), ("get", "/order/checkout"),
                ("get", f"/order/complete/{order_id}"), ("post", "/cart/add"),
                ("post", "/order/create"), ("post", f"/order/{order_id}/refund"),
            ):
                with self.subTest(method=method, path=path, replay=browser is replay):
                    self.assertEqual(getattr(browser, method)(path).location, "/auth/login")

    def test_two_users_and_two_app_instances_are_isolated(self):
        browser_one = self.client
        browser_two = self.app.test_client()
        self.assertEqual(self.login(browser_one).location, "/mypage")
        self.assertEqual(browser_two.get("/mypage").location, "/auth/login")
        cookie = browser_one.get_cookie("session")
        user_two = SimpleNamespace(id="user-2", email="second@example.com", email_confirmed_at="2026-01-01")
        result_two = SimpleNamespace(user=user_two, session=SimpleNamespace(access_token="access-two", refresh_token="refresh-two"))
        self.provider.auth.sign_in_with_password.return_value = result_two
        self.provider.auth.get_user.return_value = SimpleNamespace(user=user_two)
        self.assertEqual(self.login(browser_two).location, "/mypage")
        with browser_one.session_transaction() as one, browser_two.session_transaction() as two:
            self.assertEqual(one["user"]["id"], "user-1")
            self.assertEqual(two["user"]["id"], "user-2")
            self.assertNotEqual(one["credentials"]["access_token"], two["credentials"]["access_token"])
        second_app = create_app(self.config)
        second_browser = second_app.test_client()
        second_browser.set_cookie("session", cookie.value)
        self.provider.auth.set_session.return_value = self.result
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            self.assertEqual(second_browser.get("/mypage").status_code, 200)
        with browser_two.session_transaction() as two:
            self.assertEqual(two["user"]["id"], "user-2")

    def test_mypage_tabs_null_profile_and_home_link(self):
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")
        self.assertEqual(self.login().location, "/mypage")
        profile = self.provider.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data
        profile["full_name"] = None
        self.provider.table.return_value.select.return_value.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value.data = []
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            page = self.client.get("/mypage")
            home = self.client.get("/")
        html = page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("user@example.com", html)
        self.assertEqual(html.count(">미등록</dd>"), 2)
        self.assertIn("BRONZE", html)
        self.assertIn("아직 주문 내역이 없습니다", html)
        self.assertIn("아직 환불 내역이 없습니다", html)
        self.assertEqual(html.count('role="tab"'), 3)
        self.assertNotIn('name="email"', html)
        self.assertNotIn('name="grade"', html)
        self.assertIn('href="/mypage">마이페이지</a>', home.get_data(as_text=True))
        self.provider.table.return_value.select.assert_any_call("id,email,full_name,phone,grade,role")
        self.provider.table.return_value.select.return_value.eq.assert_any_call("id", "user-1")

    def test_mypage_profile_missing_and_lookup_error_are_distinct(self):
        self.login()
        query = self.provider.table.return_value.select.return_value.eq.return_value.maybe_single.return_value
        query.execute.return_value = None
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            missing = self.client.get("/mypage")
            self.assertEqual(missing.status_code, 200)
            self.assertIn("프로필 정보가 없습니다", missing.get_data(as_text=True))
            query.execute.side_effect = httpx.ConnectError("private-error-marker")
            with self.assertLogs(self.app.logger, level="WARNING") as logs:
                error = self.client.get("/mypage")
        html = error.get_data(as_text=True)
        self.assertEqual(error.status_code, 503)
        self.assertIn("프로필 정보를 불러오지 못했습니다", html)
        self.assertNotIn("프로필 정보가 없습니다", html)
        self.assertNotIn("private-error-marker", html)
        self.assertNotIn("private-error-marker", " ".join(logs.output))

    def test_mypage_update_requires_csrf_and_valid_fields(self):
        self.login()
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
            self.assertEqual(self.client.post("/mypage", data={"full_name": "사용자", "phone": "01012345678"}).status_code, 400)
            for values in (
                {"full_name": "이름만"},
                {"full_name": "가" * 101, "phone": "01012345678"},
                {"full_name": "이름\n오류", "phone": "01012345678"},
                {"full_name": "사용자", "phone": "전화번호"},
                {"full_name": "사용자", "phone": "1" * 31},
            ):
                with self.subTest(values=values):
                    response = self.client.post("/mypage", data={"csrf_token": token, **values})
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("입력", response.get_data(as_text=True))
        self.provider.table.return_value.update.assert_not_called()

    def test_mypage_rejects_mismatched_authenticated_user(self):
        self.login()
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
            other_user = SimpleNamespace(id="user-2", email="other@example.com", email_confirmed_at="2026-01-01")
            self.provider.auth.set_session.return_value = SimpleNamespace(user=other_user, session=self.auth_session)
            response = self.client.post("/mypage", data={
                "csrf_token": token, "full_name": "사용자", "phone": "01012345678",
            })
        self.assertEqual(response.status_code, 503)
        self.provider.table.return_value.update.assert_not_called()

    def test_mypage_update_only_allowed_fields_persists_and_can_clear(self):
        self.login()
        table = self.provider.table.return_value
        profile = table.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data

        def update(fields):
            profile.update(fields)
            table.update.return_value.eq.return_value.execute.return_value.data = [{"id": "user-1", **profile}]
            return table.update.return_value

        table.update.side_effect = update
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
            saved = self.client.post("/mypage", data={
                "csrf_token": token, "full_name": " 홍길동 ", "phone": " 010-1234-5678 ",
                "id": "user-2", "email": "other@example.com", "grade": "VIP", "role": "admin",
            })
            self.assertEqual(saved.location, "/mypage")
            page = self.client.get("/mypage")
            self.assertIn("내 정보가 저장되었습니다", page.get_data(as_text=True))
            refreshed = self.client.get("/mypage").get_data(as_text=True)
            self.assertIn("홍길동", refreshed)
            self.assertIn("010-1234-5678", refreshed)
            self.assertIn("user@example.com", refreshed)
            self.assertIn("BRONZE", refreshed)
            self.assertNotIn("other@example.com", refreshed)
            cleared = self.client.post("/mypage", data={"csrf_token": token, "full_name": "", "phone": ""})
            self.assertEqual(cleared.location, "/mypage")
            self.assertEqual(self.client.get("/mypage").get_data(as_text=True).count(">미등록</dd>"), 2)
        table.update.assert_any_call({"full_name": "홍길동", "phone": "010-1234-5678"})
        table.update.assert_any_call({"full_name": None, "phone": None})
        table.update.return_value.eq.assert_called_with("id", "user-1")

    def test_mypage_update_no_rows_and_api_errors_do_not_report_success(self):
        self.login()
        table = self.provider.table.return_value
        query = table.update.return_value.eq.return_value
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
            data = {"csrf_token": token, "full_name": "사용자", "phone": "01012345678"}
            for result in ([], [{"id": "user-2"}]):
                with self.subTest(result=result):
                    query.execute.return_value.data = result
                    response = self.client.post("/mypage", data=data)
                    self.assertEqual(response.status_code, 409)
                    self.assertIn("프로필을 수정하지 못했습니다", response.get_data(as_text=True))
                    self.assertNotIn("내 정보가 저장되었습니다", response.get_data(as_text=True))
            query.execute.side_effect = httpx.ConnectError("private-error-marker")
            with self.assertLogs(self.app.logger, level="WARNING") as logs:
                response = self.client.post("/mypage", data=data)
            self.assertEqual(response.status_code, 503)
            self.assertIn("프로필을 저장하지 못했습니다", response.get_data(as_text=True))
            self.assertNotIn("private-error-marker", response.get_data(as_text=True))
            self.assertNotIn("private-error-marker", " ".join(logs.output))

    def test_password_change_hidden_and_forbidden_for_social_sessions(self):
        self.login()
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
            for provider in ("azure", "kakao", None):
                with self.subTest(provider=provider):
                    self.user.identities = [SimpleNamespace(provider=provider)] if provider else None
                    page = self.client.get("/mypage")
                    self.assertNotIn('name="current_password"', page.get_data(as_text=True))
                    response = self.client.post("/mypage/change-password", data={
                        "csrf_token": token, "current_password": "current1!",
                        "new_password": "changed1!", "new_password_confirm": "changed1!",
                    })
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.user.identities = [SimpleNamespace(provider="email"), SimpleNamespace(provider="azure")]
            with self.client.session_transaction() as state:
                state.pop("password_login_user_id")
            page = self.client.get("/mypage")
            self.assertNotIn('name="current_password"', page.get_data(as_text=True))
            self.assertEqual(self.client.post("/mypage/change-password", data={"csrf_token": token}).status_code, 403)
        self.provider.auth.update_user.assert_not_called()
        self.assertEqual(self.app.test_client().post("/mypage/change-password").location, "/auth/login")

    def test_password_change_validation_and_csrf(self):
        self.login()
        self.user.email = "same1!@example.com"
        with patch("app.routes.main.get_supabase_client", return_value=self.provider) as factory:
            page = self.client.get("/mypage")
            self.assertIn('name="current_password"', page.get_data(as_text=True))
            token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
            self.assertEqual(self.client.post("/mypage/change-password").status_code, 400)
            cases = [
                ("", "newpass1!", "newpass1!", "현재 비밀번호를 입력"),
                ("current1!", "current1!", "current1!", "현재 비밀번호와 달라야"),
                ("current1!", "short", "short", "8자 이상"),
                ("current1!", "newpass1!", "different1!", "비밀번호 확인이 일치"),
                ("current1!", "same1!@example.com", "same1!@example.com", "이메일과 달라야"),
            ]
            for current, new, confirm, message in cases:
                with self.subTest(message=message):
                    factory.reset_mock()
                    response = self.client.post("/mypage/change-password", data={
                        "csrf_token": token, "current_password": current,
                        "new_password": new, "new_password_confirm": confirm,
                    })
                    self.assertEqual(response.location, "/mypage")
                    self.assertEqual(factory.call_count, 1)
                    with self.client.session_transaction() as state:
                        self.assertIn(message, state["_flashes"][-1][1])
        self.provider.auth.update_user.assert_not_called()

    def test_password_change_reauthenticates_separately_and_preserves_identity(self):
        self.login()
        self.provider.auth.sign_in_with_password.reset_mock()
        other_client = MagicMock()
        fresh_session = SimpleNamespace(access_token="fresh-access", refresh_token="fresh-refresh")
        other_client.auth.sign_in_with_password.return_value = SimpleNamespace(user=self.user, session=fresh_session)
        other_client.auth.get_user.return_value = SimpleNamespace(user=self.user)
        other_client.auth.update_user.return_value = SimpleNamespace(user=self.user)
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
        with patch("app.routes.main.get_supabase_client", side_effect=[self.provider, other_client]):
            response = self.client.post("/mypage/change-password", data={
                "csrf_token": token, "current_password": "current1!",
                "new_password": "changed1!", "new_password_confirm": "changed1!",
                "email": "other@example.com",
            })
        self.assertEqual(response.location, "/mypage")
        other_client.auth.sign_in_with_password.assert_called_once_with({"email": self.user.email, "password": "current1!"})
        other_client.auth.get_user.assert_called_once_with("fresh-access")
        other_client.auth.update_user.assert_called_once_with({"password": "changed1!"})
        self.provider.auth.sign_in_with_password.assert_not_called()
        self.provider.auth.update_user.assert_not_called()
        with self.client.session_transaction() as state:
            self.assertEqual(state["user"]["id"], "user-1")
            self.assertEqual(state["credentials"]["access_token"], "fresh-access")
            self.assertIn("비밀번호가 변경되었습니다.", state["_flashes"][-1][1])
            self.assertNotIn("current1!", str(dict(state)))
            self.assertNotIn("changed1!", str(dict(state)))
        self.assertNotIn("fresh-access", self.client.get_cookie("session").value)

    def test_password_change_failures_leave_original_session_unchanged(self):
        self.login()
        with patch("app.routes.main.get_supabase_client", return_value=self.provider):
            token = self.token(self.client, "/mypage")
        data = {"csrf_token": token, "current_password": "current1!", "new_password": "changed1!", "new_password_confirm": "changed1!"}
        other = SimpleNamespace(id="user-2", email=self.user.email, email_confirmed_at="2026-01-01")
        for scenario in ("wrong", "different_user", "update_error", "ambiguous_response"):
            with self.subTest(scenario=scenario):
                client = MagicMock()
                authenticated = other if scenario == "different_user" else self.user
                client.auth.sign_in_with_password.return_value = SimpleNamespace(
                    user=authenticated, session=SimpleNamespace(access_token="fresh-access", refresh_token="fresh-refresh"),
                )
                client.auth.get_user.return_value = SimpleNamespace(user=authenticated)
                client.auth.update_user.return_value = SimpleNamespace(user=None if scenario == "ambiguous_response" else self.user)
                if scenario == "wrong":
                    client.auth.sign_in_with_password.side_effect = AuthApiError("private-error-marker", 400, "invalid_credentials")
                if scenario == "update_error":
                    client.auth.update_user.side_effect = httpx.ReadTimeout("private-error-marker")
                with patch("app.routes.main.get_supabase_client", side_effect=[self.provider, client]):
                    if scenario == "wrong":
                        response = self.client.post("/mypage/change-password", data=data)
                    else:
                        with self.assertLogs(self.app.logger, level="WARNING") as logs:
                            response = self.client.post("/mypage/change-password", data=data)
                        self.assertNotIn("private-error-marker", " ".join(logs.output))
                        self.assertNotIn("current1!", " ".join(logs.output))
                        self.assertNotIn("changed1!", " ".join(logs.output))
                        self.assertNotIn("fresh-access", " ".join(logs.output))
                self.assertEqual(response.location, "/mypage")
                if scenario in ("wrong", "different_user"):
                    client.auth.update_user.assert_not_called()
                with self.client.session_transaction() as state:
                    self.assertEqual(state["user"]["id"], "user-1")
                    self.assertEqual(state["credentials"]["access_token"], "access-token-sensitive")
                    message = state["_flashes"][-1][1]
                    self.assertNotIn("private-error-marker", message)
                    self.assertNotIn("변경되었습니다", message)

    def test_password_change_sdk_uses_separate_authenticated_session(self):
        requests = []
        user_id = "00000000-0000-0000-0000-000000000001"
        user = {
            "id": user_id, "aud": "authenticated", "app_metadata": {}, "user_metadata": {},
            "created_at": "2026-01-01T00:00:00Z", "email_confirmed_at": "2026-01-01T00:00:00Z",
            "email": self.user.email,
            "identities": [{"id": user_id, "identity_id": user_id, "user_id": user_id, "identity_data": {},
                            "provider": "email", "created_at": "2026-01-01T00:00:00Z"}],
        }

        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/auth/v1/user"):
                return httpx.Response(200, json=user)
            if request.url.path.endswith("/auth/v1/token"):
                return httpx.Response(200, json={
                    "access_token": "fake-reauth-access", "refresh_token": "fake-reauth-refresh",
                    "expires_in": 3600, "token_type": "bearer", "user": user,
                })
            if request.url.path.endswith("/rest/v1/profiles"):
                return httpx.Response(200, json=[{"id": user_id, "email": self.user.email,
                                                 "full_name": None, "phone": None, "grade": "BRONZE"}])
            if request.url.path.endswith(("/rest/v1/orders", "/rest/v1/refunds")):
                return httpx.Response(200, headers={"Content-Range": "*/0"}, json=[])
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        with self.client.session_transaction() as state:
            state["user"] = {"id": user_id, "email": self.user.email}
            state["credentials"] = {"access_token": "fake-original-access", "refresh_token": "fake-original-refresh"}
            state["password_login_user_id"] = user_id
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}):
            token = self.token(self.client, "/mypage")
            response = self.client.post("/mypage/change-password", data={
                "csrf_token": token, "current_password": "current1!",
                "new_password": "changed1!", "new_password_confirm": "changed1!",
            })
        self.assertEqual(response.location, "/mypage")
        update = next(request for request in requests if request.method == "PUT" and request.url.path.endswith("/auth/v1/user"))
        self.assertEqual(update.headers["authorization"], "Bearer fake-reauth-access")
        self.assertEqual(json.loads(update.content), {"password": "changed1!"})

    def test_profile_query_and_update_use_user_jwt_with_publishable_key(self):
        requests = []
        user = {
            "id": "00000000-0000-0000-0000-000000000001",
            "aud": "authenticated", "app_metadata": {}, "user_metadata": {},
            "created_at": "2026-01-01T00:00:00Z",
            "email_confirmed_at": "2026-01-01T00:00:00Z", "email": self.user.email,
        }

        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/auth/v1/user"):
                return httpx.Response(200, json=user)
            if request.url.path.endswith("/rest/v1/profiles"):
                return httpx.Response(200, json=[{
                    "id": user["id"], "email": self.user.email,
                    "full_name": "사용자", "phone": None, "grade": "BRONZE",
                }])
            if request.url.path.endswith(("/rest/v1/orders", "/rest/v1/refunds")):
                return httpx.Response(200, headers={"Content-Range": "*/0"}, json=[])
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        with self.client.session_transaction() as state:
            state["user"] = {"id": user["id"], "email": user["email"]}
            state["credentials"] = {"access_token": "fake-user-access", "refresh_token": "fake-refresh"}
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}):
            response = self.client.get("/mypage")
            token = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True)).group(1)
            update = self.client.post("/mypage", data={
                "csrf_token": token, "full_name": "홍길동", "phone": "010-1234-5678",
                "id": "other-user", "grade": "VIP",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(update.location, "/mypage")
        profile_requests = [request for request in requests if request.url.path.endswith("/rest/v1/profiles")]
        self.assertEqual([request.method for request in profile_requests], ["GET", "PATCH"])
        for request in profile_requests:
            self.assertEqual(request.headers["apikey"], "sb_publishable_test")
            self.assertEqual(request.headers["authorization"], "Bearer fake-user-access")
            self.assertEqual(request.url.params["id"], "eq." + user["id"])
        self.assertEqual(json.loads(profile_requests[1].content), {"full_name": "홍길동", "phone": "010-1234-5678"})
        self.assertIn("return=representation", profile_requests[1].headers["prefer"])

    def test_flow_consumption_is_atomic(self):
        with self.app.app_context():
            flow_id = self.app.session_interface.create_flow("reset", {"value": "one-time"})

        def consume():
            with self.app.app_context():
                return self.app.session_interface.get_flow(flow_id, "reset", consume=True)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: consume(), range(2)))
        self.assertEqual(sum(value is not None for value in results), 1)

    def test_expired_session_cannot_access_mypage(self):
        self.login()
        with closing(sqlite3.connect(self.database)) as db:
            with db:
                db.execute("UPDATE web_sessions SET expires=0 WHERE revoked=0")
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")

    def test_missing_configuration_and_safe_error_log(self):
        self.app.secret_key = None
        self.assertEqual(self.client.get("/auth/login").status_code, 503)
        self.app.secret_key = self.config["SECRET_KEY"]
        token = self.token(self.client, "/auth/login")
        with patch("app.routes.auth.get_supabase_client", side_effect=httpx.ConnectError("private-error-marker")):
            with self.assertLogs(self.app.logger, level="WARNING") as logs:
                response = self.client.post("/auth/login", data={
                    "csrf_token": token, "email": self.user.email, "password": "password1!",
                })
        self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.assertNotIn("private-error-marker", response.get_data(as_text=True))

    def test_access_log_filter_removes_query(self):
        record = logging.LogRecord("werkzeug", logging.INFO, "", 1, '"GET /auth/callback?code=sensitive HTTP/1.1" 302', (), None)
        SensitiveQueryFilter().filter(record)
        self.assertNotIn("sensitive", record.getMessage())
        record = logging.LogRecord("werkzeug", logging.INFO, "", 1, '"POST /mypage/change-password?token=sensitive HTTP/1.1" 302', (), None)
        SensitiveQueryFilter().filter(record)
        self.assertNotIn("sensitive", record.getMessage())

    def test_secure_cookie_configuration(self):
        config = dict(self.config, SITE_URL="https://example.com/", SESSION_COOKIE_SECURE="True")
        secure_app = create_app(config)
        response = secure_app.test_client().get("/auth/login")
        cookie = response.headers["Set-Cookie"]
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertEqual(secure_app.config["SITE_URL"], "https://example.com")
        with self.assertRaises(ValueError):
            create_app(dict(config, SESSION_COOKIE_SECURE="False"))
        with self.assertRaises(ValueError):
            create_app(dict(config, SESSION_COOKIE_SECURE="invalid"))


if __name__ == "__main__":
    unittest.main()
