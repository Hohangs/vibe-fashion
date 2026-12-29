import os
import json
import tempfile
import time
import unittest
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from postgrest.exceptions import APIError
from supabase import create_client as real_create_client
from supabase_auth.errors import AuthApiError

from app import create_app
from app.cart_pricing import calculate_cart, format_cart_won

USER = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
PRODUCT = "10000000-0000-0000-0000-000000000001"
OPTION = "20000000-0000-0000-0000-000000000001"
OPTION_TWO = "20000000-0000-0000-0000-000000000002"
CART = "30000000-0000-0000-0000-000000000001"
OTHER_CART = "30000000-0000-0000-0000-000000000002"
TOKEN = "fake-csrf-token"


class FakeQuery:
    def __init__(self, provider, table):
        self.provider = provider
        self.table_name = table
        self.filters = []
        self.action = "select"
        self.single = False
        self.bounds = None
        self.columns = ""
        self.values = None

    def select(self, columns, **kwargs):
        self.columns = columns
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def order(self, *args, **kwargs):
        return self

    def range(self, start, end):
        self.bounds = (start, end)
        return self

    def maybe_single(self):
        self.single = True
        return self

    def insert(self, values):
        self.action, self.values = "insert", values
        return self

    def update(self, values):
        self.action, self.values = "update", values
        return self

    def delete(self):
        self.action = "delete"
        return self

    def execute(self):
        self.provider.calls.append((self.table_name, self.action, list(self.filters), self.values, self.columns))
        if self.provider.failure:
            raise self.provider.failure
        records = self.provider.tables[self.table_name]
        if self.action == "insert":
            if self.provider.insert_conflict:
                self.provider.insert_conflict = False
                records.append({"id": CART, **self.values})
                raise APIError({"code": "23505", "message": "fake duplicate"})
            if any(row["profile_id"] == self.values["profile_id"] and row["option_id"] == self.values["option_id"] for row in records):
                raise APIError({"code": "23505", "message": "fake duplicate"})
            new_id = CART if not records else "30000000-0000-0000-0000-000000000003"
            row = {"id": new_id, **self.values}
            records.append(row)
            return SimpleNamespace(data=[deepcopy(row)])
        if self.action == "update" and self.provider.update_conflict:
            self.provider.update_conflict = False
            for row in records:
                if row["profile_id"] == self.provider.user_id:
                    row["quantity"] += 1
                    break
        matches = [
            row for row in records
            if (self.table_name != "carts" or row["profile_id"] == self.provider.user_id)
            and all(str(row.get(field)) == str(value) for field, value in self.filters)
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
        count = len(matches)
        if self.bounds:
            matches = matches[self.bounds[0]:self.bounds[1] + 1]
        result = deepcopy(matches)
        if self.table_name == "carts" and "cart_option_product_fk" in self.columns:
            for row in result:
                product = next((p for p in self.provider.tables["products"] if p["id"] == row["product_id"] and p["is_active"]), None)
                option = next((o for o in self.provider.tables["product_options"] if o["id"] == row["option_id"] and product), None)
                row["product"], row["option"] = deepcopy(product), deepcopy(option)
        return SimpleNamespace(data=result, count=count)


class FakeProvider:
    def __init__(self):
        self.user_id = USER
        self.calls = []
        self.failure = None
        self.insert_conflict = False
        self.update_conflict = False
        self.tables = {
            "products": [{"id": PRODUCT, "name": "테스트 상품", "thumbnail_url": None,
                          "price": 29900, "sale_price": 0, "is_active": True}],
            "product_options": [
                {"id": OPTION, "product_id": PRODUCT, "stock": 10, "additional_price": 1000, "color": "블랙", "size": "S"},
                {"id": OPTION_TWO, "product_id": PRODUCT, "stock": 4, "additional_price": 500, "color": "화이트", "size": "M"},
            ],
            "carts": [],
        }
        self.auth = SimpleNamespace(set_session=self.set_session)

    def table(self, name):
        return FakeQuery(self, name)

    def set_session(self, access, refresh):
        self.user_id = OTHER if access == "other-access" else USER
        user = SimpleNamespace(id=self.user_id, email_confirmed_at="2026-01-01")
        return SimpleNamespace(user=user, session=SimpleNamespace(access_token=access, refresh_token=refresh))


class CartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = create_app({
            "TESTING": True, "SECRET_KEY": "test-secret", "SITE_URL": "http://localhost:5000",
            "SESSION_COOKIE_SECURE": False, "SESSION_DATABASE_PATH": os.path.join(temp.name, "sessions.sqlite3"),
            "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
        })
        self.client = self.app.test_client()
        self.provider = FakeProvider()
        self.patcher = patch("app.routes.main.get_supabase_client", return_value=self.provider)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def login(self, client=None, user=USER):
        client = client or self.client
        with client.session_transaction() as state:
            state["user"] = {"id": user, "email": "fake@example.com"}
            state["credentials"] = {"access_token": "other-access" if user == OTHER else "fake-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = TOKEN
        return client

    def add(self, option=OPTION, quantity="1", **extra):
        return self.client.post("/cart/add", data={"csrf_token": TOKEN, "option_id": option, "quantity": quantity, **extra})

    def test_requires_login_and_csrf(self):
        for method, path in (("get", "/cart"), ("post", "/cart/add"), ("patch", f"/cart/{CART}"), ("delete", f"/cart/{CART}")):
            self.assertEqual(getattr(self.client, method)(path).location, "/auth/login")
        for method in ("patch", "delete"):
            self.assertEqual(getattr(self.client, method)(f"/cart/{CART}", follow_redirects=True).status_code, 200)
        self.login()
        for method, path in (("post", "/cart/add"), ("patch", f"/cart/{CART}"), ("delete", f"/cart/{CART}")):
            self.assertEqual(getattr(self.client, method)(path).status_code, 400)
        self.assertEqual(self.provider.tables["carts"], [])

    def test_add_merge_different_options_and_reject_invalid_or_overstock(self):
        self.login()
        for quantity in ("0", "-1", "1.5", "1e2", "2147483648", ""):
            self.assertEqual(self.add(quantity=quantity).status_code, 400)
        self.assertEqual(self.add(option="invalid").status_code, 400)
        self.assertEqual(self.add(quantity="3", product_id="other", profile_id=OTHER).status_code, 200)
        self.assertEqual(self.add(quantity="2").status_code, 200)
        self.assertEqual(self.provider.tables["carts"][0]["quantity"], 5)
        self.assertEqual(self.provider.tables["carts"][0]["product_id"], PRODUCT)
        self.assertEqual(self.provider.tables["carts"][0]["profile_id"], USER)
        self.assertEqual(self.add(quantity="6").status_code, 409)
        self.assertEqual(self.provider.tables["carts"][0]["quantity"], 5)
        self.assertEqual(self.add(option=OPTION_TWO, quantity="00000000001").status_code, 200)
        self.assertEqual(len(self.provider.tables["carts"]), 2)

    def test_add_handles_duplicate_insert_and_optimistic_update_conflict(self):
        self.login()
        self.provider.insert_conflict = True
        self.assertEqual(self.add(quantity="2").status_code, 200)
        self.assertEqual(self.provider.tables["carts"][0]["quantity"], 4)
        self.provider.update_conflict = True
        self.assertEqual(self.add(quantity="2").status_code, 200)
        self.assertEqual(self.provider.tables["carts"][0]["quantity"], 7)
        self.provider.update_conflict = True
        self.assertEqual(self.add(quantity="3").status_code, 409)
        self.assertEqual(self.provider.tables["carts"][0]["quantity"], 8)

    def test_cart_totals_shipping_boundary_and_zero_price(self):
        row = {"id": CART, "product_id": PRODUCT, "option_id": OPTION, "quantity": 2,
               "product": {"id": PRODUCT, "price": 10000, "sale_price": 0, "is_active": True},
               "option": {"id": OPTION, "product_id": PRODUCT, "stock": 5, "additional_price": 500}}
        cart = calculate_cart([row])
        self.assertEqual(cart["items"][0]["unit_price"], Decimal("500"))
        self.assertEqual((cart["subtotal"], cart["shipping_fee"], cart["total"]), (Decimal("1000"), Decimal("3000"), Decimal("4000")))
        row["product"]["sale_price"] = None
        row["product"]["price"] = Decimal("24999.5")
        row["option"]["additional_price"] = 0
        cart = calculate_cart([row])
        self.assertEqual((cart["subtotal"], cart["shipping_fee"], cart["total"]), (Decimal("49999"), Decimal("3000"), Decimal("52999")))
        self.assertEqual(format_cart_won(Decimal("49999.50")), "49,999.5원")
        row["product"]["price"] = 25000
        cart = calculate_cart([row])
        self.assertEqual((cart["subtotal"], cart["shipping_fee"], cart["total"]), (Decimal("50000"), Decimal("0"), Decimal("50000")))
        row["quantity"] = 1
        row["product"]["price"] = "49999.999999999999999999999999999"
        cart = calculate_cart([row])
        self.assertEqual(cart["subtotal"], Decimal("49999.999999999999999999999999999"))
        self.assertEqual(cart["shipping_fee"], Decimal("3000"))
        self.assertEqual(cart["total"], Decimal("52999.999999999999999999999999999"))
        empty = calculate_cart([])
        self.assertEqual((empty["shipping_fee"], empty["total"], empty["can_checkout"]), (0, 0, False))

    def test_cart_statuses_patch_and_delete_update_totals(self):
        self.login()
        self.assertEqual(self.add(quantity="2").status_code, 200)
        response = self.client.get("/cart")
        self.assertEqual(response.status_code, 200)
        self.assertIn("테스트 상품", response.get_data(as_text=True))
        self.assertIn("2,000원", response.get_data(as_text=True))
        self.assertIn('href="/order/checkout"', response.get_data(as_text=True))
        result = self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "3"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["cart"]["subtotal"], "3000")
        self.assertEqual(result.json["cart"]["total"], "6000")
        self.assertIn("3,000원", result.json["html"])
        self.provider.tables["product_options"][0]["stock"] = 2
        html = self.client.get("/cart").get_data(as_text=True)
        self.assertIn("재고가 부족합니다", html)
        self.assertNotIn('href="/order/checkout"', html)
        self.assertEqual(self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "2"}).status_code, 200)
        self.provider.tables["product_options"][0]["stock"] = 0
        self.assertIn("품절된 상품", self.client.get("/cart").get_data(as_text=True))
        self.assertEqual(self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "1"}).status_code, 409)
        deleted = self.client.delete(f"/cart/{CART}", data={"csrf_token": TOKEN})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json["cart"]["shipping_fee"], "0")
        self.assertIn("장바구니가 비어 있습니다", deleted.json["html"])

    def test_hidden_product_is_unavailable_and_deletable(self):
        self.login()
        self.add()
        self.provider.tables["products"][0]["is_active"] = False
        response = self.client.get("/cart")
        self.assertIn("판매 중지 또는 조회할 수 없는 상품", response.get_data(as_text=True))
        self.assertIn("확인 불가", response.get_data(as_text=True))
        self.assertNotIn('href="/order/checkout"', response.get_data(as_text=True))
        self.assertEqual(self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "1"}).status_code, 409)
        self.assertEqual(self.client.delete(f"/cart/{CART}", data={"csrf_token": TOKEN}).status_code, 200)
        self.assertEqual(self.add().status_code, 409)

    def test_other_users_cart_is_never_updated_or_deleted(self):
        self.login()
        self.provider.tables["carts"].append({"id": OTHER_CART, "profile_id": OTHER, "product_id": PRODUCT, "option_id": OPTION, "quantity": 1})
        self.assertNotIn("테스트 상품", self.client.get("/cart").get_data(as_text=True))
        self.assertEqual(self.client.patch(f"/cart/{OTHER_CART}", data={"csrf_token": TOKEN, "quantity": "2"}).status_code, 404)
        self.assertEqual(self.client.delete(f"/cart/{OTHER_CART}", data={"csrf_token": TOKEN}).status_code, 404)
        self.assertEqual(self.provider.tables["carts"][0]["quantity"], 1)

    def test_invalid_patch_conflict_and_service_errors(self):
        self.login()
        self.add()
        for quantity in ("0", "1.5", "-1", "11"):
            self.assertIn(self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": quantity}).status_code, (400, 409))
        self.provider.update_conflict = True
        self.assertEqual(self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "2"}).status_code, 409)
        self.provider.failure = httpx.ConnectError("private-error-marker")
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            response = self.client.post("/cart/add", data={"csrf_token": TOKEN, "option_id": OPTION, "quantity": "1"})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-error-marker", response.get_data(as_text=True))
        self.assertNotIn("private-error-marker", " ".join(logs.output))

    def test_expired_session_redirects_fetch_to_login(self):
        self.login()
        with patch("app.routes.cart._restore_current_user", side_effect=AuthApiError("expired", 401, "bad_jwt")):
            response = self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "1"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/auth/login")
        with self.client.session_transaction() as state:
            self.assertNotIn("user", state)
        self.login()
        self.provider.failure = APIError({"code": "PGRST301", "message": "expired"})
        response = self.client.post("/cart/add", data={"csrf_token": TOKEN, "option_id": OPTION, "quantity": "1"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, "/auth/login")
        with self.client.session_transaction() as state:
            self.assertNotIn("user", state)

    def test_authenticated_detail_with_csrf_is_not_cached(self):
        self.login()
        response = self.client.get(f"/products/{PRODUCT}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn('name="csrf_token"', response.get_data(as_text=True))

    def test_installed_sdk_uses_user_jwt_and_actual_foreign_keys(self):
        requests = []
        rows = []
        user = {"id": USER, "aud": "authenticated", "app_metadata": {}, "user_metadata": {},
                "created_at": "2026-01-01T00:00:00Z", "email_confirmed_at": "2026-01-01T00:00:00Z",
                "email": "fake@example.com"}
        product = self.provider.tables["products"][0]
        option = self.provider.tables["product_options"][0]

        def handler(request):
            requests.append(request)
            path = request.url.path
            if path.endswith("/auth/v1/user"):
                return httpx.Response(200, json=user)
            if path.endswith("/rest/v1/products"):
                return httpx.Response(200, json=[product])
            if path.endswith("/rest/v1/product_options"):
                return httpx.Response(200, json=[option])
            if path.endswith("/rest/v1/carts"):
                if request.method == "POST":
                    rows.append({"id": CART, **json.loads(request.content)})
                    return httpx.Response(201, json=rows)
                if request.method == "PATCH":
                    rows[0].update(json.loads(request.content))
                    return httpx.Response(200, json=rows)
                if request.method == "DELETE":
                    deleted = rows[:]
                    rows.clear()
                    return httpx.Response(200, json=deleted)
                data = deepcopy(rows)
                if "cart_option_product_fk" in request.url.params.get("select", ""):
                    for row in data:
                        row["product"], row["option"] = product, option
                content_range = f"0-{len(data)-1}/{len(data)}" if data else "*/0"
                return httpx.Response(200, headers={"Content-Range": content_range}, json=data)
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        self.login()
        self.patcher.stop()
        with patch("app.supabase.create_client", side_effect=create), \
             patch("supabase_auth._sync.gotrue_client.decode_jwt", return_value={"payload": {"exp": int(time.time()) + 3600}}):
            self.assertEqual(self.add(quantity="2").status_code, 200)
            self.assertEqual(self.client.get("/cart").status_code, 200)
            self.assertEqual(self.client.patch(f"/cart/{CART}", data={"csrf_token": TOKEN, "quantity": "3"}).status_code, 200)
            self.assertEqual(self.client.delete(f"/cart/{CART}", data={"csrf_token": TOKEN}).status_code, 200)
        rest_requests = [request for request in requests if "/rest/v1/" in request.url.path]
        self.assertTrue(rest_requests)
        for request in rest_requests:
            self.assertEqual(request.headers["apikey"], "sb_publishable_test")
            self.assertEqual(request.headers["authorization"], "Bearer fake-access")
        cart_queries = [request for request in rest_requests if request.url.path.endswith("/carts")]
        self.assertTrue(all(request.url.params.get("profile_id") == "eq." + USER
                            for request in cart_queries if request.method != "POST"))
        joins = [request for request in cart_queries if "cart_option_product_fk" in request.url.params.get("select", "")]
        self.assertTrue(joins)
        self.assertIn("carts_product_id_fkey", joins[0].url.params["select"])
        self.assertIn("price::text", joins[0].url.params["select"])
        self.assertIn("additional_price::text", joins[0].url.params["select"])


if __name__ == "__main__":
    unittest.main()
