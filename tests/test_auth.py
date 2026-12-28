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
        self.user = SimpleNamespace(id="user-1", email="user@example.com", email_confirmed_at="2026-01-01")
        self.auth_session = SimpleNamespace(access_token="access-token-sensitive", refresh_token="refresh-token-sensitive")
        self.result = SimpleNamespace(user=self.user, session=self.auth_session)
        self.provider = MagicMock()
        self.provider.auth.sign_in_with_password.return_value = self.result
        self.provider.auth.get_user.return_value = SimpleNamespace(user=self.user)
        self.provider.auth.exchange_code_for_session.return_value = self.result
        self.provider.auth.set_session.return_value = self.result
        self.provider.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data = {
            "full_name": "사용자", "phone": None, "grade": "BRONZE",
        }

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

    def test_profile_query_uses_user_jwt_with_publishable_key(self):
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
                return httpx.Response(200, json=[{"full_name": "사용자", "phone": None, "grade": "BRONZE"}])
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
        self.assertEqual(response.status_code, 200)
        profile_request = next(request for request in requests if request.url.path.endswith("/rest/v1/profiles"))
        self.assertEqual(profile_request.headers["apikey"], "sb_publishable_test")
        self.assertEqual(profile_request.headers["authorization"], "Bearer fake-user-access")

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
