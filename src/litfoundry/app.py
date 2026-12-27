"""Flask application factory."""

from flask import Flask, request
from flask_alembic import Alembic
from flask_jwt_extended import JWTManager
from werkzeug.exceptions import RequestEntityTooLarge

from litfoundry import __description__, __tagline__, __title__, __version__


def create_app(config: dict | None = None) -> Flask:
    """Create and configure the Flask application."""
    app = Flask(__name__)

    # Set metadata
    app.config["LITFOUNDRY_VERSION"] = __version__
    app.config["LITFOUNDRY_TITLE"] = __title__
    app.config["LITFOUNDRY_TAGLINE"] = __tagline__
    app.config["LITFOUNDRY_DESCRIPTION"] = __description__

    # Apply custom configuration
    if config:
        app.config.update(config)

    # Set request size limits (default 16MB for JSON, 512MB for uploads)
    if app.config["MAX_CONTENT_LENGTH"] is None:
        app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024  # 512MB for uploads
    app.config.setdefault("JSON_PAYLOAD_MAX_SIZE", 16 * 1024 * 1024)  # 16MB for JSON

    # Configure the catalogue without implicitly initializing it.
    from pathlib import Path
    from typing import Any

    from sqlalchemy.orm import Session, scoped_session, sessionmaker

    from litfoundry.api.errors import catalogue_unavailable_error
    from litfoundry.catalog import create_catalog_engine

    data_root = app.config.get("DATA_ROOT") or app.config.get("LITFOUNDRY_DATA_ROOT")

    class _UnavailableSessionFactory(sessionmaker[Session]):
        """Fail-fast sessionmaker with the standard scoped-session interface."""

        def __call__(self, **_kwargs: Any) -> Session:
            raise catalogue_unavailable_error()

    catalog_path = None
    if data_root is not None:
        if not isinstance(data_root, (str, Path)):
            raise TypeError("DATA_ROOT must be a path")
        data_root_path = Path(data_root)
        catalog_path = data_root_path / "catalog.sqlite"
        app.config["DATA_ROOT"] = data_root_path

    # Explicitly supplied session factories take precedence. Use the same
    # scoped-session interface even when there is no catalogue.
    if app.config.get("DB_SESSION_FACTORY") is None:
        try:
            if catalog_path is None:
                raise FileNotFoundError("No data root configured")
            engine = create_catalog_engine(catalog_path, require_existing=True)
        except FileNotFoundError:
            app.config["DB_SESSION_FACTORY"] = scoped_session(_UnavailableSessionFactory())
        else:
            app.config["DB_SESSION_FACTORY"] = scoped_session(sessionmaker(bind=engine))
    elif not isinstance(app.config["DB_SESSION_FACTORY"], scoped_session):
        app.config["DB_SESSION_FACTORY"] = scoped_session(app.config["DB_SESSION_FACTORY"])

    @app.teardown_appcontext
    def remove_catalog_session(_error: BaseException | None) -> None:
        app.config["DB_SESSION_FACTORY"].remove()

    from litfoundry.api.middleware import setup_write_coordination

    setup_write_coordination(app)

    # Configure JWT
    if not app.config.get("JWT_SECRET_KEY"):
        signing_key = app.config.get("SECRET_KEY")
        if signing_key is None and data_root is not None:
            from litfoundry.secrets import SecretManager

            manager = SecretManager(Path(data_root) / "secret_material")
            if manager.session_signing_key_path.is_file():
                signing_key = manager.get_session_signing_key()
        # Missing keys fail closed; the app factory must never generate a
        # replacement or use a shared default.
        app.config["JWT_SECRET_KEY"] = signing_key
    app.config.setdefault("JWT_TOKEN_LOCATION", ["cookies"])
    # The production server supplies its actual listener address. Fail closed
    # when it is unknown; only an explicit local workstation may use HTTP.
    app.config["JWT_COOKIE_SECURE"] = not (
        app.config.get("LITFOUNDRY_RUN_MODE") == "workstation"
        and app.config.get("LITFOUNDRY_BIND_ADDRESS") in ("127.0.0.1", "::1")
    )
    app.config.setdefault("JWT_COOKIE_CSRF_PROTECT", True)
    app.config.setdefault("JWT_REFRESH_COOKIE_PATH", "/api/v1/auth/refresh")
    app.config.setdefault("JWT_REFRESH_CSRF_COOKIE_PATH", "/")
    app.config.setdefault("JWT_COOKIE_SAMESITE", "Lax")
    app.config.setdefault("JWT_COOKIE_HTTPONLY", True)
    app.config.setdefault("JWT_ALGORITHM", "HS256")
    app.config.setdefault("JWT_ACCESS_TOKEN_EXPIRES", 15 * 60)  # 15 minutes

    # In testing mode, allow insecure cookies
    if app.config.get("TESTING"):
        app.config["JWT_COOKIE_SECURE"] = False

    # Initialize JWT
    from litfoundry.auth.sessions import configure_session_validation

    configure_session_validation(JWTManager(app))

    # Use custom JSON encoder for UUID and datetime serialization
    from litfoundry.api.serialization import LitFoundryJSONProvider

    app.json = LitFoundryJSONProvider(app)

    # Initialize Flask-Alembic for migrations
    Alembic(app)

    # Setup error handlers (must be before middleware and blueprints)
    from litfoundry.api.errors import setup_error_handlers

    setup_error_handlers(app)

    # Register blueprints
    from litfoundry.api import ad_directory, admin, auth, health, jobs, projects
    from litfoundry.api.frontend import setup_frontend_routes

    app.register_blueprint(health.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(ad_directory.bp)
    app.register_blueprint(auth.auth_bp)
    app.register_blueprint(auth.setup_bp)
    app.register_blueprint(projects.bp)
    app.register_blueprint(projects.users_bp)
    app.register_blueprint(projects.admin_bp)
    app.register_blueprint(projects.admin_users_bp)
    app.register_blueprint(jobs.jobs_bp)

    # Setup frontend SPA shell routes (must be after all other routes so it matches last)
    setup_frontend_routes(app)

    # Setup middleware (proxy handling, host allowlist, and CORS)
    from litfoundry.middleware import setup_middleware

    # Parse trusted proxies and allowed hosts from config
    trusted_proxies = app.config.get("LITFOUNDRY_TRUSTED_PROXIES", "")
    if isinstance(trusted_proxies, str):
        trusted_proxies = [ip.strip() for ip in trusted_proxies.split(",") if ip.strip()]

    from litfoundry.config import Config

    allowed_hosts = app.config.get("LITFOUNDRY_ALLOWED_HOSTS", Config.LITFOUNDRY_ALLOWED_HOSTS)
    if isinstance(allowed_hosts, str):
        allowed_hosts = [host.strip() for host in allowed_hosts.split(",") if host.strip()]

    if not allowed_hosts:
        allowed_hosts = Config.LITFOUNDRY_ALLOWED_HOSTS.split(",")
    app.config["LITFOUNDRY_ALLOWED_HOSTS"] = ",".join(allowed_hosts)

    # Parse CORS origins from config
    cors_origins = app.config.get("LITFOUNDRY_CORS_ORIGINS", "")
    if isinstance(cors_origins, str):
        cors_origins = [origin.strip() for origin in cors_origins.split(",") if origin.strip()]

    setup_middleware(
        app,
        trusted_proxies=trusted_proxies or None,
        host_allowlist=allowed_hosts or None,
        cors_origins=cors_origins or None,
    )

    # Host and proxy validation must precede state-changing origin checks.
    from litfoundry.api.security import setup_security_middleware

    setup_security_middleware(app)

    @app.before_request
    def enforce_request_size() -> None:
        """Enforce the smaller JSON limit before any handler parses its body."""
        limit = request.max_content_length
        if request.is_json:
            json_limit = app.config["JSON_PAYLOAD_MAX_SIZE"]
            limit = json_limit if limit is None else min(limit, json_limit)
            request.max_content_length = limit
        if limit is not None and request.content_length is not None:
            if request.content_length > limit:
                raise RequestEntityTooLarge()
        elif request.is_json and limit is not None and request.environ.get("wsgi.input_terminated"):
            # For terminated streams without Content-Length, a LimitedStream
            # can return a truncated but valid JSON prefix. Read at most one
            # extra byte, cache the body for the handler, and reject overflow.
            request.max_content_length = limit + 1
            if len(request.get_data(cache=True)) > limit:
                raise RequestEntityTooLarge()
            request.max_content_length = limit

    return app
