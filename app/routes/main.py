import httpx
from flask import Blueprint, current_app, flash, redirect, render_template, session, url_for
from postgrest.exceptions import APIError
from supabase import SupabaseException
from supabase_auth.errors import AuthApiError, AuthError

from app.routes.auth import login_required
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


@main_bp.get("/mypage")
@login_required
def mypage():
    try:
        client = get_supabase_client()
        credentials = session["credentials"]
        result = client.auth.set_session(credentials["access_token"], credentials["refresh_token"])
        if not result.user or not result.session or str(result.user.id) != session["user"]["id"] or not result.user.email_confirmed_at:
            raise ValueError("사용자 세션을 확인할 수 없습니다.")
        session["credentials"] = {
            "access_token": result.session.access_token,
            "refresh_token": result.session.refresh_token,
        }
        profile = client.table("profiles").select("full_name,phone,grade").eq("id", str(result.user.id)).maybe_single().execute()
        return render_template("auth/mypage.html", user=result.user, profile=profile.data if profile else None)
    except AuthApiError as exc:
        if exc.status in (400, 401, 403):
            session.clear()
            flash("로그인 세션이 만료되었습니다. 다시 로그인해 주세요.", "error")
            current_app.session_interface.regenerate(session)
            return redirect(url_for("auth.login"))
        current_app.logger.warning("마이페이지 인증 실패: %s", type(exc).__name__)
    except (APIError, AuthError, httpx.HTTPError, SupabaseException, ValueError, KeyError) as exc:
        current_app.logger.warning("마이페이지 조회 실패: %s", type(exc).__name__)
    return render_template("auth/error.html", message="마이페이지를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."), 503
