import json
import os
import tempfile
import time
import unittest
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from postgrest.exceptions import APIError
from supabase import create_client as real_create_client

from app import create_app
from app.refunds import refund_amount
from test_cart import OTHER, TOKEN, USER
from test_order import AdminProvider, OrderProvider, OrderQuery

ORDER = "40000000-0000-0000-0000-000000000001"
OTHER_ORDER = "40000000-0000-0000-0000-000000000002"


class RefundQuery(OrderQuery):
    def execute(self):
        provider = self.provider
        if self.table_name != "refunds" or self.action != "insert":
            return super().execute()
        provider.calls.append((provider.role, "refunds", "insert", list(self.filters), deepcopy(self.values)))
        if provider.fail_stage == (provider.role, "refunds", "insert"):
            raise httpx.ReadTimeout("private-error-marker")
        if provider.race_insert:
            provider.race_insert = False
            provider.tables["refunds"].append(self._row(self.values))
            raise APIError({"code": "23505", "message": "fake duplicate"})
        if any(row["order_id"] == self.values["order_id"] and row["status"] == "requested"
               for row in provider.tables["refunds"]):
            raise APIError({"code": "23505", "message": "fake duplicate"})
        row = self._row(self.values)
        provider.tables["refunds"].append(row)
        if provider.fail_insert_after:
            raise httpx.ReadTimeout("private-error-marker")
        return SimpleNamespace(data=[deepcopy(row)])

    @staticmethod
    def _row(values):
        return {"id": str(uuid4()), "status": "requested", "amount": "0",
                "created_at": "2026-02-01T00:00:00+00:00", **deepcopy(values)}


class RefundProvider(OrderProvider):
    def __init__(self):
        super().__init__()
        self.race_insert = False
        self.fail_rpc = None
        self.fail_insert_after = False

    def table(self, name):
        return RefundQuery(self, name)


class RefundAdmin(AdminProvider):
    def rpc(self, name, params):
        provider = self.source
        provider.calls.append(("admin", "rpc", "execute", [], {"name": name, **params}))

        def execute():
            if provider.fail_rpc == "before":
                raise httpx.ReadTimeout("private-error-marker")
            order = next((o for o in provider.tables["orders"] if o["id"] == params["p_order_id"]), None)
            refund = next((r for r in provider.tables["refunds"] if r["id"] == params["p_refund_id"]), None)
            if (
                not order or not refund or order["profile_id"] != params["p_profile_id"]
                or refund["profile_id"] != params["p_profile_id"] or refund["order_id"] != order["id"]
                or order["status"] != "delivered" or refund["status"] != "requested"
                or sum(r["order_id"] == order["id"] for r in provider.tables["refunds"]) != 1
            ):
                raise APIError({"code": "P0001", "message": "private-error-marker"})
            amount = refund_amount(order["total_amount"], order["shipping_fee"], refund["category"])
            if Decimal(str(refund["amount"])) not in (Decimal(0), amount):
                raise APIError({"code": "P0001", "message": "private-error-marker"})
            if provider.fail_rpc == "during":
                raise APIError({"code": "P0001", "message": "private-error-marker"})
            refund["amount"] = str(amount)
            order["status"] = "refund_requested"
            if provider.fail_rpc == "after":
                raise httpx.ReadTimeout("private-error-marker")
            return SimpleNamespace(data={"order_id": order["id"], "refund_id": refund["id"],
                                         "status": "refund_requested", "amount": str(amount)})

        return SimpleNamespace(execute=execute)


class RefundTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-secret", "SITE_URL": "http://localhost:5000",
            "SESSION_COOKIE_SECURE": False, "SESSION_DATABASE_PATH": os.path.join(temp.name, "sessions.sqlite3"),
            "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "sb_secret_fake",
        })
        self.client = self.app.test_client()
        self.provider = RefundProvider()
        self.provider.tables["orders"] = [
            {"id": ORDER, "profile_id": USER, "order_number": "ORDER-1", "status": "delivered",
             "total_amount": "15000", "shipping_fee": "3000", "created_at": "2026-01-01T00:00:00+00:00"},
            {"id": OTHER_ORDER, "profile_id": OTHER, "order_number": "OTHER-1", "status": "delivered",
             "total_amount": "15000", "shipping_fee": "3000", "created_at": "2026-01-01T00:00:00+00:00"},
        ]
        self.user_patch = patch("app.routes.main.get_supabase_client", return_value=self.provider)
        self.admin_patch = patch("app.routes.order.get_server_supabase_client", return_value=RefundAdmin(self.provider))
        self.user_patch.start()
        self.admin_patch.start()
        self.addCleanup(self.user_patch.stop)
        self.addCleanup(self.admin_patch.stop)

    def login(self):
        with self.client.session_transaction() as state:
            state["user"] = {"id": USER, "email": "fake@example.com"}
            state["credentials"] = {"access_token": "fake-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = TOKEN

    def submit(self, order_id=ORDER, **fields):
        return self.client.post(f"/order/{order_id}/refund", data={
            "csrf_token": TOKEN, "category": "단순변심", "reason": "테스트 사유", **fields,
        })

    def flash_message(self):
        with self.client.session_transaction() as state:
            return state["_flashes"][-1]

    def test_modal_only_for_owned_delivered_and_expected_amounts(self):
        self.login()
        pending = {**self.provider.tables["orders"][0], "id": str(uuid4()), "status": "paid", "order_number": "PAID"}
        delivered = {**self.provider.tables["orders"][0], "id": str(uuid4()), "order_number": "ORDER-2"}
        self.provider.tables["orders"].extend([pending, delivered])
        html = self.client.get("/mypage?tab=orders").get_data(as_text=True)
        self.assertIn(f'data-bs-target="#refund-modal-{ORDER}"', html)
        self.assertNotIn(f'data-bs-target="#refund-modal-{pending["id"]}"', html)
        self.assertNotIn(OTHER_ORDER, html)
        self.assertEqual(html.count(f'id="refund-modal-{ORDER}"'), 1)
        self.assertEqual(html.count(f'id="refund-modal-{delivered["id"]}"'), 1)
        self.assertIn('value="단순변심" data-amount="12,000원"', html)
        self.assertIn('value="상품불량" data-amount="15,000원"', html)
        self.assertIn('value="배송오류" data-amount="15,000원"', html)
        self.assertIn('value="사이즈불일치" data-amount="12,000원"', html)
        self.assertIn('value="기타" data-amount="12,000원"', html)

    def test_rejection_reason_is_visible_and_escaped_in_both_customer_tabs(self):
        self.login()
        self.provider.tables["refunds"] = [
            {"id": str(uuid4()), "order_id": ORDER, "profile_id": USER, "status": "rejected",
             "category": "기타", "reason": "사유", "amount": "12000",
             "admin_memo": "<script>반려 사유</script>", "created_at": "2026-02-01T00:00:00+00:00"},
            {"id": str(uuid4()), "order_id": OTHER_ORDER, "profile_id": OTHER, "status": "rejected",
             "category": "기타", "reason": "사유", "amount": "12000",
             "admin_memo": "타인에게만 보이는 사유", "created_at": "2026-02-01T00:00:00+00:00"},
        ]
        for tab in ("orders", "refunds"):
            with self.subTest(tab=tab):
                response = self.client.get(f"/mypage?tab={tab}")
                self.assertEqual(response.status_code, 200)
                html = response.get_data(as_text=True)
                self.assertIn("&lt;script&gt;반려 사유&lt;/script&gt;", html)
                self.assertNotIn("<script>반려 사유</script>", html)
                self.assertNotIn("타인에게만 보이는 사유", html)
                self.assertIn("반려됨", html)

    def test_all_categories_save_only_allowed_columns_and_use_admin_rpc(self):
        for category, expected in (("단순변심", "12000"), ("상품불량", "15000"), ("배송오류", "15000"),
                                   ("사이즈불일치", "12000"), ("기타", "12000")):
            with self.subTest(category=category):
                self.provider.tables["refunds"] = []
                self.provider.tables["orders"][0]["status"] = "delivered"
                self.provider.calls.clear()
                self.login()
                response = self.submit(category=category, profile_id=OTHER, amount="999999", status="approved")
                self.assertEqual(response.location, "/mypage?tab=refunds")
                self.assertEqual(self.flash_message()[0], "success")
                row = self.provider.tables["refunds"][0]
                self.assertEqual(row["amount"], expected)
                self.assertEqual(self.provider.tables["orders"][0]["status"], "refund_requested")
                inserts = [call for call in self.provider.calls if call[:3] == ("user", "refunds", "insert")]
                self.assertEqual(set(inserts[0][4]), {"profile_id", "order_id", "category", "reason"})
                rpc = [call for call in self.provider.calls if call[:3] == ("admin", "rpc", "execute")]
                self.assertEqual(len(rpc), 1)
                self.assertEqual(rpc[0][4]["p_profile_id"], USER)
                self.assertEqual(rpc[0][4]["p_order_id"], ORDER)
                self.assertEqual(rpc[0][4]["p_refund_id"], row["id"])
                self.assertNotIn("amount", rpc[0][4])
                self.assertNotIn("category", rpc[0][4])

    def test_auth_csrf_owner_status_and_input(self):
        self.assertEqual(self.submit().location, "/auth/login")
        self.login()
        self.assertEqual(self.client.post(f"/order/{ORDER}/refund", data={}).status_code, 400)
        self.assertEqual(self.submit(order_id=OTHER_ORDER).status_code, 404)
        self.assertEqual(self.submit(order_id="not-a-uuid").status_code, 404)
        for fields in ({"category": "다른 사유"}, {"reason": "  "}, {"reason": "x" * 1001}, {"reason": "bad\x00reason"}):
            self.assertEqual(self.submit(**fields).location, "/mypage?tab=orders")
            self.assertEqual(self.flash_message()[0], "error")
        for status in ("pending", "paid", "preparing", "shipped", "refund_requested", "refunded", "cancelled"):
            self.provider.tables["orders"][0]["status"] = status
            self.assertEqual(self.submit().location, "/mypage?tab=orders")
            self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(self.provider.tables["refunds"], [])
        self.assertFalse(any(call[:3] == ("admin", "rpc", "execute") for call in self.provider.calls))

    def test_incomplete_request_recovers_same_saved_row(self):
        self.login()
        self.provider.fail_rpc = "during"
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            self.assertEqual(self.submit(category="상품불량", reason="불량 확인").location, "/mypage?tab=refunds")
        self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(self.provider.tables["orders"][0]["status"], "delivered")
        row = self.provider.tables["refunds"][0]
        self.assertEqual(row["amount"], "0")
        html = self.client.get("/mypage?tab=orders").get_data(as_text=True)
        self.assertIn("환불 신청 복구", html)
        self.assertIn("불량 확인", html)
        self.provider.fail_rpc = None
        self.assertEqual(self.submit(category="기타", reason="불량 확인").location, "/mypage?tab=refunds")
        self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(self.provider.tables["orders"][0]["status"], "delivered")
        self.assertEqual(self.submit(category="상품불량", reason="불량 확인").location, "/mypage?tab=refunds")
        self.assertEqual(self.flash_message()[0], "success")
        self.assertEqual(len(self.provider.tables["refunds"]), 1)
        self.assertEqual(self.provider.tables["refunds"][0]["id"], row["id"])
        self.assertEqual(row["amount"], "15000")
        self.assertEqual(self.provider.tables["orders"][0]["status"], "refund_requested")
        page = self.client.get("/mypage?tab=refunds").get_data(as_text=True)
        self.assertIn('id="refunds-tab"', page)
        self.assertIn('class="tab-pane fade show active" id="refunds-panel"', page)

    def test_duplicate_and_ambiguous_response_do_not_insert_again(self):
        self.login()
        self.provider.fail_rpc = "after"
        self.assertEqual(self.submit().location, "/mypage?tab=refunds")
        self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(self.provider.tables["orders"][0]["status"], "refund_requested")
        self.provider.fail_rpc = None
        self.submit()
        self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(len(self.provider.tables["refunds"]), 1)
        self.provider.tables["orders"][0]["status"] = "delivered"
        self.provider.tables["refunds"][0]["status"] = "rejected"
        html = self.client.get("/mypage?tab=orders").get_data(as_text=True)
        self.assertIn("이미 환불 신청 내역이 있습니다", html)
        self.submit()
        self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(len(self.provider.tables["refunds"]), 1)

    def test_unique_conflict_reuses_matching_request(self):
        self.login()
        self.provider.race_insert = True
        self.submit(category="배송오류")
        self.assertEqual(self.flash_message()[0], "success")
        self.assertEqual(len(self.provider.tables["refunds"]), 1)
        self.assertEqual(self.provider.tables["refunds"][0]["amount"], "15000")

    def test_insert_response_lost_recovers_without_second_insert(self):
        self.login()
        self.provider.fail_insert_after = True
        self.assertEqual(self.submit().location, "/mypage?tab=refunds")
        self.assertEqual(self.flash_message()[0], "error")
        saved_id = self.provider.tables["refunds"][0]["id"]
        self.assertEqual(self.provider.tables["orders"][0]["status"], "delivered")
        self.provider.fail_insert_after = False
        self.submit()
        self.assertEqual(self.flash_message()[0], "success")
        self.assertEqual(len(self.provider.tables["refunds"]), 1)
        self.assertEqual(self.provider.tables["refunds"][0]["id"], saved_id)

    def test_missing_server_configuration_never_inserts(self):
        self.login()
        self.admin_patch.stop()
        self.app.config["SUPABASE_SECRET_KEY"] = ""
        self.assertEqual(self.submit().location, "/mypage?tab=refunds")
        self.assertEqual(self.flash_message()[0], "error")
        self.assertEqual(self.provider.tables["refunds"], [])

    def test_amount_validation_and_precision(self):
        self.assertEqual(refund_amount("50000.000000000000000000000000001", "0.000000000000000000000000001", "기타"),
                         Decimal("50000.000000000000000000000000000"))
        for total, shipping in (("100", "101"), ("NaN", "0"), ("-1", "0"), ("1", "-1")):
            with self.assertRaises(ValueError):
                refund_amount(total, shipping, "기타")

    def test_installed_sdk_uses_user_jwt_for_insert_and_server_key_for_rpc(self):
        requests = []
        user = {
            "id": USER, "aud": "authenticated", "app_metadata": {}, "user_metadata": {},
            "created_at": "2026-01-01T00:00:00Z", "email_confirmed_at": "2026-01-01T00:00:00Z",
            "email": "fake@example.com",
        }

        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/auth/v1/user"):
                return httpx.Response(200, json=user)
            if request.url.path.endswith("/rpc/submit_refund_request"):
                result = RefundAdmin(self.provider).rpc("submit_refund_request", json.loads(request.content)).execute()
                return httpx.Response(200, json=result.data)
            table = request.url.path.rsplit("/", 1)[-1]
            query = RefundQuery(self.provider, table)
            query.columns = request.url.params.get("select", "")
            for key, value in request.url.params.multi_items():
                if value.startswith("eq."):
                    query.eq(key, value[3:])
            if "limit" in request.url.params:
                start = int(request.url.params.get("offset", 0))
                query.bounds = (start, start + int(request.url.params["limit"]) - 1)
            query.action = {"GET": "select", "POST": "insert"}[request.method]
            if request.method == "POST":
                query.values = json.loads(request.content)
            result = query.execute()
            headers = {}
            if query.action == "select":
                headers["Content-Range"] = f"0-{len(result.data)-1}/{result.count}" if result.data else f"*/{result.count}"
            return httpx.Response(201 if query.action == "insert" else 200, headers=headers, json=result.data)

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        self.login()
        self.user_patch.stop()
        self.admin_patch.stop()
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}):
            response = self.submit(category="배송오류")
        self.assertEqual(response.location, "/mypage?tab=refunds")
        self.assertEqual(self.flash_message()[0], "success")
        rest = [request for request in requests if "/rest/v1/" in request.url.path]
        user_requests = [request for request in rest if not request.url.path.endswith("/rpc/submit_refund_request")]
        self.assertTrue(user_requests)
        for request in user_requests:
            self.assertEqual(request.headers["apikey"], "sb_publishable_test")
            self.assertEqual(request.headers["authorization"], "Bearer fake-access")
        inserted = [request for request in user_requests if request.method == "POST"]
        self.assertEqual(len(inserted), 1)
        self.assertEqual(set(json.loads(inserted[0].content)), {"profile_id", "order_id", "category", "reason"})
        rpc = [request for request in rest if request.url.path.endswith("/rpc/submit_refund_request")]
        self.assertEqual(len(rpc), 1)
        self.assertEqual(rpc[0].headers["apikey"], "sb_secret_fake")
        self.assertEqual(rpc[0].headers["authorization"], "Bearer sb_secret_fake")
        self.assertEqual(set(json.loads(rpc[0].content)), {"p_profile_id", "p_order_id", "p_refund_id"})
