import httpx
from flask import Blueprint, current_app, render_template
from postgrest.exceptions import APIError
from supabase import SupabaseException
from supabase_auth.errors import AuthError

from app.supabase import get_supabase_client

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def index():
    products = []
    product_error = None
    try:
        client = get_supabase_client()
        response = (
            client.table("products")
            .select("id,name,price,sale_price,thumbnail_url,categories(name)")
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
    return render_template("index.html", products=products, product_error=product_error)
