import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from supabase import create_client as real_create_client

from app import create_app


USER = "00000000-0000-0000-0000-000000000001"
PRODUCT = "10000000-0000-0000-0000-000000000001"
OTHER_PRODUCT = "10000000-0000-0000-0000-000000000002"
CSRF = "test-csrf"


class AdminProductTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-secret", "SITE_URL": "http://localhost:5000",
            "SESSION_COOKIE_SECURE": False, "SESSION_DATABASE_PATH": os.path.join(temporary.name, "sessions.sqlite3"),
            "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_fake",
            "SUPABASE_SECRET_KEY": "sb_secret_fake",
        })
        self.client = self.app.test_client()
        self.user_client = MagicMock()
        user = SimpleNamespace(id=USER, email_confirmed_at="2026-01-01")
        user_session = SimpleNamespace(access_token="fake-access", refresh_token="fake-refresh")
        self.user_client.auth.set_session.return_value = SimpleNamespace(user=user, session=user_session)
        self.profile_query = self.user_client.table.return_value.select.return_value.eq.return_value.maybe_single.return_value
        self.profile_query.execute.return_value = SimpleNamespace(data={"id": USER, "role": "admin"})
        self.user_patch = patch("app.routes.main.get_supabase_client", return_value=self.user_client)
        self.user_patch.start()
        self.addCleanup(self.user_patch.stop)

        self.tables = {
            "categories": [{"id": 1, "name": "상의"}, {"id": 2, "name": "하의"}],
            "products": [
                {"id": PRODUCT, "category_id": 1, "name": "가디건", "description": "설명",
                 "price": "49999", "sale_price": "0", "thumbnail_url": "https://example.com/image.jpg",
                 "is_active": True, "is_featured": True, "created_at": "2026-01-01"},
                {"id": OTHER_PRODUCT, "category_id": 2, "name": "바지", "description": None,
                 "price": "50000", "sale_price": None, "thumbnail_url": None,
                 "is_active": False, "is_featured": False, "created_at": "2026-01-02"},
            ],
            "product_options": [
                {"id": "20000000-0000-0000-0000-000000000001", "product_id": PRODUCT, "stock": 2},
                {"id": "20000000-0000-0000-0000-000000000002", "product_id": PRODUCT, "stock": 3},
            ],
        }
        self.calls = []
        self.rpc_failure = False
        self.list_failure = False
        self.http = httpx.Client(transport=httpx.MockTransport(self.handle_request))
        self.addCleanup(self.http.close)

        def create(url, key, options):
            options.httpx_client = self.http
            return real_create_client(url, key, options)

        self.server_patch = patch("app.supabase.create_client", side_effect=create)
        self.server_patch.start()
        self.addCleanup(self.server_patch.stop)

    def login(self):
        with self.client.session_transaction() as state:
            state["user"] = {"id": USER}
            state["credentials"] = {"access_token": "fake-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = CSRF

    def handle_request(self, request):
        self.calls.append(request)
        table = request.url.path.removeprefix("/rest/v1/")
        if table == "rpc/save_admin_product":
            if self.rpc_failure:
                return httpx.Response(500, json={"code": "XX001", "message": "private-error-marker"})
            return httpx.Response(200, json={"id": json.loads(request.content)["p_product_id"]})
        if table not in self.tables:
            raise AssertionError("Unexpected mocked request")
        if self.list_failure:
            return httpx.Response(500, json={"code": "XX001", "message": "private-error-marker"})
        rows = list(self.tables[table])
        for field in ("id", "is_active"):
            value = request.url.params.get(field)
            if value and value.startswith("eq."):
                expected = value[3:]
                rows = [row for row in rows if str(row.get(field)).lower() == expected.lower()]
        if request.method == "PATCH":
            values = json.loads(request.content)
            for row in rows:
                row.update(values)
            return httpx.Response(200, json=rows)
        count = len(rows)
        offset = int(request.url.params.get("offset", "0"))
        limit = int(request.url.params.get("limit", "1000"))
        rows = rows[offset:offset + limit]
        content_range = f"{offset}-{offset + len(rows) - 1}/{count}" if rows else f"*/{count}"
        return httpx.Response(200, headers={"Content-Range": content_range}, json=rows)

    def form(self, **changes):
        result = {
            "csrf_token": CSRF, "name": "신상품", "category_id": "1", "description": "설명",
            "price": "19900", "sale_price": "", "image_url": "https://example.com/new.jpg",
            "is_featured": "true",
        }
        result.update(changes)
        return result

    def test_permissions_and_csrf_precede_privileged_client(self):
        self.assertEqual(self.client.get("/admin/products").location, "/auth/login")
        self.assertEqual(self.client.post("/admin/products").location, "/auth/login")
        self.assertEqual(self.calls, [])
        self.login()
        self.profile_query.execute.return_value.data["role"] = "customer"
        self.assertEqual(self.client.get("/admin/products").status_code, 403)
        self.assertEqual(self.client.post("/admin/products", data=self.form()).status_code, 403)
        self.assertEqual(self.calls, [])
        self.profile_query.execute.return_value.data["role"] = "admin"
        self.assertEqual(self.client.post("/admin/products", data=self.form(csrf_token="wrong")).status_code, 400)
        self.assertEqual(self.client.patch(f"/admin/products/{PRODUCT}", data=self.form(csrf_token="wrong")).status_code, 400)
        self.assertEqual(self.client.post(f"/admin/products/{PRODUCT}/toggle", data={"is_active": "true"}).status_code, 400)
        self.assertEqual(self.calls, [])

    def test_listing_filters_sort_zero_price_and_missing_options(self):
        self.login()
        response = self.client.get("/admin/products?sort=price_asc")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertLess(html.index("가디건"), html.index("바지"))
        self.assertIn("0원", html)
        self.assertIn("50,000원", html)
        self.assertIn("5개", html)
        self.assertIn("옵션 없음 · 구매 불가", html)
        self.assertIn("비활성", html)
        self.assertNotIn("sb_secret_fake", html)
        self.assertTrue(all(call.headers["apikey"] == "sb_secret_fake" for call in self.calls))
        html = self.client.get("/admin/products?status=inactive&q=하의").get_data(as_text=True)
        self.assertIn("바지", html)
        self.assertNotIn("가디건", html)
        html = self.client.get("/admin/products?sort=stock_asc").get_data(as_text=True)
        self.assertLess(html.index("바지"), html.index("가디건"))
        self.assertEqual(self.client.get("/admin/products?sort=bad").status_code, 400)
        self.tables["products"][0]["price"] = "19900.25"
        self.tables["products"][0]["sale_price"] = None
        self.assertIn("19,900.25원", self.client.get("/admin/products").get_data(as_text=True))

    def test_create_and_update_validate_and_send_only_allowed_fields(self):
        self.login()
        for sale in ("", "0", "19900"):
            with self.subTest(sale=sale):
                result = self.client.post("/admin/products", data=self.form(sale_price=sale, is_active="false", role="admin"))
                self.assertEqual(result.status_code, 201)
                payload = json.loads(self.calls[-1].content)
                self.assertEqual(payload["p_sale_price"], sale or None)
                self.assertNotIn("p_is_active", payload)
                self.assertNotIn("p_role", payload)
                self.assertTrue(payload["p_create"])
                self.assertTrue(payload["p_is_featured"])
        result = self.client.patch(f"/admin/products/{PRODUCT}", data=self.form(image_url="", sale_price="0"))
        self.assertEqual(result.status_code, 200)
        payload = json.loads(self.calls[-1].content)
        self.assertEqual(payload["p_product_id"], PRODUCT)
        self.assertFalse(payload["p_create"])
        self.assertIsNone(payload["p_thumbnail_url"])
        self.assertEqual(payload["p_sale_price"], "0")
        for change in (
            {"price": "0"}, {"price": "-1"}, {"price": "NaN"}, {"price": "1e100"},
            {"sale_price": "-1"}, {"sale_price": "19901"}, {"sale_price": "NaN"},
            {"name": " "}, {"category_id": "x"}, {"category_id": "999"},
            {"image_url": "javascript:alert(1)"}, {"is_featured": "admin"},
        ):
            with self.subTest(change=change):
                previous = len([call for call in self.calls if "/rpc/" in call.url.path])
                self.assertEqual(self.client.post("/admin/products", data=self.form(**change)).status_code, 400)
                self.assertEqual(len([call for call in self.calls if "/rpc/" in call.url.path]), previous)
        self.assertEqual(self.client.patch("/admin/products/not-a-uuid", data=self.form()).status_code, 404)

    def test_inventory_listing_fetches_all_pages(self):
        self.login()
        self.tables["product_options"] = [
            {"id": f"20000000-0000-0000-0000-{number:012d}", "product_id": PRODUCT, "stock": 1}
            for number in range(1001)
        ]
        result = self.client.get("/admin/products")
        self.assertEqual(result.status_code, 200)
        self.assertIn("1001개", result.get_data(as_text=True))
        requests = [call for call in self.calls if call.url.path.endswith("/product_options")]
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].url.params["offset"], "1000")

    def test_rpc_and_listing_failures_do_not_report_success_or_leak_details(self):
        self.login()
        self.rpc_failure = True
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            response = self.client.post("/admin/products", data=self.form())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-error-marker", response.get_data(as_text=True))
        self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.list_failure = True
        with self.assertLogs(self.app.logger, level="WARNING"):
            self.assertEqual(self.client.get("/admin/products").status_code, 503)

    def test_toggle_only_expected_state_and_rejects_stale_request(self):
        self.login()
        path = f"/admin/products/{PRODUCT}/toggle"
        result = self.client.post(path, data={"csrf_token": CSRF, "is_active": "true"})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json["is_active"])
        self.assertFalse(self.tables["products"][0]["is_active"])
        patch_request = self.calls[-1]
        self.assertEqual(patch_request.url.params["id"], "eq." + PRODUCT)
        self.assertEqual(patch_request.url.params["is_active"], "eq.true")
        self.assertEqual(self.client.post(path, data={"csrf_token": CSRF, "is_active": "true"}).status_code, 409)
        self.assertEqual(self.client.post(path, data={"csrf_token": CSRF, "is_active": "false"}).status_code, 200)
        self.assertTrue(self.tables["products"][0]["is_active"])
        self.assertEqual(self.client.post(path, data={"csrf_token": CSRF, "is_active": "yes"}).status_code, 400)
        self.assertEqual(self.client.post("/admin/products/nope/toggle", data={"csrf_token": CSRF, "is_active": "true"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
