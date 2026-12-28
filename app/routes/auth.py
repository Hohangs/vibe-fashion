import hmac
import secrets

import httpx
from flask import Blueprint, abort, current_app, redirect, render_template, request, session, url_for
from supabase import SupabaseException
from supabase_auth.errors import AuthApiError, AuthError

from app.supabase import get_supabase_client

auth_bp = Blueprint("auth", __name__)


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def check_csrf():
    expected = session.get("csrf_token", "")
    supplied = request.form.get("csrf_token", "")
    if not expected or not supplied.isascii() or not hmac.compare_digest(expected, supplied):
        abort(400, description="요청이 만료되었거나 올바르지 않습니다. 페이지를 새로고침해 주세요.")


@auth_bp.before_request
def check_configuration():
    if not current_app.secret_key:
        current_app.logger.error("FLASK_SECRET_KEY가 설정되지 않았습니다.")
        return render_template("auth/error.html", message="로그인 설정이 완료되지 않았습니다. 관리자에게 문의해 주세요."), 503


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    return account(is_signup=False)


@auth_bp.route("/signup", methods=["GET", "POST"])
def signup():
    return account(is_signup=True)


def account(is_signup):
    error = None
    message = None
    email = ""

    if request.method == "POST":
        check_csrf()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        if not email or not password:
            error = "이메일과 비밀번호를 입력해 주세요."
        elif is_signup and len(password) < 8:
            error = "비밀번호는 8자 이상으로 입력해 주세요."
        else:
            try:
                client = get_supabase_client()
                if is_signup:
                    client.auth.sign_up({"email": email, "password": password})
                    message = "가입 요청이 처리되었습니다. 이메일 확인이 필요한 경우 확인 후 로그인해 주세요."
                else:
                    result = client.auth.sign_in_with_password({"email": email, "password": password})
                    if not result.user or not result.session:
                        current_app.logger.error("Supabase가 사용자 또는 세션을 반환하지 않았습니다.")
                        return render_template("auth/error.html", message="로그인 응답을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요."), 502
                    session.clear()
                    session.permanent = True
                    session["user"] = {"id": str(result.user.id), "email": result.user.email}
                    return redirect(url_for("main.index"))
            except AuthApiError as exc:
                if exc.status == 429:
                    error = "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요."
                elif exc.status >= 500:
                    current_app.logger.warning("Supabase 인증 서비스 오류: HTTP %s", exc.status)
                    return render_template("auth/error.html", message="인증 서비스를 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
                elif is_signup:
                    error = "가입 요청을 처리하지 못했습니다. 이메일과 비밀번호를 확인해 주세요."
                else:
                    error = "로그인하지 못했습니다. 이메일, 비밀번호와 이메일 인증 여부를 확인해 주세요."
            except (AuthError, httpx.HTTPError, SupabaseException, ValueError) as exc:
                current_app.logger.error("Supabase 인증 요청에 실패했습니다. 오류 유형: %s", type(exc).__name__)
                return render_template("auth/error.html", message="인증 서비스를 사용할 수 없습니다. 설정을 확인하거나 잠시 후 다시 시도해 주세요."), 503

    return render_template("auth/account.html", is_signup=is_signup, error=error, message=message, email=email)


@auth_bp.post("/logout")
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("main.index"))
