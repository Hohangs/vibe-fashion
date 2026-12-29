import hmac
import secrets
from functools import wraps
from urllib.parse import urlsplit

import httpx
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from supabase import SupabaseException
from supabase_auth import SyncMemoryStorage
from supabase_auth.constants import STORAGE_KEY
from supabase_auth.errors import AuthApiError, AuthError, AuthWeakPasswordError

from app.supabase import get_supabase_client

auth_bp = Blueprint("auth", __name__)
_errors = (AuthError, httpx.HTTPError, SupabaseException, ValueError)
_verifier_key = f"{STORAGE_KEY}-code-verifier"


class UnconfirmedEmail(ValueError):
    pass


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


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user") or not session.get("credentials"):
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)
    return wrapped


def expire_login():
    session.clear()
    flash("로그인 세션이 만료되었습니다. 다시 로그인해 주세요.", "error")
    current_app.session_interface.regenerate(session)
    return redirect(url_for("auth.login"))


def _site_url(endpoint):
    return current_app.config["SITE_URL"] + url_for(endpoint)


def _log_failure(label, exc):
    current_app.logger.warning("%s 실패: %s", label, type(exc).__name__)


def _password_error(email, password, confirmation):
    if password != confirmation:
        return "비밀번호 확인이 일치하지 않습니다."
    if len(password) < 8 or not any(c.isdigit() for c in password) or not any(not c.isalnum() and not c.isspace() for c in password):
        return "비밀번호는 8자 이상이며 숫자와 특수문자를 각각 포함해야 합니다."
    if email and password.casefold() == email.casefold():
        return "비밀번호는 이메일과 달라야 합니다."
    return None


def _remember_flow(kind, storage):
    verifier = storage.get_item(_verifier_key)
    if not verifier:
        raise ValueError("PKCE verifier가 생성되지 않았습니다.")
    if kind == "recovery" and not verifier.endswith("/PASSWORD_RECOVERY"):
        raise ValueError("복구 인증 흐름이 올바르지 않습니다.")
    if kind != "recovery" and "/" in verifier:
        raise ValueError("인증 흐름이 올바르지 않습니다.")
    key = f"pending_{kind}"
    old = session.pop(key, None)
    if old:
        current_app.session_interface.get_flow(old, kind, consume=True)
    session[key] = current_app.session_interface.create_flow(kind, {"verifier": verifier})
    storage.remove_item(_verifier_key)


def _take_flow(kind):
    flow_id = session.pop(f"pending_{kind}", None)
    return current_app.session_interface.get_flow(flow_id, kind, consume=True)


def _verified_user(client, result):
    if not result or not result.session or not result.user:
        raise ValueError("인증 응답이 올바르지 않습니다.")
    token = result.session.access_token
    refresh = result.session.refresh_token
    if not token or not refresh:
        raise ValueError("인증 세션이 올바르지 않습니다.")
    checked = client.auth.get_user(token)
    if not checked or not checked.user or str(checked.user.id) != str(result.user.id):
        raise ValueError("인증 사용자를 확인할 수 없습니다.")
    if not checked.user.email_confirmed_at:
        raise UnconfirmedEmail("이메일이 인증되지 않았습니다.")
    return checked.user


def _start_login(user, auth_session, password_authenticated=False):
    session.clear()
    current_app.session_interface.regenerate(session)
    session.permanent = True
    session["user"] = {"id": str(user.id), "email": user.email}
    session["credentials"] = {
        "access_token": auth_session.access_token,
        "refresh_token": auth_session.refresh_token,
    }
    if password_authenticated:
        session["password_login_user_id"] = str(user.id)


def _exchange(kind):
    flow = _take_flow(kind)
    code = request.args.get("code", "")
    if not flow or not code or request.args.get("error"):
        raise ValueError("인증 흐름이 만료되었거나 올바르지 않습니다.")
    storage = SyncMemoryStorage()
    storage.set_item(_verifier_key, flow["verifier"])
    client = get_supabase_client(storage=storage)
    try:
        result = client.auth.exchange_code_for_session({"auth_code": code})
    finally:
        storage.remove_item(_verifier_key)
    return client, result, _verified_user(client, result)


def _invalid_link():
    flash("인증 링크가 만료되었거나 올바르지 않습니다. 다시 시도해 주세요.", "error")
    return redirect(url_for("auth.login"))


@auth_bp.route("/signup", methods=["GET", "POST"])
def signup():
    error = None
    email = ""
    if request.method == "POST":
        check_csrf()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        error = _password_error(email, password, request.form.get("password_confirm", ""))
        if not email:
            error = "이메일을 입력해 주세요."
        if not error:
            storage = SyncMemoryStorage()
            try:
                client = get_supabase_client(storage=storage)
                client.auth.sign_up({
                    "email": email,
                    "password": password,
                    "options": {"email_redirect_to": _site_url("auth.confirm")},
                })
                _remember_flow("signup", storage)
                return redirect(url_for("auth.signup_complete"))
            except AuthApiError as exc:
                if exc.code in ("user_already_exists", "email_exists"):
                    return redirect(url_for("auth.signup_complete"))
                if 400 <= exc.status < 500 and exc.status != 429:
                    return render_template("auth/account.html", mode="signup", email=email, error="가입 요청을 처리하지 못했습니다. 입력 정보를 확인해 주세요."), 400
                _log_failure("회원가입", exc)
                return render_template("auth/account.html", mode="signup", email=email, error="가입 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
            except AuthWeakPasswordError:
                return render_template("auth/account.html", mode="signup", email=email, error="비밀번호가 가입 정책에 맞지 않습니다. 다른 비밀번호를 입력해 주세요."), 400
            except _errors as exc:
                _log_failure("회원가입", exc)
                return render_template("auth/account.html", mode="signup", email=email, error="가입 요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
    return render_template("auth/account.html", mode="signup", email=email, error=error)


@auth_bp.get("/signup-complete")
def signup_complete():
    return render_template("auth/account.html", mode="signup_complete")


@auth_bp.get("/confirm")
def confirm():
    try:
        client, result, user = _exchange("signup")
        _start_login(user, result.session)
        return redirect(url_for("main.mypage"))
    except _errors as exc:
        _log_failure("이메일 인증", exc)
        return _invalid_link()


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    email = ""
    if request.method == "POST":
        check_csrf()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        if not email or not password:
            error = "이메일과 비밀번호를 입력해 주세요."
        else:
            try:
                client = get_supabase_client()
                result = client.auth.sign_in_with_password({"email": email, "password": password})
                if result and result.user and not result.user.email_confirmed_at:
                    error = "이메일 인증을 완료한 뒤 로그인해 주세요."
                else:
                    user = _verified_user(client, result)
                    _start_login(user, result.session, password_authenticated=True)
                    return redirect(url_for("main.mypage"))
            except AuthApiError as exc:
                if exc.code == "email_not_confirmed":
                    error = "이메일 인증을 완료한 뒤 로그인해 주세요."
                elif exc.status >= 500 or exc.status == 429:
                    _log_failure("로그인", exc)
                    return render_template("auth/account.html", mode="login", email=email, error="로그인 서비스를 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
                else:
                    error = "이메일 또는 비밀번호를 확인해 주세요."
            except UnconfirmedEmail:
                error = "이메일 인증을 완료한 뒤 로그인해 주세요."
            except _errors as exc:
                _log_failure("로그인", exc)
                return render_template("auth/account.html", mode="login", email=email, error="로그인 서비스를 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
    return render_template("auth/account.html", mode="login", email=email, error=error)


@auth_bp.get("/microsoft")
def microsoft():
    return _oauth("azure")


@auth_bp.get("/kakao")
def kakao():
    return _oauth("kakao")


def _oauth(provider):
    storage = SyncMemoryStorage()
    try:
        client = get_supabase_client(storage=storage)
        options = {"redirect_to": _site_url("auth.callback")}
        if provider == "azure":
            options["scopes"] = "email"
        result = client.auth.sign_in_with_oauth({"provider": provider, "options": options})
        target = urlsplit(result.url)
        project = urlsplit(current_app.config["SUPABASE_URL"])
        if target.scheme != project.scheme or target.netloc != project.netloc or target.path != "/auth/v1/authorize":
            raise ValueError("로그인 주소가 올바르지 않습니다.")
        _remember_flow("oauth", storage)
        return redirect(result.url)
    except _errors as exc:
        _log_failure("소셜 로그인", exc)
        flash("소셜 로그인을 시작하지 못했습니다. 잠시 후 다시 시도해 주세요.", "error")
        return redirect(url_for("auth.login"))


@auth_bp.get("/callback")
def callback():
    try:
        client, result, user = _exchange("oauth")
        _start_login(user, result.session)
        return redirect(url_for("main.mypage"))
    except _errors as exc:
        _log_failure("소셜 로그인", exc)
        return _invalid_link()


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        check_csrf()
        email = request.form.get("email", "").strip()
        if not email:
            return render_template("auth/account.html", mode="forgot", error="이메일을 입력해 주세요.")
        storage = SyncMemoryStorage()
        try:
            client = get_supabase_client(storage=storage)
            client.auth.reset_password_for_email(email, {"redirect_to": _site_url("auth.reset_password")})
            _remember_flow("recovery", storage)
        except AuthApiError as exc:
            if exc.status >= 500 or exc.status == 429:
                _log_failure("비밀번호 재설정 요청", exc)
                return render_template("auth/account.html", mode="forgot", error="요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
        except _errors as exc:
            _log_failure("비밀번호 재설정 요청", exc)
            return render_template("auth/account.html", mode="forgot", error="요청을 처리할 수 없습니다. 잠시 후 다시 시도해 주세요."), 503
        return render_template("auth/account.html", mode="forgot_done")
    return render_template("auth/account.html", mode="forgot")


@auth_bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "GET" and ("code" in request.args or "error" in request.args):
        try:
            client, result, user = _exchange("recovery")
            session["recovery_flow"] = current_app.session_interface.create_flow("reset", {
                "id": str(user.id), "email": user.email,
                "access_token": result.session.access_token, "refresh_token": result.session.refresh_token,
            }, lifetime=900)
            return redirect(url_for("auth.reset_password"))
        except _errors as exc:
            _log_failure("복구 링크", exc)
            return _invalid_link()

    flow_id = session.get("recovery_flow")
    recovery = current_app.session_interface.get_flow(flow_id, "reset")
    if not recovery:
        session.pop("recovery_flow", None)
        return _invalid_link()
    if request.method == "POST":
        check_csrf()
        password = request.form.get("password", "")
        error = _password_error(recovery["email"], password, request.form.get("password_confirm", ""))
        if error:
            return render_template("auth/account.html", mode="reset", error=error)
        session.pop("recovery_flow", None)
        recovery = current_app.session_interface.get_flow(flow_id, "reset", consume=True)
        if not recovery:
            return _invalid_link()
        try:
            client = get_supabase_client()
            restored = client.auth.set_session(recovery["access_token"], recovery["refresh_token"])
            if not restored.user or str(restored.user.id) != recovery["id"] or not restored.user.email_confirmed_at:
                raise ValueError("복구 사용자를 확인할 수 없습니다.")
            client.auth.update_user({"password": password})
            try:
                client.auth.sign_out({"scope": "local"})
            except _errors as exc:
                _log_failure("복구 세션 종료", exc)
                flash("비밀번호는 변경되었지만 복구 세션 종료를 확인하지 못했습니다. 다시 로그인해 주세요.", "error")
            else:
                flash("비밀번호가 변경되었습니다. 다시 로그인해 주세요.", "success")
            return redirect(url_for("auth.login"))
        except _errors as exc:
            _log_failure("비밀번호 변경", exc)
            flash("비밀번호를 변경하지 못했습니다. 복구 링크를 다시 요청해 주세요.", "error")
            return redirect(url_for("auth.forgot_password"))
    return render_template("auth/account.html", mode="reset")


@auth_bp.post("/logout")
def logout():
    check_csrf()
    failed = False
    try:
        credentials = session.get("credentials")
        if credentials:
            client = get_supabase_client()
            client.auth.set_session(credentials["access_token"], credentials["refresh_token"])
            client.auth.sign_out({"scope": "local"})
    except _errors as exc:
        _log_failure("Supabase 로그아웃", exc)
        failed = True
    finally:
        session.clear()
    if failed:
        flash("이 기기에서는 로그아웃했지만 원격 세션 종료를 확인하지 못했습니다.", "error")
        current_app.session_interface.regenerate(session)
    return redirect(url_for("main.index"))
