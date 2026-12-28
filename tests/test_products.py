import unittest
import os
import tempfile
from unittest.mock import MagicMock, call, patch

import httpx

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
            {"name": "일반 상품", "price": 39900, "sale_price": None,
             "thumbnail_url": "https://example.com/image.jpg", "categories": {"name": "하의"}},
            {"name": "할인 상품", "price": 29900, "sale_price": 19900,
             "thumbnail_url": None, "categories": None},
            {"name": "무료 상품", "price": 1000, "sale_price": 0,
             "thumbnail_url": "https://example.com/missing.jpg", "categories": None},
            {"name": "네 번째 상품", "price": 45900, "sale_price": None,
             "thumbnail_url": "https://example.com/fourth.jpg", "categories": None},
        ]

        response = self.client.get("/")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        get_client.return_value.table.assert_called_once_with("products")
        query.assert_has_calls([
            call.select("id,name,price,sale_price,thumbnail_url,categories(name)"),
            call.eq("is_active", True),
            call.eq("is_featured", True),
            call.order("created_at", desc=True),
            call.order("id"),
            call.limit(4),
            call.execute(),
        ])
        self.assertEqual(html.count('class="product-card"'), 4)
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
