"""Flask application factory for the Franchise Management System backend."""

from __future__ import annotations

import os
from typing import Any

from flask import Flask
from flask_cors import CORS
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix

from .extensions import db, migrate, limiter


def create_app(
    config_object: str | None = None,
    *,
    register_blueprints_flag: bool = True,
) -> Flask:
    """Create and configure the Flask application."""

    load_dotenv()

    _backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(__name__, instance_path=_backend_dir, instance_relative_config=True)

    # Ensure debug mode is set when running in development
    if os.environ.get("FLASK_ENV") == "development":
        app.debug = True

    # Use ProxyFix to ensure rate limiter gets correct client IP behind proxy (Task 11)
    app.wsgi_app = ProxyFix(
        app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1
    )

    flask_secret = os.environ.get("SECRET_KEY", "dev-flask-secret")

    _default_db_uri = "sqlite:///relay.db"
    db_uri = (
        os.environ.get("DATABASE_URI")
        or os.environ.get("DATABASE_URL")
        or _default_db_uri
    )
    if db_uri.startswith("postgres://"):
        db_uri = db_uri.replace("postgres://", "postgresql+psycopg://", 1)
    elif db_uri.startswith("postgresql://"):
        db_uri = db_uri.replace("postgresql://", "postgresql+psycopg://", 1)

    default_config: dict[str, Any] = {
        "SECRET_KEY": flask_secret,
        "SQLALCHEMY_DATABASE_URI": db_uri,
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "SQLALCHEMY_ENGINE_OPTIONS": {
            "pool_pre_ping": True,
            "pool_recycle": 300,
        },
        "MAX_CONTENT_LENGTH": 5 * 1024 * 1024,  # 5 MB upload limit
    }

    app.config.from_mapping(default_config)

    if config_object:
        app.config.from_object(config_object)

    if app.config.get("SECRET_KEY") == "dev-flask-secret" and not app.debug and not app.testing:
        raise RuntimeError(
            "SECRET_KEY must be set in production. "
            "Set the SECRET_KEY environment variable."
        )

    register_extensions(app)
    if register_blueprints_flag:
        register_blueprints(app)

    @app.get("/api/health")
    @limiter.exempt
    def health_check():
        """Lightweight health check endpoint for hosting providers."""
        return {"status": "ok"}, 200

    return app


def register_extensions(app: Flask) -> None:
    """Initialize third-party extensions for the app."""

    db.init_app(app)
    migrate.init_app(app, db)
    limiter.init_app(app)

    cors_origins_env = os.environ.get("CORS_ORIGINS", "").strip()
    if cors_origins_env:
        origins = [
            origin.strip()
            for origin in cors_origins_env.split(",")
            if origin.strip()
        ]
        CORS(app, origins=origins)
    else:
        CORS(app)

    # Import models after extension initialization to register metadata
    from . import models  # noqa: F401  pylint: disable=unused-import


def register_blueprints(app: Flask) -> None:
    """Attach route blueprints to the app."""

    from .routes.auth_routes import auth_bp
    from .routes.registration_routes import registration_bp
    from .routes.branch_routes import branch_bp
    from .routes.dashboard_routes import dashboard_bp
    from .routes.franchise_routes import franchise_bp
    from .routes.application_routes import application_bp
    from .routes.inventory_routes import inventory_bp
    from .routes.request_routes import request_bp
    from .routes.report_routes import report_bp
    from .routes.sales_routes import sales_bp
    from .routes.catalog_routes import catalog_bp
    from .routes.royalty_routes import royalty_bp
    from .routes.user_routes import user_bp
    from .routes.expense_routes import expense_bp
    from .routes.file_routes import file_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(registration_bp)
    app.register_blueprint(branch_bp)
    app.register_blueprint(franchise_bp)
    app.register_blueprint(application_bp)
    app.register_blueprint(sales_bp)
    app.register_blueprint(catalog_bp)
    app.register_blueprint(inventory_bp)
    app.register_blueprint(request_bp)
    app.register_blueprint(report_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(royalty_bp)
    app.register_blueprint(user_bp)
    app.register_blueprint(expense_bp)
    app.register_blueprint(file_bp)


def shell_context() -> dict[str, Any]:
    """Provide objects to the Flask shell context."""

    from . import models

    context: dict[str, Any] = {"db": db}
    context.update(
        {name: getattr(models, name) for name in dir(models) if name[0].isupper()}
    )
    return context
