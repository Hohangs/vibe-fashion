import re
from functools import wraps
from uuid import UUID

import httpx
from flask import Blueprint, current_app, jsonify, redirect, render_template, request, session, url_for
from postgrest.exceptions import APIError
from supabase import SupabaseException
from supabase_auth.errors import AuthApiError, AuthError, AuthInvalidJwtError, AuthSessionMissingError

from app.cart_pricing import calculate_cart
from app.routes.auth import check_csrf, expire_login
from app.routes.main import _restore_current_user

cart_bp = Blueprint("cart", __name__)
_errors = (APIError, AuthError, httpx.HTTPError, SupabaseException, ValueError, KeyError, TypeError)
_cart_columns = (
    "id,profile_id,product_id,option_id,quantity,"
    "product:products!carts_product_id_fkey(id,name,thumbnail_url,price::text,sale_price::text,is_active),"
    "option:product_options!cart_option_product_fk(id,product_id,color,size,stock,additional_price::text)"
)


def _expired_response(exc):
    expired = (
        isinstance(exc, (AuthSessionMissingError, AuthInvalidJwtError))
        or (isinstance(exc, AuthApiError) and exc.status in (400, 401, 403))
        or (isinstance(exc, APIError) and exc.code in ("PGRST301", "PGRST303"))
        or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401)
    )
    if not expired:
        return None
    response = expire_login()
    if request.method != "GET":
        response.status_code = 303
    return response


def cart_login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user") or not session.get("credentials"):
            return redirect(url_for("auth.login"), code=302 if request.method == "GET" else 303)
        try:
            client, user = _restore_current_user()
        except _errors as exc:
            expired = _expired_response(exc)
            if expired is not None:
                return expired
            current_app.logger.warning("장바구니 인증 실패: %s", type(exc).__name__)
            message = "로그인 상태를 확인하지 못했습니다. 잠시 후 다시 시도해 주세요."
            if request.method == "GET":
                return render_template("product_error.html", message=message), 503
            return jsonify(error=message), 503
        return view(client, str(user.id), *args, **kwargs)
    return wrapped


def _uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _quantity(value):
    if not value or not re.fullmatch(r"[0-9]+", value):
        return None
    digits = value.lstrip("0") or "0"
    if len(digits) > 10:
        return None
    quantity = int(digits)
    return quantity if 1 <= quantity <= 2147483647 else None


def _one(query):
    response = query.maybe_single().execute()
    return response.data if response else None


def _stock(client, option_id):
    option = _one(client.table("product_options").select("id,product_id,stock").eq("id", option_id))
    if not option:
        return None
    product = _one(client.table("products").select("id,is_active").eq("id", option["product_id"]))
    if not product or not product["is_active"]:
        return None
    if not isinstance(option["stock"], int) or isinstance(option["stock"], bool) or option["stock"] < 0:
        raise ValueError("상품 재고가 올바르지 않습니다.")
    return option


def _cart_state(client, user_id):
    rows = []
    while True:
        response = (
            client.table("carts").select(_cart_columns, count="exact").eq("profile_id", user_id)
            .order("created_at").order("id").range(len(rows), len(rows) + 999).execute()
        )
        if response.count is None or (not response.data and len(rows) < response.count):
            raise ValueError("장바구니 항목을 모두 불러오지 못했습니다.")
        rows.extend(response.data)
        if len(rows) >= response.count:
            return calculate_cart(rows)


def _updated(response, item_id, user_id):
    return (
        isinstance(response.data, list) and len(response.data) == 1
        and isinstance(response.data[0], dict)
        and str(response.data[0].get("id")) == item_id
        and str(response.data[0].get("profile_id")) == user_id
    )


def _mutation_result(client, user_id, message):
    try:
        cart = _cart_state(client, user_id)
    except _errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("장바구니 합계 조회 실패: %s", type(exc).__name__)
        return jsonify(error="변경은 처리되었지만 합계를 불러오지 못했습니다. 새로고침해 주세요.", changed=True), 503
    return jsonify(message=message, cart=cart, html=render_template("_cart_content.html", cart=cart))


@cart_bp.get("/cart")
@cart_login_required
def index(client, user_id):
    try:
        cart = _cart_state(client, user_id)
    except _errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("장바구니 조회 실패: %s", type(exc).__name__)
        return render_template("cart.html", cart=None, error="장바구니를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
    return render_template("cart.html", cart=cart, error=None)


@cart_bp.post("/cart/add")
@cart_login_required
def add(client, user_id):
    check_csrf()
    option_id = _uuid(request.form.get("option_id"))
    quantity = _quantity(request.form.get("quantity", ""))
    if not option_id or quantity is None:
        return jsonify(error="올바른 상품 옵션과 1 이상의 정수 수량을 입력해 주세요."), 400
    try:
        for _ in range(3):
            option = _stock(client, option_id)
            if not option:
                return jsonify(error="판매 중지되었거나 찾을 수 없는 상품 옵션입니다."), 409
            existing = _one(
                client.table("carts").select("id,profile_id,product_id,option_id,quantity")
                .eq("profile_id", user_id).eq("option_id", option_id)
            )
            previous = existing["quantity"] if existing else 0
            wanted = previous + quantity
            if wanted > 2147483647 or wanted > option["stock"]:
                return jsonify(error="장바구니의 기존 수량을 포함해 재고를 초과할 수 없습니다."), 409
            if existing:
                if str(existing["product_id"]) != str(option["product_id"]):
                    raise ValueError("장바구니 옵션이 상품과 일치하지 않습니다.")
                result = (
                    client.table("carts").update({"quantity": wanted})
                    .eq("id", str(existing["id"])).eq("profile_id", user_id).eq("quantity", previous).execute()
                )
                if _updated(result, str(existing["id"]), user_id):
                    return jsonify(message="장바구니에 담았습니다.", cart_url=url_for("cart.index"))
            else:
                try:
                    result = client.table("carts").insert({
                        "profile_id": user_id, "product_id": str(option["product_id"]),
                        "option_id": option_id, "quantity": quantity,
                    }).execute()
                except APIError as exc:
                    if exc.code == "23505":
                        continue
                    raise
                if (isinstance(result.data, list) and len(result.data) == 1
                        and isinstance(result.data[0], dict)
                        and str(result.data[0].get("profile_id")) == user_id
                        and str(result.data[0].get("option_id")) == option_id):
                    return jsonify(message="장바구니에 담았습니다.", cart_url=url_for("cart.index"))
                return jsonify(error="장바구니 저장 결과를 확인하지 못했습니다. 장바구니를 확인해 주세요."), 503
        return jsonify(error="장바구니가 동시에 변경되었습니다. 다시 시도해 주세요."), 409
    except _errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("장바구니 담기 실패: %s", type(exc).__name__)
        return jsonify(error="장바구니 담기 결과를 확인하지 못했습니다. 장바구니를 확인해 주세요."), 503


@cart_bp.route("/cart/<cart_id>", methods=["PATCH", "DELETE"])
@cart_login_required
def item(client, user_id, cart_id):
    check_csrf()
    cart_id = _uuid(cart_id)
    if not cart_id:
        return jsonify(error="장바구니 항목을 찾을 수 없습니다."), 404
    try:
        if request.method == "DELETE":
            result = client.table("carts").delete().eq("id", cart_id).eq("profile_id", user_id).execute()
            if not _updated(result, cart_id, user_id):
                return jsonify(error="장바구니 항목을 찾을 수 없거나 삭제하지 못했습니다."), 404
            return _mutation_result(client, user_id, "상품을 삭제했습니다.")
        quantity = _quantity(request.form.get("quantity", ""))
        if quantity is None:
            return jsonify(error="수량은 1 이상의 정수로 입력해 주세요."), 400
        existing = _one(
            client.table("carts").select("id,profile_id,product_id,option_id,quantity")
            .eq("id", cart_id).eq("profile_id", user_id)
        )
        if not existing:
            return jsonify(error="장바구니 항목을 찾을 수 없습니다."), 404
        option = _stock(client, str(existing["option_id"]))
        if not option or str(option["product_id"]) != str(existing["product_id"]):
            return jsonify(error="판매 중지되었거나 찾을 수 없는 상품입니다."), 409
        if option["stock"] == 0:
            return jsonify(error="품절된 상품은 수량을 변경할 수 없습니다."), 409
        if quantity > option["stock"]:
            return jsonify(error="요청 수량이 현재 재고를 초과합니다."), 409
        result = (
            client.table("carts").update({"quantity": quantity})
            .eq("id", cart_id).eq("profile_id", user_id).eq("quantity", existing["quantity"]).execute()
        )
        if not _updated(result, cart_id, user_id):
            return jsonify(error="장바구니가 동시에 변경되었습니다. 새로고침 후 다시 시도해 주세요."), 409
        return _mutation_result(client, user_id, "수량을 변경했습니다.")
    except _errors as exc:
        expired = _expired_response(exc)
        if expired is not None:
            return expired
        current_app.logger.warning("장바구니 변경 실패: %s", type(exc).__name__)
        return jsonify(error="변경 결과를 확인하지 못했습니다. 장바구니를 새로고침해 주세요.", changed=True), 503
