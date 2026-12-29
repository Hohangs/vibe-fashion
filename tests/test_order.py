import os
import json
import re
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from supabase import create_client as real_create_client

from app import create_app
from app.routes.main import _order_history, _refund_history
from test_cart import CART, OPTION, OPTION_TWO, OTHER, OTHER_CART, PRODUCT, TOKEN, USER, FakeProvider, FakeQuery


class OrderQuery(FakeQuery):
    def __init__(self, provider, table):
        super().__init__(provider, table)
        self.sort_fields = []

    def order(self, field, desc=False, **kwargs):
        self.sort_fields.append((field, desc))
        return self

    def limit(self, count):
        self.bounds = (0, count - 1)
        return self

    def execute(self):
        provider = self.provider
        provider.calls.append((provider.role, self.table_name, self.action, list(self.filters), deepcopy(self.values)))
        stage = (provider.role, self.table_name, self.action)
        if provider.fail_condition and provider.fail_condition(stage, self.filters, self.values):
            raise httpx.ReadTimeout("private-error-marker")
        if provider.fail_stage == stage:
            raise httpx.ReadTimeout("private-error-marker")
        if provider.zero_stage == stage:
            return SimpleNamespace(data=[], count=0)
        records = provider.tables[self.table_name]
        if self.action == "insert":
            payloads = self.values if isinstance(self.values, list) else [self.values]
            added = []
            for value in payloads:
                row = {"id": str(uuid4()), **deepcopy(value)}
                if self.table_name == "orders":
                    row.update(status="pending", total_amount="0", shipping_fee="0", payment_key=None, created_at="2026-01-01T00:00:00+00:00")
                records.append(row)
                added.append(deepcopy(row))
            return SimpleNamespace(data=added)
        matches = [
            row for row in records
            if (provider.role == "admin" or self.table_name not in ("carts", "orders", "refunds") or row["profile_id"] == provider.user_id)
            and (provider.role == "admin" or self.table_name != "order_items" or any(
                order["id"] == row["order_id"] and order["profile_id"] == provider.user_id
                for order in provider.tables["orders"]
            ))
            and all(
                (any(order["id"] == row["order_id"] and str(order["profile_id"]) == str(value)
                     for order in provider.tables["orders"]) if field == "owner_order.profile_id"
                 else str(row.get(field)) == str(value))
                for field, value in self.filters
            )
        ]
        if self.action == "update":
            for row in matches:
                row.update(self.values)
            return SimpleNamespace(data=deepcopy(matches))
        if self.action == "delete":
            for row in matches:
                records.remove(row)
            return SimpleNamespace(data=deepcopy(matches))
        if self.single:
            return SimpleNamespace(data=deepcopy(matches[0])) if matches else None
        for field, desc in reversed(self.sort_fields):
            matches.sort(key=lambda row: str(row.get(field, "")), reverse=desc)
        count = len(matches)
        if self.bounds:
            matches = matches[self.bounds[0]:self.bounds[1] + 1]
        rows = deepcopy(matches)
        if self.table_name == "carts" and "cart_option_product_fk" in self.columns:
            for row in rows:
                product = next((p for p in provider.tables["products"] if p["id"] == row["product_id"] and p["is_active"]), None)
                option = next((o for o in provider.tables["product_options"] if o["id"] == row["option_id"] and product), None)
                row["product"], row["option"] = deepcopy(product), deepcopy(option)
        if self.table_name == "order_items" and provider.corrupt_details and rows:
            rows[0]["price"] = "0.01"
        if self.table_name == "order_items" and "owner_order:orders!inner" in self.columns:
            for row in rows:
                order = next(o for o in provider.tables["orders"] if o["id"] == row["order_id"])
                row["owner_order"] = {"profile_id": order["profile_id"]}
        if self.table_name == "refunds":
            for row in rows:
                order = next((o for o in provider.tables["orders"] if o["id"] == row["order_id"]
                              and o["profile_id"] == provider.user_id), None)
                row["parent_order"] = None if order is None else {
                    "profile_id": order["profile_id"], "order_number": order["order_number"],
                }
        return SimpleNamespace(data=rows, count=count)


class OrderProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.role = "user"
        self.fail_stage = None
        self.zero_stage = None
        self.corrupt_details = False
        self.fail_condition = None
        self.tables["orders"] = []
        self.tables["order_items"] = []
        self.tables["refunds"] = []
        self.tables["profiles"] = [{"id": USER, "email": "fake@example.com", "full_name": "사용자", "phone": None, "grade": "BRONZE"}]

    def table(self, name):
        return OrderQuery(self, name)


class AdminProvider:
    def __init__(self, source):
        self.source = source

    def table(self, name):
        return OrderQuery(self, name)

    def __getattr__(self, name):
        if name == "role":
            return "admin"
        return getattr(self.source, name)


class OrderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-secret", "SITE_URL": "http://localhost:5000",
            "SESSION_COOKIE_SECURE": False, "SESSION_DATABASE_PATH": os.path.join(temp.name, "sessions.sqlite3"),
            "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "sb_secret_fake", "ENABLE_MOCK_PAYMENT": True,
        })
        self.client = self.app.test_client()
        self.provider = OrderProvider()
        self.admin = AdminProvider(self.provider)
        self.user_patch = patch("app.routes.main.get_supabase_client", return_value=self.provider)
        self.admin_patch = patch("app.routes.order.get_server_supabase_client", return_value=self.admin)
        self.user_patch.start()
        self.admin_patch.start()
        self.addCleanup(self.user_patch.stop)
        self.addCleanup(self.admin_patch.stop)
        self.form = {"csrf_token": TOKEN, "recipient_name": "홍길동", "recipient_phone": "010-1234-5678",
                     "shipping_address": "서울시 테스트 123", "memo": "문 앞에 놓아주세요"}

    def login(self, user=USER):
        with self.client.session_transaction() as state:
            state["user"] = {"id": user, "email": "fake@example.com"}
            state["credentials"] = {"access_token": "other-access" if user == OTHER else "fake-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = TOKEN

    def cart(self):
        self.provider.tables["carts"] = [
            {"id": CART, "profile_id": USER, "product_id": PRODUCT, "option_id": OPTION, "quantity": 2},
            {"id": OTHER_CART, "profile_id": OTHER, "product_id": PRODUCT, "option_id": OPTION_TWO, "quantity": 1},
        ]

    def checkout(self):
        response = self.client.get("/order/checkout")
        token = re.search(r'name="submission_id" value="([^"]+)"', response.get_data(as_text=True))
        self.assertIsNotNone(token, response.get_data(as_text=True))
        return token.group(1)

    def submit(self, flow, **fields):
        return self.client.post("/order/create", data={**self.form, "submission_id": flow, **fields})

    def test_auth_csrf_disabled_and_local_gate(self):
        self.assertEqual(self.client.get("/order/checkout").location, "/auth/login")
        self.assertEqual(self.client.post("/order/create").location, "/auth/login")
        self.login()
        self.cart()
        token = self.checkout()
        self.assertEqual(self.client.post("/order/create", data={"submission_id": token}).status_code, 400)
        self.app.config["ENABLE_MOCK_PAYMENT"] = False
        self.assertIn("모의 결제가 꺼져", self.client.get("/order/checkout").get_data(as_text=True))
        self.assertEqual(self.submit(token).status_code, 403)
        self.app.config["ENABLE_MOCK_PAYMENT"] = True
        self.assertEqual(self.client.post("/order/create", data={**self.form, "submission_id": token},
                                          environ_base={"REMOTE_ADDR": "198.51.100.1"}).status_code, 403)
        self.assertEqual(self.client.post("/order/create", data={**self.form, "submission_id": token},
                                          headers={"X-Forwarded-For": "127.0.0.1"}).status_code, 403)
        with self.app.test_request_context("/order/create", base_url="http://example.test"):
            from app.routes.order import _mock_enabled
            self.assertFalse(_mock_enabled())
        self.app.config["SITE_URL"] = "https://example.test"
        self.assertEqual(self.submit(token).status_code, 403)
        self.assertEqual(self.provider.tables["orders"], [])

    def test_default_is_disabled_and_missing_server_key_never_writes(self):
        with patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}, clear=True):
            app = create_app({
                "TESTING": True, "SECRET_KEY": "test-secret",
                "SESSION_DATABASE_PATH": self.app.config["SESSION_DATABASE_PATH"],
            })
        self.assertIs(app.config["ENABLE_MOCK_PAYMENT"], False)
        self.login()
        self.cart()
        flow = self.checkout()
        self.admin_patch.stop()
        self.app.config["SUPABASE_SECRET_KEY"] = ""
        self.assertEqual(self.submit(flow).status_code, 503)
        self.assertEqual(self.provider.tables["orders"], [])

    def test_empty_inactive_and_stock_redirect(self):
        self.login()
        self.assertEqual(self.client.get("/order/checkout").location, "/cart")
        self.cart()
        self.provider.tables["product_options"][0]["stock"] = 1
        self.assertEqual(self.client.get("/order/checkout").location, "/cart")
        self.provider.tables["product_options"][0]["stock"] = 0
        self.assertEqual(self.client.get("/order/checkout").location, "/cart")
        self.provider.tables["products"][0]["is_active"] = False
        self.assertEqual(self.client.get("/order/checkout").location, "/cart")
        self.assertIn("장바구니가 비었거나", self.client.get("/cart").get_data(as_text=True))

    def test_success_and_owner_scoped_receipt(self):
        self.login()
        self.cart()
        token = self.checkout()
        result = self.submit(token)
        self.assertEqual(result.status_code, 303, result.get_data(as_text=True))
        order = self.provider.tables["orders"][0]
        self.assertEqual((order["status"], order["total_amount"], order["shipping_fee"]), ("paid", "5000", "3000"))
        self.assertIn("paid_at", order)
        self.assertNotIn("memo", order)
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 8)
        self.assertEqual([row["id"] for row in self.provider.tables["carts"]], [OTHER_CART])
        self.assertEqual(self.provider.tables["order_items"][0]["price"], "1000")
        receipt = self.client.get(result.location)
        self.assertEqual(receipt.status_code, 200)
        self.assertIn("모의 결제 완료", receipt.get_data(as_text=True))
        self.assertIn('<span class="badge text-bg-primary">결제완료</span>', receipt.get_data(as_text=True))
        self.assertIn("2,000원", receipt.get_data(as_text=True))
        self.assertIn("주문 내역", self.client.get("/mypage?tab=orders").get_data(as_text=True))
        self.assertEqual(self.submit(token).location, "/cart")
        self.assertEqual(len(self.provider.tables["orders"]), 1)
        writes = [(role, table, action) for role, table, action, _, _ in self.provider.calls if action != "select"]
        self.assertEqual(writes, [
            ("user", "orders", "insert"), ("user", "order_items", "insert"),
            ("admin", "product_options", "update"), ("admin", "orders", "update"),
            ("user", "carts", "delete"), ("admin", "orders", "update"),
        ])
        order_insert = next(values for role, table, action, _, values in self.provider.calls
                            if role == "user" and table == "orders" and action == "insert")
        self.assertEqual(set(order_insert), {"profile_id", "order_number", "shipping_address", "recipient_name", "recipient_phone"})
        self.login(OTHER)
        self.assertEqual(self.client.get(result.location).status_code, 404)

    def test_submitted_payment_fields_are_ignored_and_snapshot_survives_price_change(self):
        self.login()
        self.cart()
        token = self.checkout()
        response = self.submit(
            token, profile_id=OTHER, status="paid", total_amount="1", shipping_fee="0",
            price="1", payment_key="client-forged", paid_at="2026-01-01",
        )
        self.assertEqual(response.status_code, 303)
        order = self.provider.tables["orders"][0]
        self.assertEqual((order["profile_id"], order["status"], order["total_amount"], order["shipping_fee"]),
                         (USER, "paid", "5000", "3000"))
        user_insert = next(values for role, table, action, _, values in self.provider.calls
                           if (role, table, action) == ("user", "orders", "insert"))
        self.assertEqual(set(user_insert), {"profile_id", "order_number", "shipping_address",
                                            "recipient_name", "recipient_phone"})
        self.provider.tables["products"][0]["name"] = "변경된 상품"
        self.provider.tables["products"][0]["sale_price"] = 90000
        self.provider.tables["product_options"][0]["additional_price"] = 9999
        receipt = self.client.get(response.location).get_data(as_text=True)
        history = self.client.get("/mypage?tab=orders").get_data(as_text=True)
        self.assertIn("테스트 상품", receipt)
        self.assertIn("1,000원", receipt)
        self.assertNotIn("변경된 상품", receipt)
        self.assertIn("주문 당시 단가 1,000원", history)
        self.assertNotIn("변경된 상품", history)

    def test_two_users_cannot_read_or_change_each_others_part_five_data(self):
        self.login()
        other_client = self.app.test_client()
        with other_client.session_transaction() as state:
            state["user"] = {"id": OTHER, "email": "other@example.com"}
            state["credentials"] = {"access_token": "other-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = TOKEN
        self.provider.tables["profiles"] = [
            {"id": USER, "email": "one@example.com", "full_name": "첫번째 회원", "phone": None, "grade": "BRONZE"},
            {"id": OTHER, "email": "two@example.com", "full_name": "두번째 회원", "phone": None, "grade": "SILVER"},
        ]
        self.cart()
        order_ids = [str(uuid4()), str(uuid4())]
        self.provider.tables["orders"] = [
            {"id": order_ids[0], "profile_id": USER, "order_number": "FIRST-ORDER", "status": "delivered",
             "total_amount": "5000", "shipping_fee": "3000", "created_at": "2026-01-01T00:00:00+00:00"},
            {"id": order_ids[1], "profile_id": OTHER, "order_number": "SECOND-ORDER", "status": "delivered",
             "total_amount": "4000", "shipping_fee": "3000", "created_at": "2026-01-02T00:00:00+00:00"},
        ]
        paid_ids = [str(uuid4()), str(uuid4())]
        for index, owner in enumerate((USER, OTHER)):
            self.provider.tables["orders"].append({
                "id": paid_ids[index], "profile_id": owner, "order_number": f"PAID-{index}",
                "status": "paid", "total_amount": "4000", "shipping_fee": "3000",
                "created_at": "2026-01-05T00:00:00+00:00", "shipping_address": "테스트 주소",
                "recipient_name": "수령인", "recipient_phone": "010-1234-5678",
            })
            self.provider.tables["order_items"].append({
                "id": str(uuid4()), "order_id": paid_ids[index], "product_name": f"상품-{index}",
                "color": "블랙", "size": "S", "quantity": 1, "price": "1000",
            })
        self.provider.tables["refunds"] = [
            {"id": str(uuid4()), "profile_id": USER, "order_id": order_ids[0], "category": "기타",
             "reason": "첫번째 사유", "status": "requested", "amount": "2000", "created_at": "2026-01-03T00:00:00+00:00"},
            {"id": str(uuid4()), "profile_id": OTHER, "order_id": order_ids[1], "category": "기타",
             "reason": "두번째 사유", "status": "requested", "amount": "1000", "created_at": "2026-01-04T00:00:00+00:00"},
        ]
        for browser, own, other, own_order, other_order, other_cart in (
            (self.client, "첫번째 회원", "두번째 회원", "FIRST-ORDER", "SECOND-ORDER", OTHER_CART),
            (other_client, "두번째 회원", "첫번째 회원", "SECOND-ORDER", "FIRST-ORDER", CART),
        ):
            with self.subTest(user=own):
                page = browser.get("/mypage").get_data(as_text=True)
                self.assertIn(own, page)
                self.assertNotIn(other, page)
                self.assertIn(own_order, page)
                self.assertNotIn(other_order, page)
                self.assertEqual(page.count('class="badge refund-status-requested"'), 1)
                cart = browser.get("/cart").get_data(as_text=True)
                self.assertEqual(cart.count('data-cart-row'), 1)
                self.assertNotIn(other_cart, cart)
                self.assertEqual(browser.patch(f"/cart/{other_cart}", data={"csrf_token": TOKEN, "quantity": "2"}).status_code, 404)
                self.assertEqual(browser.delete(f"/cart/{other_cart}", data={"csrf_token": TOKEN}).status_code, 404)
                index = 0 if browser is self.client else 1
                self.assertEqual(browser.get(f"/order/complete/{paid_ids[index]}").status_code, 200)
                self.assertEqual(browser.get(f"/order/complete/{paid_ids[1 - index]}").status_code, 404)
                self.assertEqual(browser.post(f"/order/{order_ids[1 - index]}/refund", data={
                    "csrf_token": TOKEN, "category": "기타", "reason": "사유",
                }).status_code, 404)
        self.assertEqual([row["quantity"] for row in self.provider.tables["carts"]], [2, 1])

    def test_admin_navigation_tracks_verified_profile_role_on_both_pages(self):
        self.assertNotIn("관리자 페이지", self.client.get("/").get_data(as_text=True))
        self.assertEqual(self.client.get("/mypage").location, "/auth/login")
        self.login()
        profile = self.provider.tables["profiles"][0]
        profile["role"] = "admin"
        for path in ("/", "/mypage"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn('href="/admin">관리자 페이지</a>', response.get_data(as_text=True))
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.client.get("/admin").status_code, 200)
        profile["role"] = "customer"
        with self.client.session_transaction() as state:
            state["user"]["role"] = "admin"
            state.modified = True
        for path in ("/?role=admin", "/mypage?role=admin"):
            self.assertNotIn("관리자 페이지", self.client.get(path).get_data(as_text=True))
        self.assertEqual(self.client.get("/admin").status_code, 403)

    def test_admin_navigation_hides_on_profile_failure_and_explains_error(self):
        self.login()
        self.provider.fail_stage = ("user", "profiles", "select")
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            home = self.client.get("/")
            mypage = self.client.get("/mypage")
        self.assertEqual(home.status_code, 200)
        self.assertEqual(mypage.status_code, 503)
        self.assertNotIn("관리자 페이지", home.get_data(as_text=True))
        self.assertNotIn("관리자 페이지", mypage.get_data(as_text=True))
        self.assertIn("관리자 메뉴를 확인하지 못했습니다", home.get_data(as_text=True))
        self.assertIn("프로필 정보를 불러오지 못했습니다", mypage.get_data(as_text=True))
        self.assertNotIn("private-error-marker", " ".join(logs.output))

    def test_history_displays_snapshot_statuses_and_only_owned_data(self):
        self.login()
        statuses = ("pending", "paid", "preparing", "shipped", "delivered", "refund_requested", "refunded", "cancelled")
        for index, status in enumerate(statuses):
            order_id = str(uuid4())
            self.provider.tables["orders"].append({
                "id": order_id, "profile_id": USER, "order_number": f"ORDER-{index}",
                "status": status, "created_at": f"2026-01-{index + 1:02}T00:00:00+00:00",
                "total_amount": "12000.50", "shipping_fee": "3000",
            })
            if index == 0:
                self.provider.tables["order_items"].append({
                    "id": str(uuid4()), "order_id": order_id, "product_name": "과거 상품명",
                    "color": "블랙", "size": "S", "quantity": 2, "price": "4500.25",
                })
        other_id = str(uuid4())
        self.provider.tables["orders"].append({
            "id": other_id, "profile_id": OTHER, "order_number": "다른사람주문",
            "status": "paid", "created_at": "2026-02-01T00:00:00+00:00", "total_amount": "999",
        })
        self.provider.tables["order_items"].append({
            "id": str(uuid4()), "order_id": other_id, "product_name": "다른사람상품",
            "color": "red", "size": "M", "quantity": 1, "price": "999",
        })
        own_order = self.provider.tables["orders"][0]["id"]
        for index, status in enumerate(("requested", "approved", "rejected")):
            self.provider.tables["refunds"].append({
                "id": str(uuid4()), "profile_id": USER, "order_id": own_order,
                "status": status, "created_at": f"2026-02-{index + 1:02}T00:00:00+00:00", "amount": "4500.25",
            })
        self.provider.tables["refunds"].append({
            "id": str(uuid4()), "profile_id": USER, "order_id": other_id,
            "status": "requested", "created_at": "2026-02-04T00:00:00+00:00", "amount": "0",
        })
        self.provider.tables["refunds"].append({
            "id": str(uuid4()), "profile_id": OTHER, "order_id": other_id,
            "status": "approved", "created_at": "2026-02-05T00:00:00+00:00", "amount": "999",
        })
        html = self.client.get("/mypage?tab=orders").get_data(as_text=True)
        self.assertLess(html.index("ORDER-7"), html.index("ORDER-0"))
        self.assertIn("2026.01.01 09:00 (KST)", html)
        self.assertIn("배송비 포함 12,000.5원", html)
        self.assertIn("과거 상품명", html)
        self.assertIn("주문 당시 단가 4,500.25원", html)
        self.assertNotIn("테스트 상품", html)
        self.assertNotIn("다른사람", html)
        self.assertIn("주문 정보 확인 불가", html)
        for label, style in (
            ("결제대기", "secondary"), ("결제완료", "primary"), ("상품준비중", "primary"),
            ("배송중", "info"), ("배송완료", "success"), ("환불신청됨", "warning"),
            ("환불완료", "warning"), ("주문취소", "secondary"),
        ):
            self.assertIn(f'<span class="badge text-bg-{style}">{label}</span>', html)
        self.assertIn('<span class="badge refund-status-requested">검토중</span>', html)
        self.assertIn('<span class="badge text-bg-success">승인됨</span>', html)
        self.assertIn('<span class="badge text-bg-secondary">반려됨</span>', html)
        self.assertLess(html.index("2026.02.04"), html.index("2026.02.01"))
        self.assertIn("환불 금액 4,500.25원", html)
        for table, field in (("orders", "profile_id"), ("order_items", "owner_order.profile_id"), ("refunds", "profile_id")):
            self.assertTrue(any(role == "user" and name == table and action == "select" and (field, USER) in filters
                                for role, name, action, filters, _ in self.provider.calls))

    def test_history_errors_are_independent_from_empty_lists(self):
        self.login()
        page = self.client.get("/mypage").get_data(as_text=True)
        self.assertIn("아직 주문 내역이 없습니다", page)
        self.assertIn("아직 환불 내역이 없습니다", page)
        for table, expected, other in (
            ("orders", "주문 내역을 불러오지 못했습니다", "아직 환불 내역이 없습니다"),
            ("refunds", "환불 내역을 불러오지 못했습니다", "아직 주문 내역이 없습니다"),
        ):
            self.provider.fail_stage = ("user", table, "select")
            with self.assertLogs(self.app.logger, level="WARNING") as logs:
                response = self.client.get("/mypage")
            html = response.get_data(as_text=True)
            self.assertIn(expected, html)
            self.assertIn(other, html)
            self.assertNotIn("private-error-marker", html)
            self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.provider.fail_stage = None
        self.provider.tables["orders"].append({
            "id": str(uuid4()), "profile_id": USER, "order_number": "ORDER-1",
            "status": "paid", "created_at": "2026-01-01T00:00:00+00:00", "total_amount": "0",
        })
        self.provider.fail_stage = ("user", "order_items", "select")
        response = self.client.get("/mypage").get_data(as_text=True)
        self.assertIn("주문 내역을 불러오지 못했습니다", response)
        self.assertIn("아직 환불 내역이 없습니다", response)
        self.assertNotIn("ORDER-1", response)

    def test_history_paginates_orders_items_and_refunds(self):
        order_id = str(uuid4())
        self.provider.tables["orders"] = [
            {"id": order_id if i == 0 else str(uuid4()), "profile_id": USER, "order_number": f"ORDER-{i}",
             "status": "paid", "created_at": "2026-01-01T00:00:00+00:00", "total_amount": "1"}
            for i in range(1001)
        ]
        self.provider.tables["order_items"] = [
            {"id": str(uuid4()), "order_id": order_id, "product_name": "상품", "color": "검정",
             "size": "S", "quantity": 1, "price": "1"} for _ in range(1001)
        ]
        self.provider.tables["refunds"] = [
            {"id": str(uuid4()), "profile_id": USER, "order_id": order_id, "status": "requested",
             "created_at": "2026-01-01T00:00:00+00:00", "amount": "1"} for _ in range(1001)
        ]
        with self.app.app_context():
            orders = _order_history(self.provider, USER)
            refunds = _refund_history(self.provider, USER)
        self.assertEqual(len(orders), 1001)
        self.assertEqual(sum(len(order["items"]) for order in orders), 1001)
        self.assertEqual(len(refunds), 1001)
        for table in ("orders", "order_items", "refunds"):
            self.assertEqual(sum(1 for role, name, action, _, _ in self.provider.calls
                                 if role == "user" and name == table and action == "select"), 2)

    def test_invalid_form_and_changed_cart_or_price_require_reconfirmation(self):
        self.login()
        self.cart()
        flow = self.checkout()
        for field, value in (("recipient_name", "  "), ("recipient_phone", "01012345678"),
                             ("shipping_address", "가나다"), ("memo", "a" * 501)):
            self.assertEqual(self.submit(flow, **{field: value}).status_code, 400)
        self.assertEqual(self.provider.tables["orders"], [])
        self.provider.tables["products"][0]["sale_price"] = 1
        self.assertEqual(self.submit(flow).location, "/cart")
        self.assertEqual(self.provider.tables["orders"], [])
        flow = self.checkout()
        self.provider.tables["product_options"][0]["color"] = "변경"
        self.assertEqual(self.submit(flow).location, "/cart")
        self.assertEqual(self.provider.tables["orders"], [])
        flow = self.checkout()
        self.provider.tables["carts"][0]["quantity"] = 3
        self.assertEqual(self.submit(flow).location, "/cart")
        self.assertEqual(self.provider.tables["orders"], [])

    def test_tampered_details_stops_before_privileged_updates_and_locks(self):
        self.login()
        self.cart()
        flow = self.checkout()
        self.provider.corrupt_details = True
        response = self.submit(flow)
        self.assertEqual(response.status_code, 503)
        self.assertIn("다시 주문하지 말고", response.get_data(as_text=True))
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 10)
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertFalse(any(role == "admin" and action == "update" for role, _, action, _, _ in self.provider.calls))
        self.provider.corrupt_details = False
        self.assertEqual(self.submit(self.checkout()).status_code, 409)

    def test_stock_conflict_does_not_mark_paid_or_remove_cart(self):
        self.login()
        self.cart()
        flow = self.checkout()
        self.provider.zero_stage = ("admin", "product_options", "update")
        self.assertEqual(self.submit(flow).status_code, 503)
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 10)
        self.assertEqual(len(self.provider.tables["carts"]), 2)

    def test_paid_conditional_update_with_no_rows_is_not_success(self):
        self.login()
        self.cart()
        flow = self.checkout()
        original_execute = OrderQuery.execute

        def execute(query):
            if (query.provider.role == "admin" and query.table_name == "orders"
                    and query.action == "update" and query.values.get("status") == "paid"):
                return SimpleNamespace(data=[], count=0)
            return original_execute(query)

        with patch.object(OrderQuery, "execute", execute):
            response = self.submit(flow)
        self.assertEqual(response.status_code, 503)
        self.assertIn("다시 주문하지 말고", response.get_data(as_text=True))
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 8)
        self.assertEqual([row["id"] for row in self.provider.tables["carts"]], [OTHER_CART])

    def test_stock_depleted_before_and_during_conditional_update_never_marks_paid(self):
        self.login()
        self.cart()
        flow = self.checkout()
        self.provider.tables["product_options"][0]["stock"] = 0
        self.assertEqual(self.submit(flow).location, "/cart")
        self.assertEqual(self.provider.tables["orders"], [])
        self.provider.tables["product_options"][0]["stock"] = 10
        flow = self.checkout()

        def depleted_at_update(stage, filters, values):
            if stage == ("admin", "product_options", "update"):
                self.provider.tables["product_options"][0]["stock"] = 0
            return False

        self.provider.fail_condition = depleted_at_update
        self.assertEqual(self.submit(flow).status_code, 503)
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 0)
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertEqual(len(self.provider.tables["carts"]), 2)
        self.assertFalse(any(role == "admin" and table == "orders" and action == "update"
                             for role, table, action, _, _ in self.provider.calls))

    def test_fake_server_secret_is_not_rendered_or_logged(self):
        secret = "sb_secret_fake"
        self.login()
        self.cart()
        pages = [self.client.get(path) for path in (
            "/", "/auth/login", f"/products/{PRODUCT}", "/cart", "/order/checkout", "/mypage",
            "/static/js/cart.js", "/static/js/order.js", "/static/js/refund.js",
            "/static/js/product-detail.js",
        )]
        for response in pages:
            with self.subTest(path=response.request.path):
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(secret, response.get_data(as_text=True))
            response.close()
        flow = self.checkout()
        with patch("app.routes.order.get_server_supabase_client", side_effect=httpx.ConnectError(secret)):
            with self.assertLogs(self.app.logger, level="WARNING") as logs:
                response = self.submit(flow)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(secret, response.get_data(as_text=True))
        self.assertNotIn(secret, " ".join(logs.output))

    def test_late_failure_preserves_pending_and_requires_recovery(self):
        self.login()
        self.cart()
        flow = self.checkout()
        self.provider.fail_stage = ("user", "carts", "delete")
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            response = self.submit(flow)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-error-marker", response.get_data(as_text=True))
        self.assertNotIn("private-error-marker", " ".join(logs.output))
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 8)
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertEqual(len(self.provider.tables["carts"]), 2)
        self.provider.fail_stage = None
        self.assertEqual(self.submit(self.checkout()).status_code, 409)

    def test_second_option_failure_leaves_first_deducted_and_stops(self):
        self.login()
        self.cart()
        self.provider.tables["carts"].append({
            "id": "30000000-0000-0000-0000-000000000003",
            "profile_id": USER, "product_id": PRODUCT, "option_id": OPTION_TWO, "quantity": 1,
        })
        flow = self.checkout()
        self.provider.fail_condition = lambda stage, filters, values: (
            stage == ("admin", "product_options", "update") and ("id", OPTION_TWO) in filters
        )
        self.assertEqual(self.submit(flow).status_code, 503)
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 8)
        self.assertEqual(self.provider.tables["product_options"][1]["stock"], 4)
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertEqual(len(self.provider.tables["carts"]), 3)

    def test_paid_step_failure_after_cart_delete_is_not_success(self):
        self.login()
        self.cart()
        flow = self.checkout()
        self.provider.fail_condition = lambda stage, filters, values: (
            stage == ("admin", "orders", "update") and values.get("status") == "paid"
        )
        self.assertEqual(self.submit(flow).status_code, 503)
        self.assertEqual(self.provider.tables["orders"][0]["status"], "pending")
        self.assertEqual(self.provider.tables["product_options"][0]["stock"], 8)
        self.assertEqual([row["id"] for row in self.provider.tables["carts"]], [OTHER_CART])

    def test_guard_is_atomic_between_workers(self):
        def claim(number):
            with self.app.app_context():
                return self.app.session_interface.claim_order(USER, number)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, ("one", "two")))
        self.assertEqual(sorted(results), [False, True])

    def test_installed_sdk_separates_user_and_server_credentials(self):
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
            table = request.url.path.rsplit("/", 1)[-1]
            role = "admin" if request.headers["apikey"] == "sb_secret_fake" else "user"
            provider = self.admin if role == "admin" else self.provider
            query = OrderQuery(provider, table)
            query.columns = request.url.params.get("select", "")
            for key, value in request.url.params.multi_items():
                if value.startswith("eq."):
                    query.eq(key, value[3:])
            if "limit" in request.url.params:
                start = int(request.url.params.get("offset", 0))
                query.bounds = (start, start + int(request.url.params["limit"]) - 1)
            query.action = {"GET": "select", "POST": "insert", "PATCH": "update", "DELETE": "delete"}[request.method]
            if request.method in ("POST", "PATCH"):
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
        self.cart()
        self.user_patch.stop()
        self.admin_patch.stop()
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}):
            flow = self.checkout()
            response = self.submit(flow)
            self.assertEqual(response.status_code, 303, response.get_data(as_text=True))
            self.assertEqual(self.client.get(response.location).status_code, 200)
            self.provider.tables["refunds"].append({
                "id": str(uuid4()), "profile_id": USER, "order_id": self.provider.tables["orders"][0]["id"],
                "status": "requested", "created_at": "2026-01-01T00:00:00+00:00", "amount": "5000",
            })
            history = self.client.get("/mypage?tab=orders")
            self.assertEqual(history.status_code, 200)
            self.assertIn("환불 금액 5,000원", history.get_data(as_text=True))
            self.assertIn("주문 당시 단가 1,000원", history.get_data(as_text=True))
        rest = [request for request in requests if "/rest/v1/" in request.url.path]
        self.assertTrue(rest)
        for request in rest:
            if request.headers["apikey"] == "sb_secret_fake":
                self.assertEqual(request.headers["authorization"], "Bearer sb_secret_fake")
                self.assertEqual(request.method, "PATCH")
                self.assertIn(request.url.path.rsplit("/", 1)[-1], ("orders", "product_options"))
            else:
                self.assertEqual(request.headers["apikey"], "sb_publishable_test")
                self.assertEqual(request.headers["authorization"], "Bearer fake-access")
        self.assertTrue(any(request.headers["apikey"] == "sb_secret_fake" for request in rest))
        order_queries = [request for request in rest if request.method == "GET" and request.url.path.endswith("/orders")
                         and "order_number,status,created_at,total_amount::text" in request.url.params.get("select", "")]
        refund_queries = [request for request in rest if request.method == "GET" and request.url.path.endswith("/refunds")]
        detail_queries = [request for request in rest if request.method == "GET" and request.url.path.endswith("/order_items")
                          and "owner_order:orders!inner" in request.url.params.get("select", "")]
        self.assertEqual(order_queries[-1].url.params["profile_id"], "eq." + USER)
        self.assertEqual(order_queries[-1].url.params["order"], "created_at.desc,id.desc")
        self.assertEqual(refund_queries[-1].url.params["profile_id"], "eq." + USER)
        self.assertEqual(refund_queries[-1].url.params["order"], "created_at.desc,id.desc")
        self.assertIn("refunds_order_id_fkey", refund_queries[-1].url.params["select"])
        self.assertEqual(detail_queries[-1].url.params["owner_order.profile_id"], "eq." + USER)
        self.assertIn("price::text", detail_queries[-1].url.params["select"])
        self.assertNotIn("sb_secret_fake", response.get_data(as_text=True))
