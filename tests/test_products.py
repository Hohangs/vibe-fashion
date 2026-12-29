import unittest
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import httpx
from supabase import create_client as real_create_client

from app import create_app
from app.supabase import SupabaseConfigurationError, get_supabase_client


class ProductTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "SITE_URL": "http://localhost:5000",
            "SESSION_COOKIE_SECURE": False,
            "SESSION_DATABASE_PATH": os.path.join(temporary.name, "sessions.sqlite3"),
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
        })
        self.client = self.app.test_client()

    @patch("app.routes.main.get_supabase_client")
    def test_featured_products_and_prices(self, get_client):
        query = MagicMock()
        get_client.return_value.table.return_value = query
        for method in ("select", "eq", "order", "limit"):
            getattr(query, method).return_value = query
        query.execute.return_value.data = [
            {"id": "00000000-0000-0000-0000-000000000001", "name": "일반 상품", "price": 39900, "sale_price": None,
             "thumbnail_url": "https://example.com/image.jpg", "categories": {"name": "하의"}},
            {"id": "00000000-0000-0000-0000-000000000002", "name": "할인 상품", "price": 29900, "sale_price": 19900,
             "thumbnail_url": None, "categories": None},
            {"id": "00000000-0000-0000-0000-000000000003", "name": "무료 상품", "price": 1000, "sale_price": 0,
             "thumbnail_url": "https://example.com/missing.jpg", "categories": None},
            {"id": "00000000-0000-0000-0000-000000000004", "name": "네 번째 상품", "price": 45900, "sale_price": None,
             "thumbnail_url": "https://example.com/fourth.jpg", "categories": None},
        ]

        response = self.client.get("/")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        get_client.return_value.table.assert_called_once_with("products")
        query.assert_has_calls([
            call.select("id,name,price::text,sale_price::text,thumbnail_url,categories(name)"),
            call.eq("is_active", True),
            call.eq("is_featured", True),
            call.order("created_at", desc=True),
            call.order("id"),
            call.limit(4),
            call.execute(),
        ])
        self.assertEqual(html.count('class="product-card"'), 4)
        for number in range(1, 5):
            self.assertIn(f'href="/products/00000000-0000-0000-0000-00000000000{number}"', html)
        self.assertEqual(html.count(">정가</span>"), 4)
        self.assertEqual(html.count(">판매가</span>"), 4)
        self.assertIn("39,900원", html)
        self.assertIn('<del class="original-price">29,900원</del>', html)
        self.assertIn('<span class="sale-price">19,900원</span>', html)
        self.assertIn('<span class="sale-price">0원</span>', html)
        self.assertIn('src="https://example.com/image.jpg"', html)
        self.assertIn('src="/static/images/product-placeholder.svg"', html)
        self.assertIn("this.onerror=null;this.src=", html)
        placeholder = self.client.get("/static/images/product-placeholder.svg")
        self.assertEqual(placeholder.status_code, 200)
        placeholder.close()

    def product_provider(self, product=None, options=()):
        provider = MagicMock()
        products, option_query = MagicMock(), MagicMock()
        for query in (products, option_query):
            for method in ("select", "eq", "order", "range", "maybe_single"):
                getattr(query, method).return_value = query
        products.execute.return_value = SimpleNamespace(data=product) if product is not None else None
        option_query.execute.return_value = SimpleNamespace(data=list(options), count=len(options))
        provider.table.side_effect = lambda name: products if name == "products" else option_query
        return provider, products, option_query

    def test_detail_displays_distinct_colors_and_sale_prices(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        product = {"id": product_id, "name": "테스트 상품", "description": "상품 설명",
                   "thumbnail_url": None, "price": 29900, "sale_price": 0}
        provider, products, options = self.product_provider(product, [
            {"color": "블랙"}, {"color": "화이트"}, {"color": "블랙"},
        ])
        with patch("app.routes.main.get_supabase_client", return_value=provider):
            response = self.client.get(f"/products/{product_id}")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("테스트 상품", html)
        self.assertIn("상품 설명", html)
        self.assertIn("<del>29,900원</del>", html)
        self.assertIn('class="sale-price">0원</dd>', html)
        self.assertIn('src="/static/images/product-placeholder.svg"', html)
        self.assertIn("this.onerror=null;this.src=", html)
        self.assertEqual(html.count('value="블랙"'), 1)
        self.assertEqual(html.count('value="화이트"'), 1)
        self.assertIn(f'data-sizes-url="/api/products/{product_id}/sizes"', html)
        self.assertIn('data-base-price="0"', html)
        self.assertIn('action="/cart/add" method="post"', html)
        products.eq.assert_any_call("id", product_id)
        products.eq.assert_any_call("is_active", True)
        options.eq.assert_any_call("product_id", product_id)

        product["sale_price"] = None
        with patch("app.routes.main.get_supabase_client", return_value=provider):
            html = self.client.get(f"/products/{product_id}").get_data(as_text=True)
        self.assertNotIn("<del>", html)
        self.assertIn('class="sale-price">29,900원</dd>', html)
        self.assertIn('data-base-price="29900"', html)

    def test_sizes_filter_sort_and_include_sold_out_and_additional_price(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        product = {"id": product_id}
        rows = [
            {"id": "four", "size": "XL", "stock": 2, "additional_price": 0},
            {"id": "two", "size": "M", "stock": 0, "additional_price": 500},
            {"id": "five", "size": "XS", "stock": 10, "additional_price": 1000},
            {"id": "three", "size": "L", "stock": 15, "additional_price": 0},
            {"id": "one", "size": "S", "stock": 1, "additional_price": 0},
        ]
        provider, products, options = self.product_provider(product, rows)
        with patch("app.routes.main.get_supabase_client", return_value=provider):
            response = self.client.get(f"/api/products/{product_id}/sizes", query_string={"color": "블랙"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["size"] for row in response.json], ["S", "M", "L", "XL", "XS"])
        self.assertEqual(response.json[1], {"option_id": "two", "size": "M", "stock": 0, "additional_price": 500})
        products.eq.assert_any_call("is_active", True)
        options.eq.assert_any_call("product_id", product_id)
        options.eq.assert_any_call("color", "블랙")

    def test_detail_and_api_missing_inactive_and_invalid_product(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        provider, products, options = self.product_provider()
        with patch("app.routes.main.get_supabase_client", return_value=provider) as factory:
            self.assertEqual(self.client.get("/products/not-a-uuid").status_code, 404)
            invalid_api = self.client.get("/api/products/not-a-uuid/sizes?color=블랙")
            self.assertEqual(invalid_api.status_code, 404)
            self.assertIn("error", invalid_api.json)
            factory.assert_not_called()
            page = self.client.get(f"/products/{product_id}")
            api = self.client.get(f"/api/products/{product_id}/sizes?color=블랙")
        self.assertEqual(page.status_code, 404)
        self.assertIn("상품을 찾을 수 없거나", page.get_data(as_text=True))
        self.assertEqual(api.status_code, 404)
        self.assertIn("error", api.json)
        products.eq.assert_any_call("is_active", True)
        options.execute.assert_not_called()

    def test_sizes_reject_missing_or_ambiguous_color_and_allow_no_matches(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        provider, _, _ = self.product_provider({"id": product_id})
        with patch("app.routes.main.get_supabase_client", return_value=provider) as factory:
            for query in ("", "?color=", "?color=+&color=black"):
                response = self.client.get(f"/api/products/{product_id}/sizes{query}")
                self.assertEqual(response.status_code, 400)
                self.assertIn("색상", response.json["error"])
            factory.assert_not_called()
            response = self.client.get(f"/api/products/{product_id}/sizes?color=black")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, [])

    def test_detail_without_options_disables_color_selection(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        product = {"id": product_id, "name": "상품", "description": None, "thumbnail_url": None,
                   "price": 1000, "sale_price": None}
        provider, _, _ = self.product_provider(product)
        with patch("app.routes.main.get_supabase_client", return_value=provider):
            page = self.client.get(f"/products/{product_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("현재 선택할 수 있는 색상이 없습니다.", page.get_data(as_text=True))
        self.assertIn('name="color" class="form-select" disabled', page.get_data(as_text=True))

    def test_options_are_paginated_and_errors_are_visible(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        product = {"id": product_id, "name": "상품", "description": None, "thumbnail_url": None,
                   "price": 1000, "sale_price": None}
        provider, _, options = self.product_provider(product)
        options.execute.side_effect = [
            SimpleNamespace(data=[{"color": "블랙"}, {"color": "화이트"}], count=3),
            SimpleNamespace(data=[{"color": "베이지"}], count=3),
        ]
        with patch("app.routes.main.get_supabase_client", return_value=provider):
            response = self.client.get(f"/products/{product_id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn('value="베이지"', response.get_data(as_text=True))
        options.range.assert_has_calls([call(0, 999), call(2, 1001)])

        options.execute.side_effect = [SimpleNamespace(data=[{"color": "블랙"}], count=2),
                                       SimpleNamespace(data=[], count=2)]
        with patch("app.routes.main.get_supabase_client", return_value=provider), self.assertLogs(self.app.logger, level="ERROR"):
            self.assertEqual(self.client.get(f"/products/{product_id}").status_code, 503)

        options.execute.side_effect = httpx.ConnectError("private-error-marker")
        with patch("app.routes.main.get_supabase_client", return_value=provider):
            with self.assertLogs(self.app.logger, level="ERROR") as logs:
                page = self.client.get(f"/products/{product_id}")
                api = self.client.get(f"/api/products/{product_id}/sizes?color=black")
        self.assertEqual(page.status_code, 503)
        self.assertEqual(api.status_code, 503)
        self.assertIn("상품을 불러오지 못했습니다", page.get_data(as_text=True))
        self.assertIn("사이즈를 불러오지 못했습니다", api.json["error"])
        self.assertNotIn("private-error-marker", page.get_data(as_text=True))
        self.assertNotIn("private-error-marker", " ".join(logs.output))

    def test_installed_sdk_product_queries_with_mocked_transport(self):
        product_id = "00000000-0000-0000-0000-000000000001"
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/products"):
                return httpx.Response(200, json=[{
                    "id": product_id, "name": "상품", "description": "설명",
                    "thumbnail_url": None, "price": "1000.25", "sale_price": None,
                }])
            if request.url.path.endswith("/product_options"):
                if request.url.params.get("color"):
                    rows = [{"id": "option-1", "size": "S", "stock": 3, "additional_price": "0.75"}]
                else:
                    rows = [{"color": "블랙"}, {"color": "블랙"}]
                return httpx.Response(200, headers={"Content-Range": f"0-{len(rows)-1}/{len(rows)}"}, json=rows)
            raise AssertionError("Unexpected mocked API request")

        http_client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(http_client.close)

        def create(url, key, options):
            options.httpx_client = http_client
            return real_create_client(url, key, options)

        with patch("app.supabase.create_client", side_effect=create):
            page = self.client.get(f"/products/{product_id}")
            api = self.client.get(f"/api/products/{product_id}/sizes", query_string={"color": "블랙"})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(api.status_code, 200)
        self.assertIn("1,000.25원", page.get_data(as_text=True))
        self.assertEqual(api.json[0]["option_id"], "option-1")
        self.assertEqual(api.json[0]["additional_price"], "0.75")
        option_requests = [request for request in requests if request.url.path.endswith("/product_options")]
        product_requests = [request for request in requests if request.url.path.endswith("/products")]
        self.assertTrue(all(request.url.params["is_active"] == "eq.true" for request in product_requests))
        self.assertEqual(option_requests[1].url.params["product_id"], "eq." + product_id)
        self.assertEqual(option_requests[1].url.params["color"], "eq.블랙")
        self.assertIn("additional_price::text", option_requests[1].url.params["select"])
        self.assertTrue(all("price::text" in request.url.params["select"] for request in product_requests))
        self.assertIn("count=exact", option_requests[1].headers["prefer"])
        self.assertEqual(option_requests[1].headers["apikey"], "sb_publishable_test")

    @patch("app.routes.main.get_supabase_client")
    def test_connection_failure_is_visible_without_leaking_error(self, get_client):
        get_client.side_effect = httpx.ConnectError("private-error-marker")
        with self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.client.get("/")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("상품을 불러오지 못했습니다", html)
        self.assertNotIn('class="product-card"', html)
        self.assertNotIn("private-error-marker", html)
        self.assertNotIn("private-error-marker", " ".join(logs.output))

    @patch("app.supabase.create_client")
    def test_secret_keys_are_rejected(self, create_client):
        self.app.config["SUPABASE_PUBLISHABLE_KEY"] = "sb_secret_test"
        with self.app.app_context(), self.assertRaises(SupabaseConfigurationError):
            get_supabase_client()
        create_client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
