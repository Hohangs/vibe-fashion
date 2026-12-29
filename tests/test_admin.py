import os
import re
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from postgrest.exceptions import APIError
from supabase import create_client as real_create_client
from supabase_auth.errors import AuthApiError

from app import create_app


USER = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
CSRF = "test-csrf"


class AdminTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-secret", "SITE_URL": "http://localhost:5000",
            "SESSION_COOKIE_SECURE": False, "SESSION_DATABASE_PATH": os.path.join(temporary.name, "sessions.sqlite3"),
            "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_fake",
            "SUPABASE_SECRET_KEY": "sb_secret_fake",
        })
        self.app.add_url_rule("/admin/future", "future_admin_get", lambda: "ok", methods=["GET"])
        self.app.add_url_rule("/admin/future", "future_admin_post", lambda: "saved", methods=["POST"])
        self.client = self.app.test_client()
        self.provider = MagicMock()
        user = SimpleNamespace(id=USER, email_confirmed_at="2026-01-01")
        auth_session = SimpleNamespace(access_token="fake-access", refresh_token="fake-refresh")
        self.provider.auth.set_session.return_value = SimpleNamespace(user=user, session=auth_session)
        self.query = self.provider.table.return_value.select.return_value.eq.return_value.maybe_single.return_value
        self.query.execute.return_value = SimpleNamespace(data={"id": USER, "role": "admin"})
        self.user_patch = patch("app.routes.main.get_supabase_client", return_value=self.provider)
        self.user_patch.start()
        self.addCleanup(self.user_patch.stop)

    def login(self, **fields):
        with self.client.session_transaction() as state:
            state["user"] = {"id": USER, "email": "fake@example.com", **fields}
            state["credentials"] = {"access_token": "fake-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = CSRF

    def admin_requests(self):
        routes = [rule for rule in self.app.url_map.iter_rules()
                  if rule.rule == "/admin" or rule.rule.startswith("/admin/")]
        self.assertTrue({
            "/admin", "/admin/", "/admin/products", "/admin/products/<product_id>",
            "/admin/products/<product_id>/toggle", "/admin/orders",
            "/admin/orders/<order_id>", "/admin/orders/<order_id>/status",
            "/admin/refunds", "/admin/refunds/<refund_id>/approve",
            "/admin/refunds/<refund_id>/reject",
        }.issubset({rule.rule for rule in routes}))
        return sorted({
            (method, re.sub(r"<[^>]+>", USER, rule.rule))
            for rule in routes for method in rule.methods | {"POST", "PUT", "PATCH", "DELETE"}
        })

    def test_every_admin_path_and_method_blocks_unauthorized_users_before_privileged_access(self):
        requests = self.admin_requests()
        with patch("app.routes.admin_products.get_server_supabase_client") as products, \
             patch("app.routes.admin_orders.get_server_supabase_client") as orders, \
             patch("app.routes.admin_refunds.get_server_supabase_client") as refunds:
            for method, path in requests:
                with self.subTest(state="anonymous", method=method, path=path):
                    self.assertEqual(self.client.open(path, method=method).location, "/auth/login")
            self.provider.auth.set_session.assert_not_called()
            self.login(role="admin", user_id=OTHER)
            for state in ("customer", "revoked"):
                if state == "revoked":
                    self.query.execute.return_value.data["role"] = "admin"
                    self.assertEqual(self.client.get("/admin").status_code, 200)
                self.query.execute.return_value.data["role"] = "customer"
                for method, path in requests:
                    with self.subTest(state=state, method=method, path=path):
                        response = self.client.open(
                            path, method=method, query_string={"role": "admin", "user_id": OTHER},
                            data={"csrf_token": CSRF, "role": "admin"},
                        )
                        self.assertEqual(response.status_code, 403)
            self.assertEqual(self.query.execute.call_count, len(requests) * 2 + 1)
            products.assert_not_called()
            orders.assert_not_called()
            refunds.assert_not_called()

    def test_every_admin_mutation_rejects_missing_or_invalid_csrf_before_privileged_access(self):
        self.login()
        with patch("app.routes.admin_products.get_server_supabase_client") as products, \
             patch("app.routes.admin_orders.get_server_supabase_client") as orders, \
             patch("app.routes.admin_refunds.get_server_supabase_client") as refunds:
            for method, path in self.admin_requests():
                if method in ("GET", "HEAD", "OPTIONS"):
                    continue
                for token in ("", "wrong"):
                    with self.subTest(method=method, path=path, token=token):
                        response = self.client.open(path, method=method, data={"csrf_token": token})
                        self.assertEqual(response.status_code, 400)
            products.assert_not_called()
            orders.assert_not_called()
            refunds.assert_not_called()

    def test_anonymous_redirects_before_any_profile_or_privileged_access(self):
        with patch("app.supabase.get_server_supabase_client") as server:
            for method, path in (("get", "/admin"), ("get", "/admin/future"),
                                 ("post", "/admin/future"), ("get", "/admin/missing")):
                with self.subTest(method=method, path=path):
                    response = getattr(self.client, method)(path)
                    self.assertEqual(response.location, "/auth/login")
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.provider.auth.set_session.assert_not_called()
            self.provider.table.assert_not_called()
            server.assert_not_called()

    def test_customer_missing_profile_and_client_supplied_role_are_forbidden(self):
        self.login(role="admin", user_id=OTHER)
        for profile in ({"id": USER, "role": "customer"}, None, {"id": USER, "role": None}):
            with self.subTest(profile=profile):
                self.query.execute.return_value = SimpleNamespace(data=profile)
                response = self.client.get(f"/admin?role=admin&user_id={OTHER}&email=admin@example.com")
                self.assertEqual(response.status_code, 403)
                self.assertIn("관리자만", response.get_data(as_text=True))
                self.assertEqual(self.client.post("/admin/future", data={"role": "admin"}).status_code, 403)
        self.provider.table.assert_called_with("profiles")
        self.provider.table.return_value.select.assert_called_with("id,role")
        self.provider.table.return_value.select.return_value.eq.assert_called_with("id", USER)

    def test_admin_is_checked_every_request_and_revocation_is_immediate(self):
        self.login()
        with patch("app.supabase.get_server_supabase_client") as server:
            response = self.client.get("/admin")
            self.assertEqual(response.status_code, 200)
            self.assertIn("관리자 대시보드 준비 중", response.get_data(as_text=True))
            self.assertNotIn("sb_secret_fake", response.get_data(as_text=True))
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(self.client.get("/admin/").status_code, 200)
            self.assertEqual(self.client.get("/admin/future").status_code, 200)
            self.query.execute.return_value.data["role"] = "customer"
            self.assertEqual(self.client.get("/admin").status_code, 403)
            self.assertEqual(self.client.get("/admin/future").status_code, 403)
            self.assertEqual(self.query.execute.call_count, 5)
            self.provider.auth.set_session.assert_called_with("fake-access", "fake-refresh")
            server.assert_not_called()

    def test_all_future_admin_paths_require_csrf_for_changes(self):
        self.login()
        self.assertEqual(self.client.get("/admin/future").status_code, 200)
        self.assertEqual(self.client.post("/admin/future").status_code, 400)
        self.assertEqual(self.client.post("/admin/future", data={"csrf_token": "wrong"}).status_code, 400)
        self.assertEqual(self.client.post("/admin/future", data={"csrf_token": CSRF}).get_data(as_text=True), "saved")
        self.query.execute.return_value.data["role"] = "customer"
        self.assertEqual(self.client.post("/admin/future", data={"csrf_token": CSRF}).status_code, 403)

    def test_database_failures_invalid_profile_and_mismatched_identity_fail_closed(self):
        self.login()
        for failure in (httpx.ConnectError("private-error-marker"),
                        APIError({"code": "XX001", "message": "private-error-marker"})):
            with self.subTest(failure=type(failure).__name__):
                self.query.execute.side_effect = failure
                with self.assertLogs(self.app.logger, level="WARNING") as logs:
                    response = self.client.get("/admin")
                self.assertEqual(response.status_code, 503)
                self.assertIn("권한을 확인하지 못했습니다", response.get_data(as_text=True))
                self.assertNotIn("private-error-marker", response.get_data(as_text=True))
                self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.query.execute.side_effect = None
        self.query.execute.return_value = SimpleNamespace(data={"id": OTHER, "role": "admin"})
        with self.assertLogs(self.app.logger, level="WARNING"):
            self.assertEqual(self.client.get("/admin").status_code, 503)
        self.query.execute.reset_mock()
        self.provider.auth.set_session.return_value.user.id = OTHER
        with self.assertLogs(self.app.logger, level="WARNING"):
            self.assertEqual(self.client.get("/admin").status_code, 503)
        self.query.execute.assert_not_called()

    def test_expired_login_is_cleared(self):
        self.login()
        self.provider.auth.set_session.side_effect = AuthApiError("expired", 401, "bad_jwt")
        response = self.client.get("/admin")
        self.assertEqual(response.location, "/auth/login")
        with self.client.session_transaction() as state:
            self.assertNotIn("credentials", state)
            self.assertNotIn("user", state)

    def test_installed_sdk_queries_only_own_role_with_user_jwt(self):
        requests = []
        profiles_data = [{"id": USER, "role": "admin"}]
        user = {
            "id": USER, "aud": "authenticated", "app_metadata": {"role": "customer"},
            "user_metadata": {"role": "admin"}, "created_at": "2026-01-01T00:00:00Z",
            "email_confirmed_at": "2026-01-01T00:00:00Z", "email": "fake@example.com",
        }

        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/auth/v1/user"):
                return httpx.Response(200, json=user)
            if request.url.path.endswith("/rest/v1/profiles"):
                return httpx.Response(200, json=profiles_data)
            if request.url.path.endswith(("/rest/v1/products", "/rest/v1/orders", "/rest/v1/refunds")):
                return httpx.Response(200, headers={"Content-Range": "*/0"}, json=[])
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        self.login()
        self.user_patch.stop()
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}):
            response = self.client.get("/admin")
            home = self.client.get("/")
            mypage = self.client.get("/mypage")
            profiles_data.clear()
            missing = self.client.get("/admin")
            profiles_data.append({"id": USER, "role": "customer"})
            revoked = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/admin">관리자 페이지</a>', home.get_data(as_text=True))
        self.assertIn('href="/admin">관리자 페이지</a>', mypage.get_data(as_text=True))
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(revoked.status_code, 403)
        profiles = [request for request in requests if request.url.path.endswith("/rest/v1/profiles")]
        self.assertEqual(len(profiles), 5)
        for request in profiles:
            self.assertEqual(request.url.params["id"], "eq." + USER)
            self.assertIn(request.url.params["select"], ("id,role", "id,email,full_name,phone,grade,role"))
            self.assertEqual(request.headers["apikey"], "sb_publishable_fake")
            self.assertEqual(request.headers["authorization"], "Bearer fake-access")
        self.assertTrue(all(request.headers["apikey"] == "sb_publishable_fake" for request in requests))


if __name__ == "__main__":
    unittest.main()
