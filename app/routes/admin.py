from functools import wraps

from flask import Blueprint, current_app, g, render_template, request

from app.routes.auth import check_csrf, login_required
from app.routes.cart import _errors, _expired_response, _uuid
from app.routes.main import _profile_for_user, _restore_current_user


admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            client, user = _restore_current_user()
            user_id = _uuid(str(user.id))
            if not user_id:
                raise ValueError("관리자 식별자를 확인할 수 없습니다.")
            profile = _profile_for_user(client, user_id, "id,role")
        except _errors as exc:
            expired = _expired_response(exc)
            if expired is not None:
                return expired
            current_app.logger.warning("관리자 권한 확인 실패: %s", type(exc).__name__)
            return render_template(
                "auth/error.html", message="관리자 권한을 확인하지 못했습니다. 잠시 후 다시 시도해 주세요."
            ), 503
        if not profile or profile.get("role") != "admin":
            return render_template("auth/error.html", message="관리자만 접근할 수 있습니다."), 403
        g.admin_user_id = user_id
        return view(*args, **kwargs)
    return wrapped


@login_required
@admin_required
def _check_admin_request():
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        check_csrf()


@admin_bp.before_app_request
def protect_admin_paths():
    if request.path == "/admin" or request.path.startswith("/admin/"):
        return _check_admin_request()


@admin_bp.get("/")
@admin_bp.get("")
def index():
    return render_template("admin/index.html")


from app.routes.admin_products import admin_products_bp
from app.routes.admin_orders import admin_orders_bp
from app.routes.admin_refunds import admin_refunds_bp

admin_bp.register_blueprint(admin_products_bp)
admin_bp.register_blueprint(admin_orders_bp)
admin_bp.register_blueprint(admin_refunds_bp)
