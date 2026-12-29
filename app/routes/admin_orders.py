import re
from decimal import DecimalException

from flask import Blueprint, current_app, jsonify, render_template, request

from app.order_status import NEXT_ORDER_STATUSES, ORDER_STATUSES
from app.routes.cart import _errors, _one, _uuid
from app.routes.main import _history_date, _history_rows
from app.supabase import get_server_supabase_client


admin_orders_bp = Blueprint("orders", __name__, url_prefix="/orders")
_page_size = 20
_customer = "customer:profiles!orders_profile_id_fkey"
_list_fields = f"id,order_number,created_at,total_amount::text,status,{_customer}(email)"
_detail_fields = (
    "id,order_number,created_at,total_amount::text,shipping_fee::text,status,"
    f"recipient_name,recipient_phone,shipping_address,{_customer}(email,created_at)"
)


def _failure(message, status):
    return render_template("auth/error.html", message=message), status


@admin_orders_bp.get("")
def index():
    search = request.args.get("q", "").strip()
    status = request.args.get("status", "all")
    page_text = request.args.get("page", "1")
    if (len(search) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in search)
            or status not in ("all", *ORDER_STATUSES)
            or not re.fullmatch(r"[0-9]{1,6}", page_text) or int(page_text) < 1):
        return _failure("검색 조건을 확인해 주세요.", 400)
    page = int(page_text)
    offset = (page - 1) * _page_size
    try:
        client = get_server_supabase_client()
        query = client.table("orders").select(_list_fields, count="exact")
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "\\%")
            query = query.ilike("order_number", f"%{escaped}%")
        if status != "all":
            query = query.eq("status", status)
        response = query.order("created_at", desc=True).order("id", desc=True).range(offset, offset + _page_size - 1).execute()
        if not isinstance(response.count, int) or not isinstance(response.data, list):
            raise ValueError("주문 목록의 전체 개수를 확인하지 못했습니다.")
        if offset < response.count and not response.data:
            raise ValueError("주문 목록을 불러오지 못했습니다.")
        orders = response.data
        for order in orders:
            order["display_date"] = _history_date(order["created_at"])
    except (_errors + (DecimalException,)) as exc:
        current_app.logger.warning("관리자 주문 조회 실패: %s", type(exc).__name__)
        return _failure("주문 목록을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.", 503)
    return render_template(
        "admin/orders.html", orders=orders, search=search, selected_status=status,
        page=page, has_next=offset + len(orders) < response.count, total=response.count,
    )


@admin_orders_bp.get("/<order_id>")
def detail(order_id):
    order_id = _uuid(order_id)
    if not order_id:
        return _failure("주문을 찾을 수 없습니다.", 404)
    try:
        client = get_server_supabase_client()
        order = _one(client.table("orders").select(_detail_fields).eq("id", order_id))
        if not order:
            return _failure("주문을 찾을 수 없습니다.", 404)
        if str(order["id"]) != order_id:
            raise ValueError("주문을 확인하지 못했습니다.")
        order["display_date"] = _history_date(order["created_at"])
        customer = order.get("customer")
        if customer and customer.get("created_at"):
            customer["display_date"] = _history_date(customer["created_at"])
        items = _history_rows(lambda: client.table("order_items").select(
            "id,product_name,color,size,quantity,price::text", count="exact"
        ).eq("order_id", order_id).order("id"))
    except (_errors + (DecimalException,)) as exc:
        current_app.logger.warning("관리자 주문 상세 조회 실패: %s", type(exc).__name__)
        return _failure("주문 상세를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.", 503)
    return render_template("admin/order_detail.html", order=order, items=items)


@admin_orders_bp.post("/<order_id>/status")
def update_status(order_id):
    order_id = _uuid(order_id)
    if not order_id:
        return jsonify(error="주문을 찾을 수 없습니다."), 404
    expected = request.form.get("expected_status", "")
    target = request.form.get("next_status", "")
    if NEXT_ORDER_STATUSES.get(expected) != target or not target:
        return jsonify(error="허용되지 않는 주문 상태 변경입니다."), 400
    try:
        client = get_server_supabase_client()
        order = _one(client.table("orders").select("id,status").eq("id", order_id))
        if not order:
            return jsonify(error="주문을 찾을 수 없습니다."), 404
        if str(order.get("id")) != order_id:
            raise ValueError("주문을 확인하지 못했습니다.")
        if order.get("status") != expected:
            return jsonify(error="주문 상태가 변경되었습니다. 새로고침해 주세요."), 409
        result = (client.table("orders").update({"status": target})
                  .eq("id", order_id).eq("status", expected).select("id,status").execute())
        if isinstance(result.data, list) and not result.data:
            return jsonify(error="주문 상태가 변경되었습니다. 새로고침해 주세요."), 409
        if (not isinstance(result.data, list) or len(result.data) != 1
                or not isinstance(result.data[0], dict) or str(result.data[0].get("id")) != order_id
                or result.data[0].get("status") != target):
            raise ValueError("상태 변경 결과를 확인하지 못했습니다.")
    except _errors as exc:
        current_app.logger.warning("관리자 주문 상태 변경 실패: %s", type(exc).__name__)
        return jsonify(error="변경 결과를 확인하지 못했습니다. 새로고침해 주세요."), 503
    following = NEXT_ORDER_STATUSES.get(target)
    label, color = ORDER_STATUSES[target]
    return jsonify(id=order_id, status=target, label=label, color=color,
                   next_status=following, next_label=ORDER_STATUSES[following][0] if following else None)
