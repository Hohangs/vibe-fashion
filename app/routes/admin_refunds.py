from flask import Blueprint, current_app, g, jsonify, render_template, request
from postgrest.exceptions import APIError

from app.routes.cart import _errors, _uuid
from app.routes.main import _history_date, _history_rows
from app.supabase import get_server_supabase_client


admin_refunds_bp = Blueprint("refunds", __name__, url_prefix="/refunds")
_fields = (
    "id,status,category,reason,amount::text,admin_memo,created_at,"
    "parent_order:orders!refunds_order_id_fkey(order_number,total_amount::text,status)"
)
_rpc_errors = {
    "V0400": (400, "입력 내용을 확인해 주세요."),
    "V0403": (403, "관리자 권한을 확인할 수 없습니다."),
    "V0404": (404, "환불 신청을 찾을 수 없습니다."),
    "V0409": (409, "이미 처리되었거나 신청 정보가 일치하지 않습니다. 새로고침해 주세요."),
}


@admin_refunds_bp.get("")
def index():
    tab = request.args.get("tab", "pending")
    if tab not in ("pending", "completed"):
        return render_template("auth/error.html", message="환불 목록 조건을 확인해 주세요."), 400
    try:
        client = get_server_supabase_client()

        def query():
            base = client.table("refunds").select(_fields, count="exact")
            base = base.eq("status", "requested") if tab == "pending" else base.in_("status", ["approved", "rejected"])
            return base.order("created_at", desc=True).order("id", desc=True)

        refunds = _history_rows(query)
        for refund in refunds:
            refund["display_date"] = _history_date(refund["created_at"])
            amount = Decimal(str(refund["amount"]))
            if not amount.is_finite() or amount < 0:
                raise ValueError("환불 금액을 확인할 수 없습니다.")
            if refund["parent_order"]:
                total = Decimal(str(refund["parent_order"]["total_amount"]))
                if not total.is_finite() or total < 0:
                    raise ValueError("주문 금액을 확인할 수 없습니다.")
    except (_errors + (DecimalException,)) as exc:
        current_app.logger.warning("관리자 환불 목록 조회 실패: %s", type(exc).__name__)
        return render_template("auth/error.html", message="환불 목록을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
    return render_template("admin/refunds.html", refunds=refunds, active_tab=tab)


def _decide(refund_id, decision):
    refund_id = _uuid(refund_id)
    if not refund_id:
        return jsonify(error="환불 신청을 찾을 수 없습니다."), 404
    memo = None
    if decision == "rejected":
        memo = request.form.get("admin_memo", "").strip()
        if (not memo or len(memo) > 500
                or any((ord(char) < 32 and char not in "\r\n\t") or ord(char) == 127 for char in memo)):
            return jsonify(error="반려 사유를 1~500자로 입력해 주세요."), 400
    try:
        result = get_server_supabase_client().rpc("decide_refund", {
            "p_refund_id": refund_id, "p_admin_id": g.admin_user_id,
            "p_decision": decision, "p_admin_memo": memo,
        }).execute()
        if not isinstance(result.data, dict) or str(result.data.get("refund_id")) != refund_id or result.data.get("status") != decision:
            raise ValueError("환불 처리 결과를 확인하지 못했습니다.")
    except APIError as exc:
        if exc.code in _rpc_errors:
            status, message = _rpc_errors[exc.code]
            return jsonify(error=message), status
        current_app.logger.warning("관리자 환불 처리 실패: %s", type(exc).__name__)
        return jsonify(error="처리 결과를 확인하지 못했습니다. 목록을 새로고침해 확인해 주세요."), 503
    except _errors as exc:
        current_app.logger.warning("관리자 환불 처리 실패: %s", type(exc).__name__)
        return jsonify(error="처리 결과를 확인하지 못했습니다. 목록을 새로고침해 확인해 주세요."), 503
    return jsonify(refund_id=refund_id, status=decision)


@admin_refunds_bp.post("/<refund_id>/approve")
def approve(refund_id):
    return _decide(refund_id, "approved")


@admin_refunds_bp.post("/<refund_id>/reject")
def reject(refund_id):
    return _decide(refund_id, "rejected")
from decimal import Decimal, DecimalException

