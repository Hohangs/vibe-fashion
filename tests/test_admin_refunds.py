import json
import os
import tempfile
import unittest
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from supabase import create_client as real_create_client

from app import create_app
from app.refunds import refund_amount


ADMIN = "00000000-0000-0000-0000-000000000001"
OWNER = "00000000-0000-0000-0000-000000000002"
OTHER = "00000000-0000-0000-0000-000000000003"
REFUND = "30000000-0000-0000-0000-000000000001"
MISSING = "30000000-0000-0000-0000-000000000099"
ORDER = "40000000-0000-0000-0000-000000000001"
CSRF = "test-csrf"


class AdminRefundTests(unittest.TestCase):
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
        user = SimpleNamespace(id=ADMIN, email_confirmed_at="2026-01-01")
        credentials = SimpleNamespace(access_token="fake-access", refresh_token="fake-refresh")
        self.user_client.auth.set_session.return_value = SimpleNamespace(user=user, session=credentials)
        self.profile_query = self.user_client.table.return_value.select.return_value.eq.return_value.maybe_single.return_value
        self.profile_query.execute.return_value = SimpleNamespace(data={"id": ADMIN, "role": "admin"})
        self.user_patch = patch("app.routes.main.get_supabase_client", return_value=self.user_client)
        self.user_patch.start()
        self.addCleanup(self.user_patch.stop)
        self.order = {"id": ORDER, "profile_id": OWNER, "status": "refund_requested",
                      "order_number": "ORDER-1", "total_amount": "15000", "shipping_fee": "3000"}
        self.refund = {"id": REFUND, "order_id": ORDER, "profile_id": OWNER, "status": "requested",
                       "category": "단순변심", "reason": "<script>사유</script>", "amount": "12000",
                       "admin_memo": None, "created_at": "2026-01-01T00:00:00+00:00"}
        self.refunds = [self.refund]
        self.calls = []
        self.db_admin = True
        self.fail_middle = False
        self.fail_rpc = False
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
            state["user"] = {"id": ADMIN}
            state["credentials"] = {"access_token": "fake-access", "refresh_token": "fake-refresh"}
            state["csrf_token"] = CSRF

    def handle_request(self, request):
        self.calls.append(request)
        path = request.url.path.removeprefix("/rest/v1/")
        if path == "refunds":
            status = request.url.params.get("status", "")
            rows = [deepcopy(row) for row in self.refunds if (
                row["status"] == "requested" if status == "eq.requested" else row["status"] in ("approved", "rejected")
            )]
            for row in rows:
                row["parent_order"] = {"order_number": self.order["order_number"],
                                       "total_amount": self.order["total_amount"], "status": self.order["status"]}
            offset = int(request.url.params.get("offset", "0"))
            limit = int(request.url.params.get("limit", "1000"))
            page = rows[offset:offset + limit]
            header = f"{offset}-{offset + len(page) - 1}/{len(rows)}" if page else f"*/{len(rows)}"
            return httpx.Response(200, headers={"Content-Range": header}, json=page)
        if path != "rpc/decide_refund":
            raise AssertionError("Unexpected mocked request")
        body = json.loads(request.content)

        def error(code):
            return httpx.Response(400, json={"code": code, "message": "private-error-marker"})

        if self.fail_rpc:
            return error("XX001")
        if not self.db_admin or body["p_admin_id"] != ADMIN:
            return error("V0403")
        if body["p_refund_id"] != self.refund["id"]:
            return error("V0404")
        if (self.refund["profile_id"] != self.order["profile_id"] or self.refund["order_id"] != self.order["id"]
                or self.refund["status"] != "requested" or self.order["status"] != "refund_requested"
                or len([row for row in self.refunds if row["order_id"] == ORDER]) != 1
                or Decimal(self.refund["amount"]) != refund_amount(
                    self.order["total_amount"], self.order["shipping_fee"], self.refund["category"])):
            return error("V0409")
        next_refund = deepcopy(self.refund)
        next_order = deepcopy(self.order)
        next_refund.update(status=body["p_decision"], admin_memo=body["p_admin_memo"])
        if self.fail_middle:
            return error("XX001")
        next_order["status"] = "refunded" if body["p_decision"] == "approved" else "delivered"
        self.refund.update(next_refund)
        self.order.update(next_order)
        return httpx.Response(200, json={"refund_id": self.refund["id"], "status": self.refund["status"]})

    def post(self, action, refund_id=REFUND, **fields):
        return self.client.post(f"/admin/refunds/{refund_id}/{action}", data={"csrf_token": CSRF, **fields})

    def test_auth_csrf_and_revocation_block_privileged_calls(self):
        self.assertEqual(self.client.get("/admin/refunds").location, "/auth/login")
        self.assertEqual(self.post("approve").location, "/auth/login")
        self.assertEqual(self.calls, [])
        self.login()
        self.profile_query.execute.return_value.data["role"] = "customer"
        self.assertEqual(self.client.get("/admin/refunds").status_code, 403)
        self.assertEqual(self.post("approve").status_code, 403)
        self.assertEqual(self.calls, [])
        self.profile_query.execute.return_value.data["role"] = "admin"
        self.assertEqual(self.client.post(f"/admin/refunds/{REFUND}/reject", data={"admin_memo": "사유"}).status_code, 400)
        self.assertEqual(self.calls, [])
        self.db_admin = False
        self.assertEqual(self.post("approve").status_code, 403)
        self.assertEqual(self.refund["status"], "requested")

    def test_list_tabs_amounts_and_escaped_reason(self):
        self.login()
        page = self.client.get("/admin/refunds")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("ORDER-1", html)
        self.assertIn("15,000원", html)
        self.assertIn("12,000원", html)
        self.assertIn("&lt;script&gt;사유&lt;/script&gt;", html)
        self.assertIn(f"/admin/refunds/{REFUND}/approve", html)
        self.assertNotIn("sb_secret_fake", html)
        self.assertEqual(self.calls[-1].url.params["status"], "eq.requested")
        self.assertEqual(self.calls[-1].headers["apikey"], "sb_secret_fake")
        self.order["status"] = "delivered"
        incomplete = self.client.get("/admin/refunds").get_data(as_text=True)
        self.assertIn("신청이 미완료", incomplete)
        self.assertNotIn(f"/admin/refunds/{REFUND}/approve", incomplete)
        self.refund.update(status="rejected", admin_memo="<b>반려 사유</b>")
        completed = self.client.get("/admin/refunds?tab=completed").get_data(as_text=True)
        self.assertIn("&lt;b&gt;반려 사유&lt;/b&gt;", completed)
        self.assertIn("반려됨", completed)
        self.assertNotIn(f"/admin/refunds/{REFUND}/approve", completed)
        self.assertEqual(self.client.get("/admin/refunds?tab=invalid").status_code, 400)

    def test_approval_and_rejection_use_one_rpc_with_server_admin_identity(self):
        self.login()
        result = self.post("approve", order_id="attacker", admin_id=OTHER, amount="999999")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.refund["status"], "approved")
        self.assertEqual(self.order["status"], "refunded")
        request = self.calls[-1]
        self.assertTrue(request.url.path.endswith("/rpc/decide_refund"))
        self.assertEqual(json.loads(request.content), {
            "p_refund_id": REFUND, "p_admin_id": ADMIN, "p_decision": "approved", "p_admin_memo": None,
        })
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.post("approve").status_code, 409)
        self.assertEqual(self.order["status"], "refunded")
        self.refund.update(status="requested", admin_memo=None)
        self.order["status"] = "refund_requested"
        result = self.post("reject", admin_memo="  사유 확인  ")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.refund["status"], "rejected")
        self.assertEqual(self.refund["admin_memo"], "사유 확인")
        self.assertEqual(self.order["status"], "delivered")
        self.assertEqual(json.loads(self.calls[-1].content)["p_admin_memo"], "사유 확인")

    def test_bad_input_mismatched_owner_amount_and_intermediate_failure(self):
        self.login()
        for memo in ("", "  \t\n ", "x" * 501, "bad\x00memo"):
            self.assertEqual(self.post("reject", admin_memo=memo).status_code, 400)
        self.assertEqual(self.post("approve", refund_id="invalid").status_code, 404)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.post("approve", refund_id=MISSING).status_code, 404)
        self.refund["profile_id"] = OTHER
        self.assertEqual(self.post("approve").status_code, 409)
        self.refund["profile_id"] = OWNER
        self.refund["amount"] = "0"
        self.assertEqual(self.post("approve").status_code, 409)
        self.refund["amount"] = "12000"
        self.order["status"] = "delivered"
        self.assertEqual(self.post("approve").status_code, 409)
        self.order["status"] = "refund_requested"
        self.refunds.append({**self.refund, "id": MISSING})
        self.assertEqual(self.post("approve").status_code, 409)
        self.refunds.pop()
        self.fail_middle = True
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            self.assertEqual(self.post("reject", admin_memo="사유").status_code, 503)
        self.assertEqual(self.refund["status"], "requested")
        self.assertEqual(self.order["status"], "refund_requested")
        self.assertNotIn("private-error-marker", " ".join(logs.output))

    def test_shipping_included_and_legitimate_zero_amount(self):
        self.login()
        self.refund.update(category="상품불량", amount="15000")
        self.assertEqual(self.post("approve").status_code, 200)
        self.refund.update(category="기타", amount="0", status="requested")
        self.order.update(total_amount="3000", shipping_fee="3000", status="refund_requested")
        self.assertEqual(self.post("approve").status_code, 200)


if __name__ == "__main__":
    unittest.main()
