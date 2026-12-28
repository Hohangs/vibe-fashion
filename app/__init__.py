import os
from datetime import timedelta
from decimal import Decimal

from dotenv import load_dotenv
from flask import Flask, session


def create_app():
    """환경 설정을 읽고 쇼핑몰 앱을 만듭니다."""
    load_dotenv()
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    app.secret_key = os.getenv("FLASK_SECRET_KEY")
    app.config.update(
        SUPABASE_URL=os.getenv("SUPABASE_URL", ""),
        SUPABASE_PUBLISHABLE_KEY=os.getenv("SUPABASE_PUBLISHABLE_KEY", ""),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "").lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=1),
        SESSION_REFRESH_EACH_REQUEST=False,
    )

    from app.routes.auth import auth_bp, csrf_token
    from app.routes.main import main_bp

    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp, url_prefix="/auth")

    @app.template_filter("won")
    def format_won(value):
        return f"{Decimal(str(value)):,.0f}원"

    @app.context_processor
    def auth_context():
        return {"current_user": session.get("user"), "csrf_token": csrf_token}

    return app
