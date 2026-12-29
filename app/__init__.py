import os
import logging
from datetime import timedelta
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import Flask, session


def _boolean_setting(value, name="SESSION_COOKIE_SECURE"):
    if isinstance(value, bool):
        return value
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    raise ValueError(f"{name}는 true 또는 false여야 합니다.")


def create_app(test_config=None):
    """환경 설정을 읽고 쇼핑몰 앱을 만듭니다."""
    load_dotenv()
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    app.secret_key = os.getenv("FLASK_SECRET_KEY")
    app.config.update(
        SUPABASE_URL=os.getenv("SUPABASE_URL", ""),
        SUPABASE_PUBLISHABLE_KEY=os.getenv("SUPABASE_PUBLISHABLE_KEY", ""),
        SUPABASE_SECRET_KEY=os.getenv("SUPABASE_SECRET_KEY", ""),
        ENABLE_MOCK_PAYMENT=_boolean_setting(os.getenv("ENABLE_MOCK_PAYMENT", "false"), "ENABLE_MOCK_PAYMENT"),
        SITE_URL=os.getenv("SITE_URL", "http://localhost:5000").rstrip("/"),
        SESSION_DATABASE_PATH=os.getenv("SESSION_DATABASE_PATH") or os.path.join(app.instance_path, "sessions.sqlite3"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_boolean_setting(os.getenv("SESSION_COOKIE_SECURE", "false")),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=1),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    if test_config:
        app.config.update(test_config)
    app.config["SITE_URL"] = app.config["SITE_URL"].rstrip("/")
    app.config["SESSION_COOKIE_SECURE"] = _boolean_setting(app.config["SESSION_COOKIE_SECURE"])
    app.config["ENABLE_MOCK_PAYMENT"] = _boolean_setting(app.config["ENABLE_MOCK_PAYMENT"], "ENABLE_MOCK_PAYMENT")
    site = urlsplit(app.config["SITE_URL"])
    if site.scheme not in ("http", "https") or not site.hostname or site.username or site.password or site.query or site.fragment:
        raise ValueError("SITE_URL은 유효한 HTTP(S) 주소여야 합니다.")
    if site.scheme == "https" and not app.config["SESSION_COOKIE_SECURE"]:
        raise ValueError("HTTPS SITE_URL에서는 SESSION_COOKIE_SECURE=true가 필요합니다.")

    from app.session_store import SQLiteSessionInterface, SensitiveQueryFilter

    app.session_interface = SQLiteSessionInterface(app.config["SESSION_DATABASE_PATH"])
    for logger_name in ("werkzeug", "gunicorn.access"):
        logger = logging.getLogger(logger_name)
        if not any(isinstance(item, SensitiveQueryFilter) for item in logger.filters):
            logger.addFilter(SensitiveQueryFilter())

    from app.routes.auth import auth_bp, csrf_token
    from app.routes.main import main_bp
    from app.routes.cart import cart_bp
    from app.routes.order import order_bp
    from app.routes.admin import admin_bp
    from app.cart_pricing import format_cart_won
    from app.order_status import NEXT_ORDER_STATUSES, ORDER_STATUSES

    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(cart_bp)
    app.register_blueprint(order_bp)
    app.register_blueprint(admin_bp)

    app.add_template_filter(format_cart_won, "won")
    app.add_template_filter(format_cart_won, "cart_won")

    @app.context_processor
    def auth_context():
        return {
            "current_user": session.get("user"), "csrf_token": csrf_token,
            "order_statuses": ORDER_STATUSES, "next_order_statuses": NEXT_ORDER_STATUSES,
        }

    @app.after_request
    def protect_auth_responses(response):
        from flask import request

        if (request.path.startswith("/auth/") or request.path == "/mypage" or request.path.startswith("/mypage/")
                or request.path == "/cart" or request.path.startswith("/cart/")
                or request.path.startswith("/order/")
                or request.path == "/admin" or request.path.startswith("/admin/")
                or (request.path == "/" and (session.get("user") or session.get("credentials")))
                or (request.path.startswith("/products/") and session.get("user"))):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    return app
