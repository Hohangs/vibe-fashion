import ipaddress
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from urllib.parse import urlsplit
from uuid import uuid4

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from postgrest.exceptions import APIError

from app.cart_pricing import _multiply_exact
from app.refunds import REFUND_CATEGORIES, refund_amount
from app.routes.auth import check_csrf
from app.routes.cart import _cart_state, _errors, _expired_response, _one, _uuid, cart_login_required
from app.supabase import get_server_supabase_client

order_bp = Blueprint("order", __name__, url_prefix="/order")
_order_errors = _errors + (sqlite3.Error, DecimalException)


def _loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _mock_enabled():
    site_host = urlsplit(current_app.config["SITE_URL"]).hostname
    request_host = urlsplit("//" + request.host).hostname
    forwarded = any(name.lower().startswith(("forwarded", "x-forwarded-")) for name in request.headers.keys())
    return (
        current_app.config["ENABLE_MOCK_PAYMENT"] is True
        and _loopback(site_host) and _loopback(request_host)
        and _loopback(request.remote_addr) and not forwarded
    )


def _snapshot(cart):
    rows = []
    for item in cart["items"]:
        product, option = item["product"], item["option"]
        rows.append({
            "cart_id": item["id"], "product_id": str(product["id"]), "option_id": str(option["id"]),
            "quantity": item["quantity"], "name": product["name"], "color": option["color"],
            "size": option["size"], "price": str(Decimal(str(product["price"]))),
            "sale_price": None if product["sale_price"] is None else str(Decimal(str(product["sale_price"]))),
            "additional_price": str(Decimal(str(option["additional_price"]))),
            "unit_price": str(item["unit_price"]),
        })
    return sorted(rows, key=lambda row: row["cart_id"])


def _valid_form(form):
    name = form.get("recipient_name", "").strip()
    phone = form.get("recipient_phone", "").strip()
    address = form.get("shipping_address", "").strip()
    memo = form.get("memo", "").strip()
    values = {"recipient_name": name, "recipient_phone": phone, "shipping_address": address, "memo": memo}
    if not name or len(name) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        return values, "수령인은 제어 문자 없이 1~100자로 입력해 주세요."
    if not re.fullmatch(r"010-[0-9]{4}-[0-9]{4}", phone):
        return values, "휴대폰 번호를 010-0000-0000 형식으로 입력해 주세요."
    if not 5 <= len(address) <= 500 or any(ord(char) < 32 or ord(char) == 127 for char in address):
        return values, "주소는 제어 문자 없이 5~500자로 입력해 주세요."
    if len(memo) > 500:
        return values, "메모는 500자 이내로 입력해 주세요."
    return values, None


def _all_items(client, order_id):
    rows = []
    while True:
        response = (
            client.table("order_items").select(
                "id,order_id,product_id,option_id,product_name,color,size,quantity,price::text", count="exact"
            ).eq("order_id", order_id).order("id").range(len(rows), len(rows) + 999).execute()
        )
        if response.count is None or (not response.data and len(rows) < response.count):
            raise ValueError("주문 상세를 모두 확인하지 못했습니다.")
        rows.extend(response.data)
        if len(rows) >= response.count:
            return rows


def _same_items(rows, snapshot, order_id):
    if len(rows) != len(snapshot):
        return False
    expected = {item["option_id"]: item for item in snapshot}
    if len(expected) != len(snapshot):
        return False
    seen = set()
    for row in rows:
        option_id = str(row["option_id"])
        item = expected.get(option_id)
        if not item or option_id in seen:
            return False
        seen.add(option_id)
        if (
            str(row["order_id"]) != order_id or str(row["product_id"]) != item["product_id"]
            or row["product_name"] != item["name"] or row["color"] != item["color"]
            or row["size"] != item["size"] or row["quantity"] != item["quantity"]
            or Decimal(str(row["price"])) != Decimal(item["unit_price"])
        ):
            return False
    return True


def _one_updated(response, expected_id):
    return (
        isinstance(response.data, list) and len(response.data) == 1
        and isinstance(response.data[0], dict) and str(response.data[0].get("id")) == expected_id
    )


def _cart_redirect(message):
    flash(message, "error")
    return redirect(url_for("cart.index"), code=303)


def _refund_redirect(message, category="error", tab="orders"):
    flash(message, category)
    return redirect(url_for("main.mypage", tab=tab), code=303)


def _existing_refunds(client, user_id, order_id):
    response = (
        client.table("refunds").select("id,profile_id,order_id,status,category,reason")
        .eq("profile_id", user_id).eq("order_id", order_id).limit(2).execute()
    )
    if not isinstance(response.data, list):
        raise ValueError("환불 신청 내역을 확인하지 못했습니다.")
    for row in response.data:
        if str(row["profile_id"]) != user_id or str(row["order_id"]) != order_id:
            raise ValueError("환불 신청 소유자를 확인하지 못했습니다.")
    return response.data


def _recoverable_refund(rows, category, reason):
    if len(rows) != 1 or rows[0]["status"] != "requested":
        return None
    row = rows[0]
    if row["category"] != category or not isinstance(row["reason"], str) or row["reason"].strip() != reason:
        return None
    return row


@order_bp.post("/<order_id>/refund")
@cart_login_required
def refund(client, user_id, order_id):
    check_csrf()
    order_id = _uuid(order_id)
    if not order_id:
        return render_template("product_error.html", message="주문을 찾을 수 없습니다."), 404
    category = request.form.get("category", "")
    reason = request.form.get("reason", "").strip()
    if category not in REFUND_CATEGORIES or not reason or len(reason) > 1000 or any(
        (ord(char) < 32 and char not in "\n\r\t") or ord(char) == 127 for char in reason
    ):
        return _refund_redirect("환불 사유와 1~1000자의 상세 사유를 확인해 주세요.")
    rpc_started = False
    try:
        order = _one(
            client.table("orders").select("id,profile_id,status,total_amount::text,shipping_fee::text")
            .eq("id", order_id).eq("profile_id", user_id)
        )
        if not order or str(order["id"]) != order_id or str(order["profile_id"]) != user_id:
            return render_template("product_error.html", message="주문을 찾을 수 없습니다."), 404
        if order["status"] != "delivered":
            return _refund_redirect("배송 완료된 주문만 신청할 수 있습니다. 이미 신청된 주문인지 확인해 주세요.")
        refund_amount(order["total_amount"], order["shipping_fee"], category)
        existing = _existing_refunds(client, user_id, order_id)
        if existing and not _recoverable_refund(existing, category, reason):
            return _refund_redirect("기존 환불 신청이 있거나 사유가 다릅니다. 환불 내역을 확인해 주세요.", tab="refunds")
        admin = get_server_supabase_client()
        if not existing:
            try:
                inserted = client.table("refunds").insert({
                    "profile_id": user_id, "order_id": order_id, "category": category, "reason": reason,
                }).execute()
                if not isinstance(inserted.data, list):
                    raise ValueError("환불 신청 저장 결과를 확인하지 못했습니다.")
                existing = inserted.data
            except APIError as exc:
                if exc.code != "23505":
                    raise
                existing = _existing_refunds(client, user_id, order_id)
        saved = _recoverable_refund(existing, category, reason)
        if not saved or str(saved["profile_id"]) != user_id or str(saved["order_id"]) != order_id:
            return _refund_redirect("기존 환불 신청을 확인해 주세요. 중복 신청은 할 수 없습니다.", tab="refunds")
        refund_id = _uuid(str(saved["id"]))
        if not refund_id:
            raise ValueError("환불 신청 식별자를 확인하지 못했습니다.")
        rpc_started = True
        result = admin.rpc("submit_refund_request", {
            "p_order_id": order_id, "p_profile_id": user_id, "p_refund_id": refund_id,
        }).execute()
        data = result.data
        if (
            not isinstance(data, dict) or str(data.get("order_id")) != order_id
            or str(data.get("refund_id")) != refund_id or data.get("status") != "refund_requested"
        ):
            raise ValueError("환불 신청 처리 결과를 확인하지 못했습니다.")
        amount = Decimal(str(data["amount"]))
        if not amount.is_finite() or amount < 0:
            raise ValueError("환불 금액을 확인하지 못했습니다.")
        return _refund_redirect("실습용 환불 신청이 완료되었습니다. 실제 환불은 이루어지지 않습니다.", "success", "refunds")
    except _order_errors as exc:
        if not rpc_started:
            expired = _expired_response(exc)
            if expired is not None:
                return expired
        current_app.logger.warning("환불 신청 처리 실패: %s", type(exc).__name__)
        return _refund_redirect(
            "환불 신청 결과를 확인하지 못했습니다. 환불 내역을 확인하고 미완료 신청은 같은 사유로 복구해 주세요.",
            tab="refunds",
        )


@order_bp.get("/checkout")
@cart_login_required
def checkout(client, user_id):
    try:
        cart = _cart_state(client, user_id)
        if not cart["can_checkout"]:
            return _cart_redirect("장바구니가 비었거나 주문할 수 없는 상품이 있습니다. 상품과 재고를 확인해 주세요.")
        flow = current_app.session_interface.create_flow(
            "order", {"user_id": user_id, "sid": session.sid, "snapshot": _snapshot(cart)}, lifetime=1800
        )
    except _order_errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("주문서 조회 실패: %s", type(exc).__name__)
        return render_template("product_error.html", message="주문서를 불러오지 못했습니다. 다시 시도해 주세요."), 503
    return render_template("order_checkout.html", cart=cart, flow=flow, values={}, error=None, enabled=_mock_enabled())


@order_bp.post("/create")
@cart_login_required
def create(client, user_id):
    check_csrf()
    if not _mock_enabled():
        return render_template("product_error.html", message="모의 결제는 허용된 로컬 실습 환경에서만 사용할 수 있습니다."), 403
    values, error = _valid_form(request.form)
    flow_id = request.form.get("submission_id", "")
    try:
        flow = current_app.session_interface.get_flow(flow_id, "order")
        if not flow or flow.get("user_id") != user_id or flow.get("sid") != session.sid:
            return _cart_redirect("주문 요청이 만료되었거나 이미 처리되었습니다. 주문서를 다시 확인해 주세요.")
        cart = _cart_state(client, user_id)
        if not cart["can_checkout"] or _snapshot(cart) != flow["snapshot"]:
            return _cart_redirect("장바구니, 가격 또는 옵션이 변경되었습니다. 다시 확인해 주세요.")
        if error:
            return render_template("order_checkout.html", cart=cart, flow=flow_id, values=values, error=error, enabled=True), 400
        flow = current_app.session_interface.get_flow(flow_id, "order", consume=True)
        if not flow or flow.get("user_id") != user_id or flow.get("sid") != session.sid:
            return _cart_redirect("주문 요청이 만료되었거나 이미 처리되었습니다. 주문서를 다시 확인해 주세요.")
        admin = get_server_supabase_client()
        order_number = datetime.now(timezone.utc).strftime("%Y%m%d") + "-" + uuid4().hex.upper()
        if not current_app.session_interface.claim_order(user_id, order_number):
            return render_template("product_error.html", message="처리 중이거나 확인이 필요한 주문이 있습니다. 관리자 확인 전에는 다시 주문하지 마세요."), 409
    except _order_errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("주문 준비 실패: %s", type(exc).__name__)
        return render_template("product_error.html", message="주문을 준비하지 못했습니다. 설정과 장바구니를 확인해 주세요."), 503

    attempted_write = False
    try:
        cart = _cart_state(client, user_id)
        if not cart["can_checkout"] or _snapshot(cart) != flow["snapshot"]:
            current_app.session_interface.release_order(user_id, order_number)
            return _cart_redirect("장바구니, 가격 또는 옵션이 변경되었습니다. 다시 확인해 주세요.")

        attempted_write = True
        result = client.table("orders").insert({
            "profile_id": user_id, "order_number": order_number,
            "shipping_address": values["shipping_address"], "recipient_name": values["recipient_name"],
            "recipient_phone": values["recipient_phone"],
        }).execute()
        if not isinstance(result.data, list) or len(result.data) != 1 or not isinstance(result.data[0], dict):
            raise ValueError("주문 생성 결과를 확인하지 못했습니다.")
        order_id = _uuid(str(result.data[0].get("id")))
        if not order_id:
            raise ValueError("주문 식별자를 확인하지 못했습니다.")
        details = [{
            "order_id": order_id, "product_id": item["product_id"], "option_id": item["option_id"],
            "product_name": item["name"], "color": item["color"], "size": item["size"],
            "quantity": item["quantity"], "price": item["unit_price"],
        } for item in flow["snapshot"]]
        inserted = client.table("order_items").insert(details).execute()
        if not isinstance(inserted.data, list) or len(inserted.data) != len(details):
            raise ValueError("주문 상세 저장 결과를 확인하지 못했습니다.")

        order = _one(client.table("orders").select(
            "id,profile_id,order_number,status,total_amount::text,shipping_fee::text,payment_key,"
            "shipping_address,recipient_name,recipient_phone"
        ).eq("id", order_id).eq("profile_id", user_id))
        order_items = _all_items(client, order_id)
        cart = _cart_state(client, user_id)
        if (
            not order or str(order["id"]) != order_id or str(order["profile_id"]) != user_id
            or order["order_number"] != order_number or order["status"] != "pending"
            or order["payment_key"] is not None or Decimal(str(order["total_amount"])) != 0
            or Decimal(str(order["shipping_fee"])) != 0
            or any(order[key] != values[key] for key in ("shipping_address", "recipient_name", "recipient_phone"))
            or not cart["can_checkout"] or _snapshot(cart) != flow["snapshot"]
            or not _same_items(order_items, flow["snapshot"], order_id)
        ):
            raise ValueError("주문과 장바구니를 대조하지 못했습니다.")

        for item in cart["items"]:
            option = item["option"]
            stock = option["stock"]
            updated = (
                admin.table("product_options").update({"stock": stock - item["quantity"]})
                .eq("id", str(option["id"])).eq("product_id", str(option["product_id"])).eq("stock", stock)
                .eq("color", option["color"]).eq("size", option["size"])
                .eq("additional_price", str(option["additional_price"])).execute()
            )
            if not _one_updated(updated, str(option["id"])):
                raise ValueError("재고 변경 결과를 확인하지 못했습니다.")
        updated = (
            admin.table("orders").update({"total_amount": str(cart["total"]), "shipping_fee": str(cart["shipping_fee"])})
            .eq("id", order_id).eq("profile_id", user_id).eq("status", "pending")
            .eq("total_amount", "0").eq("shipping_fee", "0").execute()
        )
        if not _one_updated(updated, order_id):
            raise ValueError("주문 금액 저장 결과를 확인하지 못했습니다.")
        for item in flow["snapshot"]:
            deleted = (
                client.table("carts").delete().eq("id", item["cart_id"]).eq("profile_id", user_id)
                .eq("product_id", item["product_id"]).eq("option_id", item["option_id"])
                .eq("quantity", item["quantity"]).execute()
            )
            if not _one_updated(deleted, item["cart_id"]):
                raise ValueError("장바구니 삭제 결과를 확인하지 못했습니다.")
        paid = (
            admin.table("orders").update({"status": "paid", "paid_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", order_id).eq("profile_id", user_id).eq("status", "pending")
            .eq("total_amount", str(cart["total"])).eq("shipping_fee", str(cart["shipping_fee"])).execute()
        )
        if not _one_updated(paid, order_id):
            raise ValueError("결제 상태 변경 결과를 확인하지 못했습니다.")
        current_app.session_interface.release_order(user_id, order_number)
        return redirect(url_for("order.complete", order_id=order_id), code=303)
    except _order_errors as exc:
        current_app.logger.warning("모의 주문 처리 중단: %s (주문번호 %s)", type(exc).__name__, order_number)
        if not attempted_write:
            current_app.session_interface.release_order(user_id, order_number)
            return render_template("product_error.html", message="주문을 시작하지 못했습니다. 다시 확인해 주세요."), 503
        return render_template(
            "product_error.html",
            message=f"주문 {order_number} 처리 결과를 확인해야 합니다. 일부 단계가 반영되었을 수 있으니 다시 주문하지 말고 관리자에게 문의해 주세요.",
        ), 503


@order_bp.get("/complete/<order_id>")
@cart_login_required
def complete(client, user_id, order_id):
    order_id = _uuid(order_id)
    if not order_id:
        return render_template("product_error.html", message="주문을 찾을 수 없습니다."), 404
    try:
        order = _one(client.table("orders").select(
            "id,profile_id,order_number,status,total_amount::text,shipping_fee::text,"
            "shipping_address,recipient_name,recipient_phone"
        ).eq("id", order_id).eq("profile_id", user_id).eq("status", "paid"))
        if not order or str(order["profile_id"]) != user_id or order["status"] != "paid":
            return render_template("product_error.html", message="주문을 찾을 수 없습니다."), 404
        items = _all_items(client, order_id)
        if not items:
            raise ValueError("주문 상세가 없습니다.")
        for item in items:
            if str(item["order_id"]) != order_id or not isinstance(item["quantity"], int) or item["quantity"] < 1:
                raise ValueError("주문 상세를 확인하지 못했습니다.")
            price = Decimal(str(item["price"]))
            if not price.is_finite() or price < 0:
                raise ValueError("주문 가격을 확인하지 못했습니다.")
            item["subtotal"] = _multiply_exact(price, item["quantity"])
    except _order_errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("주문 완료 조회 실패: %s", type(exc).__name__)
        return render_template("product_error.html", message="주문을 불러오지 못했습니다."), 503
    return render_template("order_complete.html", order=order, items=items)
