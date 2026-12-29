"""Health check endpoints."""

from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

bp = Blueprint("health", __name__, url_prefix="/api/v1/health")


@bp.route("/live", methods=["GET"])
def live():
    """Liveness probe endpoint.

    Always returns 200 if the application is running.
    Used by orchestrators (Kubernetes, Docker, etc.) to detect if the process is alive.
    """
    return jsonify({"status": "alive"}), 200


@bp.route("/ready", methods=["GET"])
def ready():
    """Readiness probe endpoint. Admin-only.

    Returns 200 if the application is ready to serve requests.
    Checks include:
    - Catalogue database is accessible
    - Data root is initialized
    - Configuration is valid

    This endpoint requires admin privileges. Other requests return 403, or 401 for
    an expired or revoked session.
    """
    # Require admin authorization
    from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
    from flask_jwt_extended.exceptions import NoAuthorizationError
    from sqlalchemy.exc import SQLAlchemyError
    from sqlalchemy.orm import scoped_session

    from litfoundry.api.errors import ApiError
    from litfoundry.catalog import User

    try:
        verify_jwt_in_request()
        user_id = get_jwt_identity()

        db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
        try:
            user = db_session.query(User).filter_by(id=user_id).first()
            if not user or user.role != "admin" or not user.active:
                raise ApiError(code="FORBIDDEN", status=403, message="Admin access required")
        finally:
            db_session.remove()
    except ApiError as error:
        # Preserve a stale-token 401 but don't disclose diagnostics without a
        # successful catalogue lookup establishing administrator status.
        if error.status != 503:
            raise
        raise ApiError(code="FORBIDDEN", status=403, message="Admin access required") from None
    except (NoAuthorizationError, SQLAlchemyError):
        raise ApiError(code="FORBIDDEN", status=403, message="Admin access required") from None

    # Share host-side checks and version summaries. Only expose after the
    # administrator authorization above has completed.
    from litfoundry.status import check_status

    root = current_app.config.get("DATA_ROOT")
    if not root:
        return jsonify({"status": "not_ready", "reason": "Data root not configured"}), 503
    result = check_status(Path(root))

    # Configuration is explicitly allowlisted; never dump app.config.
    def config_list(key: str) -> list[str]:
        value = current_app.config.get(key, "")
        return [part.strip() for part in str(value or "").split(",") if part.strip()]

    diagnostics = {
        "version": result["version"],
        "pythonVersion": result["python_version"],
        "framework": result["framework"],
        "database": result["database"],
        "runMode": current_app.config.get("LITFOUNDRY_RUN_MODE") or "not configured",
        "hostname": request.host,
        "environment": (
            "testing"
            if current_app.testing
            else "development"
            if current_app.debug
            else "production"
        ),
        "trustedProxies": config_list("LITFOUNDRY_TRUSTED_PROXIES"),
        "allowedHosts": config_list("LITFOUNDRY_ALLOWED_HOSTS"),
        "port": current_app.config.get("LITFOUNDRY_PORT"),
    }
    ready_status = result["healthy"]
    checks = result["checks"]
    failures = [
        check.get("reason", name) for name, check in checks.items() if check["status"] == "failed"
    ]
    return jsonify(
        {
            "status": "ready" if ready_status else "not_ready",
            "checks": {name: check["status"] for name, check in checks.items()},
            "checkDetails": checks,
            "system": diagnostics,
            "migrations": result["migrations"],
            **({"reason": "; ".join(failures)} if failures else {}),
        }
    ), (200 if ready_status else 503)
