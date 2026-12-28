import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from supabase_auth.errors import AuthApiError

from app import create_app


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config.update(
            TESTING=True,
            SECRET_KEY="test-secret",
            SUPABASE_URL="https://example.supabase.co",
            SUPABASE_PUBLISHABLE_KEY="sb_publishable_test",
        )
        self.client = self.app.test_client()

    def form_token(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))
        self.assertIsNotNone(match)
        return match.group(1)

    @patch("app.supabase.create_client")
    def test_login_and_logout(self, create_client):
        create_client.return_value.auth.sign_in_with_password.return_value = SimpleNamespace(
            user=SimpleNamespace(id="user-1", email="user@example.com"), session=object()
        )
        token = self.form_token("/auth/login")
        response = self.client.post("/auth/login", data={
            "csrf_token": token, "email": "user@example.com", "password": "password123"
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(create_client.call_args.args[1], "sb_publishable_test")
        with self.client.session_transaction() as stored:
            self.assertEqual(stored["user"]["id"], "user-1")
            self.assertNotIn("access_token", stored)
        with patch("app.routes.main.get_supabase_client") as catalog_client:
            query = catalog_client.return_value.table.return_value.select.return_value
            query.eq.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value.data = []
            home = self.client.get("/")
        self.assertIn("user@example.com", home.get_data(as_text=True))
        self.assertEqual(self.client.post("/auth/logout").status_code, 400)
        with self.client.session_transaction() as stored:
            logout_token = stored["csrf_token"]
        self.assertEqual(self.client.post("/auth/logout", data={"csrf_token": logout_token}).status_code, 302)
        with self.client.session_transaction() as stored:
            self.assertNotIn("user", stored)

    @patch("app.supabase.create_client")
    def test_signup_requires_confirmation_or_login(self, create_client):
        token = self.form_token("/auth/signup")
        response = self.client.post("/auth/signup", data={
            "csrf_token": token, "email": "new@example.com", "password": "password123"
        })
        create_client.return_value.auth.sign_up.assert_called_once_with({
            "email": "new@example.com", "password": "password123"
        })
        self.assertIn("이메일 확인", response.get_data(as_text=True))
        with self.client.session_transaction() as stored:
            self.assertNotIn("user", stored)

    @patch("app.supabase.create_client")
    def test_invalid_login_and_csrf(self, create_client):
        token = self.form_token("/auth/login")
        self.assertEqual(self.client.post("/auth/login", data={"csrf_token": "wrong"}).status_code, 400)
        self.assertEqual(self.client.post("/auth/login", data={"csrf_token": "잘못된토큰"}).status_code, 400)
        create_client.assert_not_called()
        create_client.return_value.auth.sign_in_with_password.side_effect = AuthApiError("bad login", 400, None)
        response = self.client.post("/auth/login", data={
            "csrf_token": token, "email": "user@example.com", "password": "wrong"
        })
        self.assertIn("로그인하지 못했습니다", response.get_data(as_text=True))
        with self.client.session_transaction() as stored:
            self.assertNotIn("user", stored)

    def test_missing_configuration_is_reported(self):
        self.app.secret_key = None
        self.assertEqual(self.client.get("/auth/login").status_code, 503)
        self.app.secret_key = "test-secret"
        self.app.config["SUPABASE_URL"] = ""
        token = self.form_token("/auth/login")
        response = self.client.post("/auth/login", data={
            "csrf_token": token, "email": "user@example.com", "password": "password123"
        })
        self.assertEqual(response.status_code, 503)

    @patch("app.routes.auth.get_supabase_client")
    def test_auth_error_does_not_log_exception_details(self, get_client):
        token = self.form_token("/auth/login")
        get_client.side_effect = httpx.ConnectError("private-error-marker")
        with self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.client.post("/auth/login", data={
                "csrf_token": token, "email": "user@example.com", "password": "password123"
            })
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.assertNotIn("private-error-marker", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
