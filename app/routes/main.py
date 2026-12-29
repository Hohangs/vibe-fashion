import re
from datetime import datetime, timedelta, timezone
from decimal import DecimalException
from uuid import UUID

import httpx
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from postgrest.exceptions import APIError
from supabase import SupabaseException
from supabase_auth.errors import AuthApiError, AuthError

from app.routes.auth import _password_error, _verified_user, check_csrf, expire_login, login_required
from app.refunds import REFUND_CATEGORIES, SHIPPING_REFUND_CATEGORIES, refund_amount
from app.supabase import get_supabase_client

main_bp = Blueprint("main", __name__)
_product_errors = (APIError, AuthError, httpx.HTTPError, SupabaseException, ValueError, KeyError, TypeError)


@main_bp.route("/")
def index():
    products = []
    product_error = None
    is_admin = False
    role_error = None
    try:
        client = get_supabase_client()
        response = (
            client.table("products")
            .select("id,name,price::text,sale_price::text,thumbnail_url,categories(name)")
            .eq("is_active", True)
            .eq("is_featured", True)
            .order("created_at", desc=True)
            .order("id")
            .limit(4)
            .execute()
        )
        products = response.data
    except (APIError, AuthError, httpx.HTTPError, SupabaseException, ValueError) as exc:
        current_app.logger.error("상품 조회에 실패했습니다. 오류 유형: %s", type(exc).__name__)
        product_error = "상품을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."
    if session.get("user") or session.get("credentials"):
        try:
            user_client, user = _restore_current_user()
            profile = _profile_for_user(user_client, str(user.id), "id,role")
            is_admin = bool(profile and profile.get("role") == "admin")
        except _product_errors as exc:
            current_app.logger.warning("관리자 메뉴 권한 확인 실패: %s", type(exc).__name__)
            role_error = "관리자 메뉴를 확인하지 못했습니다. 잠시 후 다시 시도해 주세요."
    return render_template(
        "index.html", products=products, product_error=product_error,
        is_admin=is_admin, role_error=role_error,
    )


def _product_uuid(value):
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _active_product(client, product_id):
    response = (
        client.table("products").select("id,name,description,thumbnail_url,price::text,sale_price::text")
        .eq("id", product_id).eq("is_active", True).maybe_single().execute()
    )
    return response.data if response else None


def _product_options(client, product_id, columns, color=None):
    options = []
    while True:
        query = client.table("product_options").select(columns, count="exact").eq("product_id", product_id)
        if color is not None:
            query = query.eq("color", color)
        response = query.order("id").range(len(options), len(options) + 999).execute()
        if response.count is None:
            raise ValueError("상품 옵션 수를 확인할 수 없습니다.")
        if not response.data and len(options) < response.count:
            raise ValueError("상품 옵션을 모두 불러오지 못했습니다.")
        options.extend(response.data)
        if len(options) >= response.count:
            return options


@main_bp.get("/products/<product_id>")
def product_detail(product_id):
    product_id = _product_uuid(product_id)
    if product_id is None:
        return render_template("product_error.html", message="상품을 찾을 수 없거나 판매가 종료되었습니다."), 404
    try:
        client = get_supabase_client()
        product = _active_product(client, product_id)
        if product is None:
            return render_template("product_error.html", message="상품을 찾을 수 없거나 판매가 종료되었습니다."), 404
        rows = _product_options(client, product_id, "color")
        colors = list(dict.fromkeys(row["color"] for row in rows if row["color"]))
    except _product_errors as exc:
        current_app.logger.error("상품 상세 조회 실패: %s", type(exc).__name__)
        return render_template("product_error.html", message="상품을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
    return render_template("product_detail.html", product=product, colors=colors)


@main_bp.get("/api/products/<product_id>/sizes")
def product_sizes(product_id):
    product_id = _product_uuid(product_id)
    if product_id is None:
        return jsonify(error="상품을 찾을 수 없거나 판매가 종료되었습니다."), 404
    colors = request.args.getlist("color")
    if len(colors) != 1 or not colors[0].strip():
        return jsonify(error="색상을 선택해 주세요."), 400
    try:
        client = get_supabase_client()
        if _active_product(client, product_id) is None:
            return jsonify(error="상품을 찾을 수 없거나 판매가 종료되었습니다."), 404
        rows = _product_options(client, product_id, "id,size,stock,additional_price::text", color=colors[0])
        sizes = [
            {"option_id": row["id"], "size": row["size"], "stock": row["stock"],
             "additional_price": row["additional_price"]}
            for row in rows
        ]
        priority = {"S": 0, "M": 1, "L": 2}
        sizes.sort(key=lambda option: (
            priority.get(option["size"], 3), str(option["size"]).casefold(), str(option["option_id"])
        ))
    except _product_errors as exc:
        current_app.logger.error("상품 옵션 조회 실패: %s", type(exc).__name__)
        return jsonify(error="사이즈를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
    return jsonify(sizes)


@main_bp.route("/mypage", methods=["GET", "POST"])
@login_required
def mypage():
    if request.method == "POST":
        check_csrf()
    try:
        client, user = _restore_current_user()
    except (APIError, AuthError, httpx.HTTPError, SupabaseException, ValueError, KeyError) as exc:
        return _session_failure(exc)
    return _profile_page(client, str(user.id), _password_change_allowed(user))


def _restore_current_user():
    client = get_supabase_client()
    credentials = session["credentials"]
    result = client.auth.set_session(credentials["access_token"], credentials["refresh_token"])
    if not result.user or not result.session or str(result.user.id) != session["user"]["id"] or not result.user.email_confirmed_at:
        raise ValueError("사용자 세션을 확인할 수 없습니다.")
    session["credentials"] = {
        "access_token": result.session.access_token,
        "refresh_token": result.session.refresh_token,
    }
    return client, result.user


def _profile_for_user(client, user_id, columns):
    response = client.table("profiles").select(columns).eq("id", user_id).maybe_single().execute()
    profile = response.data if response else None
    if profile is not None and (not isinstance(profile, dict) or str(profile.get("id")) != user_id):
        raise ValueError("프로필 소유자를 확인할 수 없습니다.")
    return profile


def _session_failure(exc):
    if isinstance(exc, AuthApiError) and exc.status in (400, 401, 403):
        return expire_login()
    current_app.logger.warning("마이페이지 인증 실패: %s", type(exc).__name__)
    return render_template("auth/error.html", message="마이페이지를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503


def _password_change_allowed(user):
    identities = getattr(user, "identities", None) or []
    return (
        session.get("password_login_user_id") == str(user.id)
        and any(getattr(identity, "provider", None) == "email" for identity in identities)
    )


def _history_rows(query_factory):
    rows = []
    while True:
        response = query_factory().range(len(rows), len(rows) + 999).execute()
        if not isinstance(response.count, int) or not isinstance(response.data, list):
            raise ValueError("내역의 전체 개수를 확인하지 못했습니다.")
        if not response.data and len(rows) < response.count:
            raise ValueError("내역을 모두 불러오지 못했습니다.")
        rows.extend(response.data)
        if len(rows) >= response.count:
            return rows


def _history_date(value):
    if not isinstance(value, str):
        raise ValueError("내역의 날짜를 확인하지 못했습니다.")
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("내역의 시간대를 확인하지 못했습니다.")
    return timestamp.astimezone(timezone(timedelta(hours=9))).strftime("%Y.%m.%d %H:%M")


def _order_history(client, user_id):
    orders = _history_rows(
        lambda: client.table("orders").select(
            "id,profile_id,order_number,status,created_at,total_amount::text,shipping_fee::text", count="exact"
        ).eq("profile_id", user_id).order("created_at", desc=True).order("id", desc=True)
    )
    by_id = {}
    for order in orders:
        if str(order["profile_id"]) != user_id:
            raise ValueError("주문 소유자를 확인하지 못했습니다.")
        order["display_date"] = _history_date(order["created_at"])
        order["items"] = []
        if order["status"] == "delivered":
            order["refund_goods"] = refund_amount(order["total_amount"], order["shipping_fee"], "단순변심")
            order["refund_full"] = refund_amount(order["total_amount"], order["shipping_fee"], "상품불량")
        by_id[str(order["id"])] = order
    if orders:
        items = _history_rows(
            lambda: client.table("order_items").select(
                "id,order_id,product_name,color,size,quantity,price::text,owner_order:orders!inner(profile_id)",
                count="exact",
            ).eq("owner_order.profile_id", user_id).order("order_id").order("id")
        )
        for item in items:
            if not item["owner_order"] or str(item["owner_order"]["profile_id"]) != user_id:
                raise ValueError("주문 상세 소유자를 확인하지 못했습니다.")
            order = by_id.get(str(item["order_id"]))
            if order is not None:
                order["items"].append(item)
    return orders


def _refund_history(client, user_id):
    refunds = _history_rows(
        lambda: client.table("refunds").select(
            "id,profile_id,order_id,category,reason,created_at,status,amount::text,admin_memo,"
            "parent_order:orders!refunds_order_id_fkey(order_number,profile_id)",
            count="exact",
        ).eq("profile_id", user_id).order("created_at", desc=True).order("id", desc=True)
    )
    for refund in refunds:
        if str(refund["profile_id"]) != user_id:
            raise ValueError("환불 소유자를 확인하지 못했습니다.")
        refund["display_date"] = _history_date(refund["created_at"])
        parent = refund["parent_order"]
        if parent is not None and str(parent["profile_id"]) != user_id:
            refund["parent_order"] = None
    return refunds


@main_bp.post("/mypage/change-password")
@login_required
def change_password():
    check_csrf()
    if session.get("password_login_user_id") != session["user"]["id"]:
        return render_template("auth/error.html", message="이메일과 비밀번호로 로그인한 계정만 비밀번호를 변경할 수 있습니다."), 403
    try:
        _, user = _restore_current_user()
    except (APIError, AuthError, httpx.HTTPError, SupabaseException, ValueError, KeyError) as exc:
        return _session_failure(exc)
    if not _password_change_allowed(user):
        return render_template("auth/error.html", message="이메일과 비밀번호로 로그인한 계정만 비밀번호를 변경할 수 있습니다."), 403

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirmation = request.form.get("new_password_confirm", "")
    error = _password_error(user.email, new_password, confirmation)
    if not current_password:
        error = "현재 비밀번호를 입력해 주세요."
    elif current_password == new_password:
        error = "새 비밀번호는 현재 비밀번호와 달라야 합니다."
    elif not user.email:
        error = "계정의 이메일을 확인할 수 없습니다."
    if error:
        flash(error, "error")
        return redirect(url_for("main.mypage"))

    try:
        reauth_client = get_supabase_client()
        result = reauth_client.auth.sign_in_with_password({
            "email": user.email, "password": current_password,
        })
        verified = _verified_user(reauth_client, result)
        if str(verified.id) != str(user.id):
            raise ValueError("재인증 사용자가 일치하지 않습니다.")
    except AuthApiError as exc:
        if 400 <= exc.status < 500 and exc.status != 429:
            flash("현재 비밀번호를 확인해 주세요.", "error")
        else:
            current_app.logger.warning("비밀번호 재인증 실패: %s", type(exc).__name__)
            flash("비밀번호를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.", "error")
        return redirect(url_for("main.mypage"))
    except (AuthError, httpx.HTTPError, SupabaseException, ValueError) as exc:
        current_app.logger.warning("비밀번호 재인증 실패: %s", type(exc).__name__)
        flash("비밀번호를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.", "error")
        return redirect(url_for("main.mypage"))

    try:
        updated = reauth_client.auth.update_user({"password": new_password})
        if not updated or not updated.user or str(updated.user.id) != str(user.id):
            raise ValueError("비밀번호 변경 결과를 확인할 수 없습니다.")
    except (AuthError, httpx.HTTPError, SupabaseException, ValueError) as exc:
        current_app.logger.warning("비밀번호 변경 결과 확인 실패: %s", type(exc).__name__)
        flash("비밀번호 변경 결과를 확인하지 못했습니다. 다시 로그인해 확인해 주세요.", "error")
        return redirect(url_for("main.mypage"))
    session["credentials"] = {
        "access_token": result.session.access_token,
        "refresh_token": result.session.refresh_token,
    }
    flash("비밀번호가 변경되었습니다.", "success")
    return redirect(url_for("main.mypage"))


def _profile_page(client, user_id, can_change_password):
    profile = None
    profile_error = None
    save_error = None
    form_values = None
    status = 200

    if request.method == "POST":
        name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        form_values = {"full_name": name, "phone": phone}
        if "full_name" not in request.form or "phone" not in request.form:
            save_error = "이름과 전화번호 입력 항목을 확인해 주세요."
            status = 400
        elif len(name) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            save_error = "이름은 제어 문자 없이 100자 이내로 입력해 주세요."
            status = 400
        elif len(phone) > 30 or (
            phone and (not re.fullmatch(r"[0-9+(). -]+", phone) or not re.search(r"[0-9]", phone))
        ):
            save_error = "전화번호는 숫자와 +, -, 공백, 괄호, 점을 사용해 30자 이내로 입력해 주세요."
            status = 400
        else:
            try:
                updated = client.table("profiles").update({
                    "full_name": name or None,
                    "phone": phone or None,
                }).eq("id", user_id).execute()
                if (
                    isinstance(updated.data, list) and len(updated.data) == 1
                    and isinstance(updated.data[0], dict) and str(updated.data[0].get("id")) == user_id
                ):
                    flash("내 정보가 저장되었습니다.", "success")
                    return redirect(url_for("main.mypage"))
                current_app.logger.warning("프로필 수정 결과가 한 행이 아닙니다.")
                save_error = "프로필을 수정하지 못했습니다. 정보를 확인하고 다시 시도해 주세요."
                status = 409
            except (APIError, httpx.HTTPError, SupabaseException, ValueError) as exc:
                current_app.logger.warning("프로필 수정 실패: %s", type(exc).__name__)
                save_error = "프로필을 저장하지 못했습니다. 잠시 후 다시 시도해 주세요."
                status = 503

    try:
        profile = _profile_for_user(client, user_id, "id,email,full_name,phone,grade,role")
    except (APIError, httpx.HTTPError, SupabaseException, ValueError) as exc:
        current_app.logger.warning("프로필 조회 실패: %s", type(exc).__name__)
        profile_error = "프로필 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."
        status = 503
    orders = []
    orders_error = None
    try:
        orders = _order_history(client, user_id)
    except (APIError, httpx.HTTPError, SupabaseException, ValueError, TypeError, KeyError, DecimalException) as exc:
        current_app.logger.warning("주문 내역 조회 실패: %s", type(exc).__name__)
        orders_error = "주문 내역을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."
    refunds = []
    refunds_error = None
    try:
        refunds = _refund_history(client, user_id)
    except (APIError, httpx.HTTPError, SupabaseException, ValueError, TypeError, KeyError) as exc:
        current_app.logger.warning("환불 내역 조회 실패: %s", type(exc).__name__)
        refunds_error = "환불 내역을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."
    if not refunds_error:
        by_order = {}
        for refund in refunds:
            by_order.setdefault(str(refund["order_id"]), []).append(refund)
        for order in orders:
            existing = by_order.get(str(order["id"]), [])
            order["refund_recovery"] = existing[0] if len(existing) == 1 and existing[0]["status"] == "requested" else None
            order["refund_blocked"] = bool(existing) and not order["refund_recovery"]
            order["refund_decisions"] = [refund for refund in existing if refund["status"] in ("approved", "rejected")]
    return render_template(
        "auth/mypage.html", profile=profile, profile_error=profile_error,
        is_admin=bool(profile and profile.get("role") == "admin"),
        save_error=save_error, form_values=form_values, can_change_password=can_change_password,
        orders=orders, orders_error=orders_error, refunds=refunds, refunds_error=refunds_error,
        active_tab=request.args.get("tab") if request.args.get("tab") in ("orders", "refunds") else "profile",
        refund_categories=REFUND_CATEGORIES, shipping_refund_categories=SHIPPING_REFUND_CATEGORIES,
    ), status
