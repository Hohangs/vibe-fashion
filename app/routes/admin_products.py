import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import uuid4

from flask import Blueprint, current_app, jsonify, render_template, request

from app.routes.cart import _errors, _one, _uuid
from app.routes.main import _history_rows
from app.supabase import get_server_supabase_client


admin_products_bp = Blueprint("products", __name__, url_prefix="/products")
_sorts = ("name", "price_asc", "price_desc", "stock_asc", "stock_desc")


def _price(value, optional=False):
    value = value.strip()
    if optional and not value:
        return None
    if len(value) > 64 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("가격은 숫자로 입력해 주세요.")
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("가격을 확인해 주세요.") from exc
    if not amount.is_finite():
        raise ValueError("가격을 확인해 주세요.")
    return amount


def _product_form(form):
    name = form.get("name", "").strip()
    description = form.get("description", "").strip()
    image = form.get("image_url", "").strip()
    category = form.get("category_id", "")
    featured = form.get("is_featured", "false")
    if not name or len(name) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("상품명은 제어 문자 없이 1~200자로 입력해 주세요.")
    if len(description) > 5000 or any((ord(char) < 32 and char not in "\r\n\t") or ord(char) == 127 for char in description):
        raise ValueError("상품 설명은 5,000자 이내로 입력해 주세요.")
    if not re.fullmatch(r"[0-9]{1,19}", category) or not 1 <= int(category) <= 9223372036854775807:
        raise ValueError("카테고리를 선택해 주세요.")
    if featured not in ("true", "false"):
        raise ValueError("추천 여부를 확인해 주세요.")
    if image:
        try:
            url = urlsplit(image)
        except ValueError as exc:
            raise ValueError("이미지는 올바른 HTTP(S) URL을 입력해 주세요.") from exc
        if (len(image) > 2048 or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in image)
                or url.scheme not in ("http", "https") or not url.hostname or url.username or url.password):
            raise ValueError("이미지는 올바른 HTTP(S) URL을 입력해 주세요.")
    price = _price(form.get("price", ""))
    sale = _price(form.get("sale_price", ""), optional=True)
    if price <= 0 or (sale is not None and (sale < 0 or sale > price)):
        raise ValueError("정가는 0보다 커야 하며 판매가는 0 이상 정가 이하여야 합니다.")
    return {
        "category_id": int(category), "name": name, "description": description or None,
        "price": str(price), "sale_price": str(sale) if sale is not None else None,
        "thumbnail_url": image or None, "is_featured": featured == "true",
    }


@admin_products_bp.get("")
def index():
    search = request.args.get("q", "").strip()
    status = request.args.get("status", "all")
    sort = request.args.get("sort", "name")
    if len(search) > 200 or status not in ("all", "active", "inactive") or sort not in _sorts:
        return render_template("auth/error.html", message="검색 조건을 확인해 주세요."), 400
    try:
        client = get_server_supabase_client()
        categories = _history_rows(lambda: client.table("categories").select("id,name", count="exact").order("id"))
        products = _history_rows(lambda: client.table("products").select(
            "id,category_id,name,description,price::text,sale_price::text,thumbnail_url,"
            "is_active,is_featured,created_at", count="exact",
        ).order("id"))
        options = _history_rows(lambda: client.table("product_options").select("id,product_id,stock", count="exact").order("id"))
        category_names = {str(category["id"]): category["name"] for category in categories}
        stocks = {}
        for option in options:
            stock = option["stock"]
            if not isinstance(stock, int) or isinstance(stock, bool) or stock < 0:
                raise ValueError("상품 재고를 확인할 수 없습니다.")
            entry = stocks.setdefault(str(option["product_id"]), [0, 0])
            entry[0] += stock
            entry[1] += 1
        filtered = []
        for product in products:
            product["category_name"] = category_names.get(str(product["category_id"]), "미등록")
            product["stock"], product["option_count"] = stocks.get(str(product["id"]), (0, 0))
            if not isinstance(product["is_active"], bool) or not isinstance(product["is_featured"], bool):
                raise ValueError("상품 상태를 확인할 수 없습니다.")
            price = Decimal(str(product["price"]))
            sale = Decimal(str(product["sale_price"])) if product["sale_price"] is not None else price
            if not price.is_finite() or not sale.is_finite():
                raise ValueError("상품 가격을 확인할 수 없습니다.")
            product["selling_price"] = sale
            if status != "all" and product["is_active"] != (status == "active"):
                continue
            if search and search.casefold() not in (product["name"] + " " + product["category_name"]).casefold():
                continue
            filtered.append(product)
        filtered.sort(key=lambda product: (product["name"].casefold(), str(product["id"])))
        if sort != "name":
            key = "selling_price" if sort.startswith("price_") else "stock"
            filtered.sort(key=lambda product: product[key], reverse=sort.endswith("_desc"))
    except (_errors + (InvalidOperation,)) as exc:
        current_app.logger.warning("관리자 상품 조회 실패: %s", type(exc).__name__)
        return render_template("auth/error.html", message="상품 목록을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
    return render_template("admin/products.html", products=filtered, categories=categories,
                           search=search, selected_status=status, selected_sort=sort)


def _save(product_id, creating):
    try:
        values = _product_form(request.form)
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400
    try:
        client = get_server_supabase_client()
        category = _one(client.table("categories").select("id").eq("id", values["category_id"]))
        if not category or str(category.get("id")) != str(values["category_id"]):
            return jsonify(error="선택한 카테고리를 찾을 수 없습니다."), 400
        if not creating:
            existing = _one(client.table("products").select("id").eq("id", product_id))
            if not existing or str(existing.get("id")) != product_id:
                return jsonify(error="상품을 찾을 수 없습니다."), 404
        result = client.rpc("save_admin_product", {
            "p_product_id": product_id, "p_create": creating,
            **{"p_" + key: value for key, value in values.items()},
        }).execute()
        if not isinstance(result.data, dict) or str(result.data.get("id")) != product_id:
            raise ValueError("상품 저장 결과를 확인하지 못했습니다.")
    except _errors as exc:
        current_app.logger.warning("관리자 상품 저장 실패: %s", type(exc).__name__)
        return jsonify(error="상품 저장 결과를 확인하지 못했습니다. 목록을 확인한 뒤 다시 시도해 주세요."), 503
    return jsonify(message="상품을 저장했습니다.", product_id=product_id), 201 if creating else 200


@admin_products_bp.post("")
def create():
    return _save(str(uuid4()), True)


@admin_products_bp.patch("/<product_id>")
def update(product_id):
    product_id = _uuid(product_id)
    if not product_id:
        return jsonify(error="상품을 찾을 수 없습니다."), 404
    return _save(product_id, False)


@admin_products_bp.post("/<product_id>/toggle")
def toggle(product_id):
    product_id = _uuid(product_id)
    expected = request.form.get("is_active", "")
    if not product_id:
        return jsonify(error="상품을 찾을 수 없습니다."), 404
    if expected not in ("true", "false"):
        return jsonify(error="현재 상품 상태를 확인해 주세요."), 400
    try:
        current = expected == "true"
        result = (
            get_server_supabase_client().table("products").update({"is_active": not current})
            .eq("id", product_id).eq("is_active", current).execute()
        )
        if (not isinstance(result.data, list) or len(result.data) != 1
                or not isinstance(result.data[0], dict)
                or str(result.data[0].get("id")) != product_id
                or result.data[0].get("is_active") is not (not current)):
            return jsonify(error="상품 상태가 변경되었거나 상품을 찾을 수 없습니다. 새로고침해 주세요."), 409
    except _errors as exc:
        current_app.logger.warning("관리자 상품 상태 변경 실패: %s", type(exc).__name__)
        return jsonify(error="상태 변경 결과를 확인하지 못했습니다. 새로고침해 주세요."), 503
    return jsonify(id=product_id, is_active=not current, message="상품 상태를 변경했습니다.")
