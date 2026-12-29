import json
import os
import tempfile
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from supabase import create_client as real_create_client

from app import create_app


USER = "00000000-0000-0000-0000-000000000001"
ORDER = "10000000-0000-0000-0000-000000000001"
MISSING = "10000000-0000-0000-0000-000000000099"
CSRF = "test-csrf"


class AdminOrderTests(unittest.TestCase):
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
        credentials = SimpleNamespace(access_token="fake-access", refresh_token="fake-refresh")
        self.user_client.auth.set_session.return_value = SimpleNamespace(user=user, session=credentials)
        self.profile_query = self.user_client.table.return_value.select.return_value.eq.return_value.maybe_single.return_value
        self.profile_query.execute.return_value = SimpleNamespace(data={"id": USER, "role": "admin"})
        self.user_patch = patch("app.routes.main.get_supabase_client", return_value=self.user_client)
        self.user_patch.start()
        self.addCleanup(self.user_patch.stop)

        self.orders = [{
            "id": ORDER, "order_number": "ORDER-001", "created_at": "2026-01-01T00:00:00+00:00",
            "total_amount": "19900.25", "shipping_fee": "3000", "status": "paid",
            "recipient_name": "<script>recipient</script>", "recipient_phone": "010-1234-5678",
            "shipping_address": "<b>서울</b>", "customer": {
                "email": "customer@example.com", "created_at": "2025-01-01T00:00:00+00:00",
            },
        }]
        self.items = [{
            "id": "20000000-0000-0000-0000-000000000001", "order_id": ORDER,
            "product_name": "<script>상품</script>", "color": "블랙", "size": "M",
            "quantity": 2, "price": "8450.125",
        }]
        self.calls = []
        self.conflict = False
        self.failure = False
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
        if self.failure:
            return httpx.Response(500, json={"code": "XX001", "message": "private-error-marker"})
        table = request.url.path.removeprefix("/rest/v1/")
        if table not in ("orders", "order_items"):
            raise AssertionError("Unexpected mocked request")
        source = self.orders if table == "orders" else self.items
        if request.method == "PATCH" and self.conflict:
            for row in source:
                if request.url.params.get("id") == "eq." + row["id"]:
                    row["status"] = "cancelled"
        rows = list(source)
        for field in ("id", "status", "order_id"):
            value = request.url.params.get(field)
            if value and value.startswith("eq."):
                rows = [row for row in rows if str(row.get(field)) == value[3:]]
        number = request.url.params.get("order_number")
        if number and number.startswith("ilike.%") and number.endswith("%"):
            search = number[len("ilike.%"):-1]
            rows = [row for row in rows if search.lower() in row["order_number"].lower()]
        if request.method == "PATCH":
            values = json.loads(request.content)
            for row in rows:
                row.update(values)
            return httpx.Response(200, json=[{"id": row["id"], "status": row["status"]} for row in rows])
        rows.sort(key=lambda row: (row.get("created_at", ""), row["id"]), reverse=table == "orders")
        count = len(rows)
        offset = int(request.url.params.get("offset", "0"))
        limit = int(request.url.params.get("limit", "1000"))
        rows = deepcopy(rows[offset:offset + limit])
        selected = request.url.params.get("select", "")
        if table == "orders":
            for row in rows:
                if selected == "id,status":
                    for field in list(row):
                        if field not in ("id", "status"):
                            del row[field]
                elif "recipient_name" not in selected:
                    for field in ("recipient_name", "recipient_phone", "shipping_address", "shipping_fee"):
                        row.pop(field, None)
                    if row["customer"]:
                        row["customer"].pop("created_at", None)
        content_range = f"{offset}-{offset + len(rows) - 1}/{count}" if rows else f"*/{count}"
        return httpx.Response(200, headers={"Content-Range": content_range}, json=rows)

    def form(self, expected="paid", target="preparing"):
        return {"csrf_token": CSRF, "expected_status": expected, "next_status": target}

    def test_auth_csrf_and_revocation_before_privileged_access(self):
        self.assertEqual(self.client.get("/admin/orders").location, "/auth/login")
        self.assertEqual(self.client.get(f"/admin/orders/{ORDER}").location, "/auth/login")
        self.assertEqual(self.client.post(f"/admin/orders/{ORDER}/status").location, "/auth/login")
        self.assertEqual(self.calls, [])
        self.login()
        self.profile_query.execute.return_value.data["role"] = "customer"
        self.assertEqual(self.client.get("/admin/orders").status_code, 403)
        self.assertEqual(self.client.post(f"/admin/orders/{ORDER}/status", data=self.form()).status_code, 403)
        self.assertEqual(self.calls, [])
        self.profile_query.execute.return_value.data["role"] = "admin"
        self.assertEqual(self.client.post(f"/admin/orders/{ORDER}/status", data={"expected_status": "paid", "next_status": "preparing"}).status_code, 400)
        self.assertEqual(self.calls, [])

    def test_listing_pagination_search_and_privacy(self):
        self.login()
        for i in range(2, 27):
            row = deepcopy(self.orders[0])
            row.update(id=f"10000000-0000-0000-0000-{i:012d}", order_number=f"ORDER-{i:03d}",
                       created_at=f"2026-01-{i:02d}T00:00:00+00:00")
            self.orders.append(row)
        page = self.client.get("/admin/orders?q=ORDER&status=paid")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertLess(html.index("ORDER-026"), html.index("ORDER-025"))
        self.assertIn("customer@example.com", html)
        self.assertIn("19,900.25원", html)
        self.assertNotIn("010-1234-5678", html)
        self.assertNotIn("recipient", html)
        self.assertIn("page=2", html)
        self.assertIn("q=ORDER", html)
        self.assertIn("status=paid", html)
        query = self.calls[-1]
        self.assertNotIn("recipient_name", query.url.params["select"])
        self.assertNotIn("shipping_address", query.url.params["select"])
        self.assertNotIn("created_at)", query.url.params["select"])
        self.assertEqual(query.url.params["order_number"], "ilike.%ORDER%")
        self.assertEqual(query.url.params["status"], "eq.paid")
        self.assertEqual(query.headers["apikey"], "sb_secret_fake")
        second = self.client.get("/admin/orders?q=ORDER&status=paid&page=2").get_data(as_text=True)
        self.assertIn("ORDER-001", second)
        self.assertNotIn("ORDER-026", second)
        self.assertEqual(self.calls[-1].url.params["offset"], "20")
        self.assertEqual(self.client.get("/admin/orders?status=unknown").status_code, 400)
        self.assertEqual(self.client.get("/admin/orders?page=0").status_code, 400)
        self.client.get("/admin/orders?q=A%25_%2A")
        self.assertEqual(self.calls[-1].url.params["order_number"], "ilike.%A\\%\\_\\%%")

    def test_all_statuses_share_customer_badges_and_only_next_steps_have_buttons(self):
        self.login()
        statuses = {
            "pending": ("결제대기", "secondary"), "paid": ("결제완료", "primary"),
            "preparing": ("상품준비중", "primary"), "shipped": ("배송중", "info"),
            "delivered": ("배송완료", "success"), "refund_requested": ("환불신청됨", "warning"),
            "refunded": ("환불완료", "warning"), "cancelled": ("주문취소", "secondary"),
        }
        for status, (label, color) in statuses.items():
            with self.subTest(status=status):
                self.orders[0]["status"] = status
                html = self.client.get(f"/admin/orders?status={status}").get_data(as_text=True)
                self.assertIn(f'class="badge text-bg-{color}">{label}</span>', html)
                self.assertEqual("data-status-form" in html, status in ("paid", "preparing", "shipped"))

    def test_detail_escapes_personal_data_and_uses_historical_items(self):
        self.login()
        result = self.client.get(f"/admin/orders/{ORDER}")
        self.assertEqual(result.status_code, 200)
        html = result.get_data(as_text=True)
        self.assertIn("&lt;script&gt;recipient&lt;/script&gt;", html)
        self.assertIn("&lt;script&gt;상품&lt;/script&gt;", html)
        self.assertIn("&lt;b&gt;서울&lt;/b&gt;", html)
        self.assertIn("010-1234-5678", html)
        self.assertIn("2025.01.01 09:00", html)
        self.assertIn("8,450.125원", html)
        self.assertIn("결제완료", html)
        self.assertIn("다음 단계로", html)
        self.assertEqual(self.client.get(f"/admin/orders/{MISSING}").status_code, 404)
        self.assertEqual(self.client.get("/admin/orders/not-a-uuid").status_code, 404)
        self.orders[0]["customer"] = None
        self.assertEqual(self.client.get(f"/admin/orders/{ORDER}").status_code, 200)

    def test_transition_validation_concurrency_and_duplicate_submission(self):
        self.login()
        path = f"/admin/orders/{ORDER}/status"
        for expected, target in (("paid", "shipped"), ("preparing", "paid"),
                                 ("pending", "paid"), ("delivered", "refunded"),
                                 ("paid", ""), ("", "preparing")):
            with self.subTest(expected=expected, target=target):
                self.assertEqual(self.client.post(path, data=self.form(expected, target)).status_code, 400)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.client.post(f"/admin/orders/{MISSING}/status", data=self.form()).status_code, 404)
        for expected, target in (("paid", "preparing"), ("preparing", "shipped"), ("shipped", "delivered")):
            with self.subTest(expected=expected, target=target):
                response = self.client.post(path, data=self.form(expected, target))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["status"], target)
                update = self.calls[-1]
                self.assertEqual(update.method, "PATCH")
                self.assertEqual(update.url.params["id"], "eq." + ORDER)
                self.assertEqual(update.url.params["status"], "eq." + expected)
                self.assertEqual(update.url.params["select"], "id,status")
                self.assertEqual(json.loads(update.content), {"status": target})
                previous = len([call for call in self.calls if call.method == "PATCH"])
                self.assertEqual(self.client.post(path, data=self.form(expected, target)).status_code, 409)
                self.assertEqual(len([call for call in self.calls if call.method == "PATCH"]), previous)
        self.assertEqual(self.orders[0]["status"], "delivered")
        self.orders[0]["status"] = "paid"
        self.conflict = True
        response = self.client.post(path, data=self.form())
        self.assertEqual(response.status_code, 409)
        self.assertIn("새로고침", response.json["error"])
        self.assertEqual(self.orders[0]["status"], "cancelled")

    def test_database_failure_is_safe(self):
        self.login()
        self.failure = True
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            page = self.client.get("/admin/orders")
            detail = self.client.get(f"/admin/orders/{ORDER}")
            update = self.client.post(f"/admin/orders/{ORDER}/status", data=self.form())
        self.assertEqual([page.status_code, detail.status_code, update.status_code], [503, 503, 503])
        self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.assertNotIn("private-error-marker", update.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
