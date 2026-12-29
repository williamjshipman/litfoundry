"""Middleware for application-data writes and maintenance coordination."""

import functools

from flask import current_app, request
from flask_jwt_extended import verify_jwt_in_request
from sqlalchemy.engine import Engine

from litfoundry.api.errors import ApiError, catalogue_unavailable_error, handle_api_error
from litfoundry.jobs.write import BarrierFrozen, WriteCoordinator


def setup_write_coordination(app):
    """Install a coordinator using the configured catalogue session's engine."""
    engine = app.config["DB_SESSION_FACTORY"].session_factory.kw.get("bind")
    if isinstance(engine, Engine):
        app.config.setdefault("write_coordinator", WriteCoordinator(engine))


def mutating_route(func=None, *, project_scoped=False, authenticated=True, admin_only=False):
    """Register an application-data write while its endpoint runs.

    Catalogue writes (including project provisioning and lifecycle changes)
    use an unscoped registry entry so they can coordinate with maintenance
    without falsely blocking the very project they are trying to drain.
    Existing-project writes can use project_scoped=True after authorization.
    """

    def decorator(f):
        @functools.wraps(f)
        def decorated_function(*route_args, **route_kwargs):
            # Authenticate before touching the writer registry. Bootstrap is
            # the sole unauthenticated application-data mutation.
            if admin_only:
                from litfoundry.api.admin import require_admin

                require_admin()
            elif authenticated:
                verify_jwt_in_request()
            coordinator = current_app.config.get("write_coordinator")
            if coordinator is None:
                raise catalogue_unavailable_error()
            project_id = None
            if project_scoped:
                project_id = (request.view_args or {}).get("project_id")
                if project_id is None:
                    raise ApiError("VALIDATION_ERROR", 400, "Project ID required")
            try:
                with coordinator.write_unit(project_id=project_id):
                    return f(*route_args, **route_kwargs)
            except BarrierFrozen:
                response = handle_api_error(
                    ApiError("MAINTENANCE_IN_PROGRESS", 503, "Maintenance in progress")
                )
                response.headers["Retry-After"] = "2"
                return response
            except RuntimeError as exc:
                if str(exc) in {"PROJECT_BUSY", "RECORD_LOCKED", "PROJECT_UNAVAILABLE"}:
                    if str(exc) == "PROJECT_UNAVAILABLE":
                        raise ApiError(
                            "CONFLICT",
                            409,
                            "Project unavailable",
                            {"detail": "PROJECT_UNAVAILABLE"},
                        ) from exc
                    raise ApiError(str(exc), 409, str(exc)) from exc
                raise

        return decorated_function

    return decorator(func) if callable(func) else decorator
