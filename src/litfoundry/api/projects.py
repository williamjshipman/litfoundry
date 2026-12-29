"""Project API endpoints."""

import json
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from heapq import merge
from itertools import islice
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from uuid import UUID, uuid4

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
from flask_jwt_extended.exceptions import CSRFError
from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import scoped_session

from litfoundry.api.errors import ApiError, catalogue_unavailable_error, get_or_create_request_id
from litfoundry.api.middleware import mutating_route
from litfoundry.api.pagination import (
    check_if_match,
    create_etag,
    parse_offset_pagination,
    parse_pagination_params,
    sign_cursor,
    verify_cursor,
)
from litfoundry.api.validation import json_object
from litfoundry.auth.authorization import AccessLevel, authorize, project_permission
from litfoundry.catalog.models import AuditEvent, ProjectACL, ProjectDirectory, User
from litfoundry.filesystem import validate_contained_path
from litfoundry.jobs.write import BarrierFrozen
from litfoundry.project_files import StagedProvisioning
from litfoundry.project_health import flag_if_damaged, is_busy, is_damage
from litfoundry.project_manifest import ProjectManifest
from litfoundry.project_migrations import (
    create_project_database,
    create_project_engine,
    get_latest_project_schema_version,
    get_project_schema_version,
)

bp = Blueprint("projects", __name__, url_prefix="/api/v1/projects")

# Rate limiting: token bucket per user (30 requests per minute)
_rate_limit_buckets: dict[str, tuple[float, float]] = {}  # Tokens left and when
_rate_limit_lock = Lock()
_RATE_LIMIT_TOKENS = 30
_RATE_LIMIT_WINDOW_SECONDS = 60


def _check_rate_limit(user_id: str) -> bool:
    """Check if user has exceeded rate limit for user lookup."""
    with _rate_limit_lock:
        now = monotonic()
        # A bucket idle for a whole window is full again, the same as no bucket.
        for idle in [
            key
            for key, (_, updated) in _rate_limit_buckets.items()
            if now - updated >= _RATE_LIMIT_WINDOW_SECONDS
        ]:
            del _rate_limit_buckets[idle]

        tokens, updated = _rate_limit_buckets.get(user_id, (_RATE_LIMIT_TOKENS, now))
        refill = (now - updated) * _RATE_LIMIT_TOKENS / _RATE_LIMIT_WINDOW_SECONDS
        tokens = min(_RATE_LIMIT_TOKENS, tokens + refill)
        allowed = tokens >= 1
        _rate_limit_buckets[user_id] = (tokens - 1 if allowed else tokens, now)
        return allowed


def log_admin_project_access(user_id: str, project_id: str):
    """Log admin access to a project to audit_events."""
    # A session of its own: the caller is still reading through the shared one.
    db_session = current_app.config["DB_SESSION_FACTORY"].session_factory()
    try:
        # Only log for admin users
        user = db_session.query(User).filter_by(id=user_id).first()
        if not user or user.role != "admin":
            return

        # Get project
        project = db_session.query(ProjectDirectory).filter_by(id=project_id).first()
        if not project:
            return

        # Only log if admin doesn't own the project
        if project.owner_user_id == user_id:
            return

        # Log the access
        event = AuditEvent(
            id=str(uuid4()),
            actor_user_id=user_id,
            action="project_opened",
            resource_type="project",
            resource_id=project_id,
            details=f"Admin opened project '{project.title}'",
            status="success",
            error_message=None,
            request_id=get_or_create_request_id(),
            ip_address=request.remote_addr or "unknown",
            created_at=datetime.now(timezone.utc),
        )
        db_session.add(event)
        db_session.commit()
    except Exception as e:
        current_app.logger.warning(f"Failed to log admin project access: {str(e)}")
    finally:
        db_session.close()


def _authenticated_user_id() -> str:
    """Verify the cookie JWT (including CSRF on unsafe methods)."""
    try:
        verify_jwt_in_request()
        identity = get_jwt_identity()
    except CSRFError:
        raise ApiError(code="FORBIDDEN", status=403, message="CSRF verification failed") from None
    except ApiError:
        raise
    except Exception:
        raise ApiError(
            code="UNAUTHENTICATED", status=401, message="Authentication required"
        ) from None
    if not isinstance(identity, str):
        raise ApiError(code="UNAUTHENTICATED", status=401, message="Authentication required")
    return identity


def _project_summary(
    project: ProjectDirectory, owner_name: str, caller_id: str, acl_role: str | None = None
) -> dict:
    owned = project.owner_user_id == caller_id
    return {
        "id": project.id,
        "title": project.title,
        "owner_user_id": project.owner_user_id,
        "owner_name": owner_name,
        "is_owned": owned,
        "is_shared": not owned and acl_role in ("viewer", "editor"),
        "public_access": project.public_access,
        "state_code": project.state_code,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


_TEXT_FIELDS = ("description", "objectives", "research_questions")


def _project_title(data: dict) -> str:
    title = data.get("title")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 512:
        raise ApiError(
            code="VALIDATION_ERROR", status=400, message="Title must contain 1 to 512 characters"
        )
    return title.strip()


def _project_text(data: dict, field: str) -> str | None:
    value = data.get(field)
    if value is not None and not isinstance(value, str):
        raise ApiError(code="VALIDATION_ERROR", status=400, message=f"{field} must be text")
    return value


def _project_database_error(error: Exception, project_id: str) -> ApiError:
    """Explain why a project database could not be used, and flag it if it is damaged.

    The caller must not hold the catalogue's write lock.
    """
    if is_busy(error):
        return ApiError("PROJECT_BUSY", 409, "The project is being changed; try again shortly")
    if is_damage(error):
        root = Path(current_app.config["DATA_ROOT"])
        try:
            flag_if_damaged(current_app.config["write_coordinator"], root, project_id)
        except (BarrierFrozen, OSError, ValueError, sqlite3.Error, SQLAlchemyError):
            # Housekeeping finds the damage later; this request fails either way.
            current_app.logger.exception("Could not record damage to project %s", project_id)
    return ApiError("CONFLICT", 409, "Project unavailable", {"detail": "PROJECT_UNAVAILABLE"})


@bp.route("", methods=["GET"])
def list_projects():
    """List discoverable projects with stable cursor pagination and filtering."""
    user_id = _authenticated_user_id()
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        user = db_session.query(User).filter_by(id=user_id).first()
        if not user or not user.active:
            raise ApiError(code="UNAUTHENTICATED", status=401, message="Authentication required")
        if user.must_change_password:
            raise ApiError(
                code="FORBIDDEN",
                status=403,
                message="Password change required",
                details={"detail": "PASSWORD_CHANGE_REQUIRED"},
            )

        pagination = parse_pagination_params(request.args)
        ownership = request.args.get("ownership", "all")
        state = request.args.get("state", "all")
        title = request.args.get("q", "").strip()
        if ownership not in ("all", "owned", "shared", "other"):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Invalid ownership filter")
        if state not in (
            "all",
            "active",
            "ready",
            "archived",
            "provisioning",
            "deleting",
            "quarantined",
            "error",
        ):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Invalid state filter")
        filters = {"user_id": user_id, "ownership": ownership, "state": state, "q": title}
        last_id = None
        if pagination.cursor is not None:
            cursor = verify_cursor(pagination.cursor)
            if (
                cursor is None
                or cursor.get("filters") != filters
                or not isinstance(cursor.get("last_id"), str)
            ):
                raise ApiError(code="VALIDATION_ERROR", status=400, message="Invalid cursor")
            last_id = cursor["last_id"]

        # Apply the authorization service's resolution order in SQL before paging:
        # admin, owner, explicit grant/deny, then public visibility.
        query = (
            db_session.query(ProjectDirectory, User.username, ProjectACL.role)
            .join(User, User.id == ProjectDirectory.owner_user_id)
            .outerjoin(
                ProjectACL,
                and_(ProjectACL.project_id == ProjectDirectory.id, ProjectACL.user_id == user_id),
            )
        )
        query = query.filter(ProjectDirectory.state_code != "deleting")
        owned = ProjectDirectory.owner_user_id == user_id
        explicit_grant = ProjectACL.role.in_(("viewer", "editor"))
        no_acl = ProjectACL.role.is_(None)
        if user.role != "admin":
            query = query.filter(
                or_(
                    owned,
                    explicit_grant,
                    and_(
                        no_acl,
                        ProjectDirectory.public_access.in_(
                            ("viewer", "editor"),
                        ),
                    ),
                )
            )
        if ownership == "owned":
            query = query.filter(owned)
        elif ownership == "shared":
            query = query.filter(~owned, explicit_grant)
        elif ownership == "other":
            query = query.filter(~owned, or_(no_acl, ~explicit_grant))
        if state == "active":
            query = query.filter(ProjectDirectory.state_code != "archived")
        elif state != "all":
            query = query.filter(ProjectDirectory.state_code == state)
        if title:
            query = query.filter(
                func.lower(ProjectDirectory.title).contains(title.lower(), autoescape=True)
            )

        total_count = query.count()
        offset = query.filter(ProjectDirectory.id <= last_id).count() if last_id else 0
        if last_id:
            query = query.filter(ProjectDirectory.id > last_id)

        # Fetch one extra row to detect a next page without returning it.
        limit = pagination.limit
        rows = query.order_by(ProjectDirectory.id).limit(limit + 1).all()
        page = rows[:limit]
        next_cursor = (
            sign_cursor({"filters": filters, "last_id": page[-1][0].id})
            if len(rows) > limit
            else None
        )
        return jsonify(
            {
                "items": [
                    _project_summary(project, name, user_id, role) for project, name, role in page
                ],
                "next_cursor": next_cursor,
                "pagination": {
                    "offset": offset,
                    "limit": limit,
                    "total": total_count,
                    "next_cursor": next_cursor,
                },
            }
        )
    finally:
        db_session.remove()


@bp.route("", methods=["POST"])
@mutating_route()
def create_project():
    """Provision a private project owned by the authenticated caller."""
    user_id = _authenticated_user_id()
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        user = db_session.query(User).filter_by(id=user_id).first()
        if not user or not user.active:
            raise ApiError(code="UNAUTHENTICATED", status=401, message="Authentication required")
        if user.must_change_password:
            raise ApiError(
                code="FORBIDDEN",
                status=403,
                message="Password change required",
                details={"detail": "PASSWORD_CHANGE_REQUIRED"},
            )
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Expected a JSON object")
        title = _project_title(data)
        metadata = {field: _project_text(data, field) for field in _TEXT_FIELDS}

        root = current_app.config.get("DATA_ROOT")
        if not root:
            raise catalogue_unavailable_error()
        data_root = Path(root).resolve()
        project_id = str(uuid4())
        relative_path = Path("projects") / project_id
        created_folder = None
        version = get_latest_project_schema_version()
        now = datetime.now(timezone.utc)
        try:
            # Validate both generated destinations before any writes, including symlinks.
            validate_contained_path(data_root, Path("projects") / f".staging-{project_id}")
            validate_contained_path(data_root, relative_path)
            if version < 1:
                raise RuntimeError("Project migrations are missing")
            staging = StagedProvisioning.create_staging_folder(data_root, project_id)
            created_folder = staging
            StagedProvisioning.create_project_subdirectories(staging)
            create_project_database(staging)
            if get_project_schema_version(staging) != version:
                raise RuntimeError("Project schema not current after migration")
            engine = create_project_engine(staging)
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text("""INSERT INTO project_info
                        (id, title, description, objectives, research_questions, revision,
                         created_at, updated_at)
                        VALUES (:id, :title, :description, :objectives, :research_questions,
                                1, :now, :now)"""),
                        {"id": project_id, "title": title, "now": now, **metadata},
                    )
            finally:
                engine.dispose()
            ProjectManifest.create_manifest(staging, project_id, version)

            # Keep provisioning state uncommitted. Publish the ready folder before
            # committing the catalogue entry; a failure rolls both back.
            project = ProjectDirectory(
                id=project_id,
                relative_path=relative_path.as_posix(),
                owner_user_id=user_id,
                public_access="none",
                state_code="provisioning",
                project_schema_version=version,
                title=title,
                created_at=now,
                updated_at=now,
            )
            db_session.add(project)
            db_session.flush()
            created_folder = StagedProvisioning.commit_staging_folder(data_root, project_id)
            project.state_code = "ready"
            db_session.add(
                AuditEvent(
                    id=str(uuid4()),
                    actor_user_id=user_id,
                    action="project_created",
                    resource_type="project",
                    resource_id=project_id,
                    details=None,
                    status="success",
                    error_message=None,
                    request_id=get_or_create_request_id(),
                    ip_address=request.remote_addr or "unknown",
                    created_at=now,
                )
            )
            response = jsonify(
                {**_project_summary(project, user.username, user_id), **metadata, "revision": 1}
            )
            response.headers["ETag"] = create_etag(1)
            response.headers["Location"] = f"/api/v1/projects/{project_id}"
            db_session.commit()
        except Exception as exc:
            db_session.rollback()
            if created_folder is not None:
                # Remove only the staging/final folder successfully allocated by
                # this request, never a pre-existing collision or a symlink escape.
                try:
                    relative_created = created_folder.relative_to(data_root)
                    resolved = validate_contained_path(data_root, relative_created)
                    if not created_folder.is_symlink() and resolved.is_dir():
                        shutil.rmtree(resolved)
                except (OSError, ValueError):
                    current_app.logger.exception("Failed to clean project provisioning folder")
            current_app.logger.exception("Project provisioning failed")
            raise ApiError(
                code="INTERNAL_ERROR", status=500, message="Failed to create project"
            ) from exc
        return response, 201
    finally:
        db_session.remove()


@bp.route("/<project_id>", methods=["GET"])
@project_permission(AccessLevel.VIEWER)
def get_project(project_id: str):
    """Get a project's current overview from the catalogue and project database."""
    user = getattr(request, "project_user", None)
    if not isinstance(user, User):
        raise ApiError(code="UNAUTHENTICATED", status=401, message="Authentication required")
    if user.must_change_password:
        raise ApiError(
            code="FORBIDDEN",
            status=403,
            message="Password change required",
            details={"detail": "PASSWORD_CHANGE_REQUIRED"},
        )
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        project = db_session.query(ProjectDirectory).filter_by(id=project_id).first()
        if not project:
            raise ApiError(code="NOT_FOUND", status=404, message="Project not found")
        if project.state_code not in ("ready", "archived") or (
            project.project_schema_version != get_latest_project_schema_version()
        ):
            raise ApiError(
                code="CONFLICT",
                status=409,
                message="Project unavailable",
                details={"detail": "PROJECT_UNAVAILABLE"},
            )

        try:
            root = Path(current_app.config["DATA_ROOT"])
            path = validate_contained_path(root, Path(project.relative_path) / "project.sqlite")
            # Read-only: opening the workspace must never recreate a missing database.
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                row = conn.execute(
                    "SELECT description, objectives, research_questions, revision "
                    "FROM project_info WHERE id = ?",
                    (project_id,),
                ).fetchone()
            if row is None:
                raise ValueError("Project metadata not found")
        except (OSError, ValueError, sqlite3.Error) as e:
            raise _project_database_error(e, project_id) from e
        user_id = get_jwt_identity()
        log_admin_project_access(user_id, project_id)
        return _project_details(
            db_session,
            project,
            user_id,
            dict(zip(_TEXT_FIELDS, row[:3])),
            row[3],
            request.project_decision.level,  # type: ignore[attr-defined]
        )
    finally:
        db_session.remove()


def _project_details(db_session, project, user_id, metadata, revision, access_level):
    """Build the response that describes one project, with its revision as the ETag."""
    role = (
        db_session.query(ProjectACL.role).filter_by(user_id=user_id, project_id=project.id).scalar()
    )
    response = jsonify(
        {
            **_project_summary(project, project.owner.username, user_id, role),
            **metadata,
            "revision": revision,
            "access_level": access_level.value,
        }
    )
    response.headers["ETag"] = create_etag(revision)
    return response


@bp.route("/<project_id>", methods=["PATCH"])
@project_permission(AccessLevel.EDITOR)
@mutating_route(project_scoped=True)
def update_project(project_id: str):
    """Change a project's title, description, objectives or research questions.

    Requires edit rights and an If-Match header with the current revision.
    """
    data = json_object()
    changes: dict[str, str | None] = {
        field: _project_text(data, field) for field in _TEXT_FIELDS if field in data
    }
    if "title" in data:
        changes["title"] = _project_title(data)
    if not changes:
        raise ApiError("VALIDATION_ERROR", 400, "No project details to change")

    user_id = get_jwt_identity()
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        project = db_session.get(ProjectDirectory, project_id)
        if project is None:
            raise ApiError(code="NOT_FOUND", status=404, message="Project not found")
        root = Path(current_app.config["DATA_ROOT"])
        try:
            path = validate_contained_path(root, Path(project.relative_path) / "project.sqlite")
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
            ) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN IMMEDIATE")
                return _save_project_details(conn, db_session, project_id, user_id, changes)
        except (OSError, ValueError, sqlite3.Error) as error:
            db_session.rollback()
            raise _project_database_error(error, project_id) from error
    finally:
        db_session.remove()


def _save_project_details(conn, db_session, project_id, user_id, changes):
    """Save details in the project database and the catalogue, or in neither."""
    # Access may have changed since the request was admitted.
    db_session.execute(text("BEGIN IMMEDIATE"))
    db_session.expire_all()
    project = db_session.get(ProjectDirectory, project_id)
    user = db_session.get(User, user_id)
    access = authorize(user, project_id, db_session()) if user else None
    if access is None or not access.allows_action(AccessLevel.EDITOR):
        raise ApiError(code="FORBIDDEN", status=403, message="Requires editor access or higher")
    # A failed migration leaves a project ready, with only its version out of date.
    outdated = project.project_schema_version != get_latest_project_schema_version()
    if project.state_code != "ready" or outdated:
        detail = "PROJECT_ARCHIVED" if project.state_code == "archived" else "PROJECT_UNAVAILABLE"
        raise ApiError("CONFLICT", 409, "Project unavailable for changes", {"detail": detail})

    row = conn.execute(
        "SELECT title, description, objectives, research_questions, revision, updated_at "
        "FROM project_info WHERE id = ?",
        (project_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Project metadata not found")
    revision = row["revision"]
    if not check_if_match(revision):
        raise ApiError(
            "CONFLICT",
            409,
            "The project was changed by someone else, or the request names no revision",
            {"current_etag": create_etag(revision), "revision": revision},
        )

    old = dict(row)
    new = {**old, **changes}
    if new == old and new["title"] == project.title:
        return _project_details(
            db_session,
            project,
            user_id,
            {field: old[field] for field in _TEXT_FIELDS},
            revision,
            access.level,
        )

    def store(values, current_revision, updated_at):
        conn.execute(
            "UPDATE project_info SET title = ?, description = ?, objectives = ?, "
            "research_questions = ?, revision = ?, updated_at = ? WHERE id = ? AND revision = ?",
            (
                values["title"],
                *(values[field] for field in _TEXT_FIELDS),
                current_revision + 1,
                updated_at,
                project_id,
                current_revision,
            ),
        )

    now = datetime.now(timezone.utc)
    store(new, revision, now.strftime("%Y-%m-%d %H:%M:%S.%f"))
    revision += 1
    fields = sorted(field for field in changes if new[field] != old[field])
    project.title = new["title"]
    project.updated_at = now
    _lifecycle_audit(
        db_session, user_id, project_id, "project_updated", {"fields": fields, "revision": revision}
    )
    db_session.flush()
    response = _project_details(
        db_session,
        project,
        user_id,
        {field: new[field] for field in _TEXT_FIELDS},
        revision,
        access.level,
    )
    conn.execute("COMMIT")
    try:
        db_session.commit()
    except BaseException:
        try:
            # Another editor may hold the project database and wait for the catalogue.
            db_session.rollback()
            # Restore the details under a newer revision, because someone may already
            # have read the one that is being withdrawn. If someone has even replaced
            # it, their change stays.
            store(old, revision, old["updated_at"])
        except (sqlite3.Error, SQLAlchemyError):
            current_app.logger.exception("Could not undo the edit of project %s", project_id)
        raise
    return response


def _lifecycle_owner(db_session, project_id):
    """Load the current owner/admin under the SQLite write transaction."""
    user_id = _authenticated_user_id()
    user = db_session.query(User).filter_by(id=user_id).first()
    if not user or not user.active:
        raise ApiError(code="UNAUTHENTICATED", status=401, message="Authentication required")
    if user.must_change_password:
        raise ApiError(
            code="FORBIDDEN",
            status=403,
            message="Password change required",
            details={"detail": "PASSWORD_CHANGE_REQUIRED"},
        )
    project = db_session.query(ProjectDirectory).filter_by(id=project_id).first()
    if not project:
        raise ApiError(code="NOT_FOUND", status=404, message="Project not found")
    if user.role != "admin" and project.owner_user_id != user_id:
        decision = authorize(user, project_id, db_session())
        if project.state_code == "deleting" or decision.level == AccessLevel.NONE:
            raise ApiError(code="NOT_FOUND", status=404, message="Project not found")
        raise ApiError(code="FORBIDDEN", status=403, message="Owner or administrator required")
    return user, project


def _lifecycle_audit(db_session, user_id, project_id, action, details=None):
    db_session.add(
        AuditEvent(
            id=str(uuid4()),
            actor_user_id=user_id,
            action=action,
            resource_type="project",
            resource_id=project_id,
            status="success",
            details=json.dumps(details, sort_keys=True) if details is not None else None,
            error_message=None,
            request_id=get_or_create_request_id(),
            ip_address=request.remote_addr or "unknown",
            created_at=datetime.now(timezone.utc),
        )
    )


def _project_busy(db_session, project_id) -> bool:
    return bool(
        db_session.execute(
            text("""
        SELECT EXISTS(SELECT 1 FROM jobs WHERE project_id=:id
            AND status IN ('queued','running','cancelling'))
        OR EXISTS(SELECT 1 FROM active_writers WHERE project_id=:id)
        """),
            {"id": project_id},
        ).scalar()
    )


def _set_archive_state(project_id: str, target: str):
    current_app.config["write_coordinator"].reclaim_abandoned_writers()
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Serialize lifecycle transitions against job claims and writer registration.
        db_session.execute(text("BEGIN IMMEDIATE"))
        user, project = _lifecycle_owner(db_session, project_id)
        expected = "archived" if target == "ready" else "ready"
        if project.state_code not in (expected, target):
            raise ApiError(
                code="CONFLICT",
                status=409,
                message="Project unavailable",
                details={"detail": "PROJECT_UNAVAILABLE"},
            )
        if project.state_code != target:
            if target == "archived" and _project_busy(db_session, project_id):
                raise ApiError(
                    code="PROJECT_BUSY", status=409, message="Project has active jobs or writers"
                )
            project.state_code = target
            project.updated_at = datetime.now(timezone.utc)
            _lifecycle_audit(
                db_session,
                user.id,
                project_id,
                "project_archived" if target == "archived" else "project_unarchived",
            )
        response = jsonify(_project_summary(project, project.owner.username, user.id))
        db_session.commit()
        return response
    finally:
        db_session.remove()


@bp.route("/<project_id>/archive", methods=["POST"])
@mutating_route()
def archive_project(project_id: str):
    """Archive a ready project; active operations must finish first."""
    return _set_archive_state(project_id, "archived")


@bp.route("/<project_id>/unarchive", methods=["POST"])
@mutating_route()
def unarchive_project(project_id: str):
    """Restore an archived project to ready."""
    return _set_archive_state(project_id, "ready")


@bp.route("/<project_id>", methods=["DELETE"])
@mutating_route()
def delete_project(project_id: str):
    """Revoke project access, drain jobs and move the folder to trash."""
    _authenticated_user_id()
    data = request.get_json(silent=True)
    if request.args.get("confirm") != "true" and not (
        isinstance(data, dict) and data.get("confirm") is True
    ):
        raise ApiError(
            code="VALIDATION_ERROR", status=400, message="Explicit confirmation required"
        )
    current_app.config["write_coordinator"].reclaim_abandoned_writers()
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        db_session.execute(text("BEGIN IMMEDIATE"))
        user, project = _lifecycle_owner(db_session, project_id)
        if project.state_code not in ("ready", "archived", "deleting"):
            raise ApiError(
                code="CONFLICT",
                status=409,
                message="Project unavailable",
                details={"detail": "PROJECT_UNAVAILABLE"},
            )
        root = Path(current_app.config["DATA_ROOT"]).resolve()
        # UUID-only filesystem names, never an arbitrary project ID or path.
        try:
            if str(UUID(project_id)) != project_id:
                raise ValueError("Invalid UUID")
            source_rel = Path("projects") / project_id
            target_rel = Path("trash") / project_id
            if project.relative_path not in (source_rel.as_posix(), target_rel.as_posix()):
                raise ValueError("Invalid catalogue project path")
            source = validate_contained_path(root, source_rel)
            target = validate_contained_path(root, target_rel)
            if (root / source_rel).is_symlink() or (root / target_rel).is_symlink():
                raise ValueError("Symlink project folder")
            if not target.parent.is_dir():
                raise ValueError("Trash directory missing")
            if source.exists() and (not source.is_dir() or target.exists()):
                raise ValueError("Project folder collision")
            if source.exists():
                ProjectManifest.validate_manifest(ProjectManifest.read_manifest(source), project_id)
            if not source.exists() and not (
                target.is_dir()
                and project.state_code == "deleting"
                and ProjectManifest.validate_manifest(
                    ProjectManifest.read_manifest(target), project_id
                )
            ):
                raise ValueError("Project folder missing")
        except (ValueError, OSError) as exc:
            raise ApiError(
                code="CONFLICT",
                status=409,
                message="Project folder unavailable",
                details={"detail": "PROJECT_UNAVAILABLE"},
            ) from exc

        if project.state_code != "deleting":
            project.state_code = "deleting"
            project.public_access = "none"
            project.updated_at = datetime.now(timezone.utc)
            db_session.query(ProjectACL).filter_by(project_id=project_id).delete()
            _lifecycle_audit(db_session, user.id, project_id, "project_deleting")
        db_session.execute(
            text("""
            UPDATE jobs SET status=CASE WHEN status='queued' THEN 'cancelled'
                  ELSE 'cancelling' END, updated_at=:now
            WHERE project_id=:id AND status IN ('queued','running')
            """),
            {"id": project_id, "now": datetime.now(timezone.utc)},
        )
        db_session.commit()

        # Never move a folder while any worker or registered writer could still
        # hold it open. A timeout leaves the inaccessible tombstone for retry.
        deadline = monotonic() + 2
        while True:
            db_session.execute(text("BEGIN IMMEDIATE"))
            user, project = _lifecycle_owner(db_session, project_id)
            if project.state_code != "deleting":
                raise ApiError(code="CONFLICT", status=409, message="Project state changed")
            if not _project_busy(db_session, project_id):
                break
            db_session.rollback()
            if monotonic() >= deadline:
                raise ApiError(
                    code="PROJECT_BUSY",
                    status=409,
                    message="Project jobs are still draining; retry deletion",
                )
            sleep(0.05)

        # Revalidate paths immediately before the filesystem operation.
        source = validate_contained_path(root, source_rel)
        target = validate_contained_path(root, target_rel)
        if source.exists():
            if target.exists() or (root / source_rel).is_symlink():
                raise ApiError(code="CONFLICT", status=409, message="Project folder collision")
            try:
                source.rename(target)
            except OSError as exc:
                raise ApiError(
                    code="PROJECT_BUSY",
                    status=409,
                    message="Project folder could not be moved; retry deletion",
                ) from exc
        if not target.is_dir() or not ProjectManifest.validate_manifest(
            ProjectManifest.read_manifest(target), project_id
        ):
            raise ApiError(code="CONFLICT", status=409, message="Trash folder unavailable")
        if project.relative_path != target_rel.as_posix():
            project.relative_path = target_rel.as_posix()
            project.updated_at = datetime.now(timezone.utc)
            _lifecycle_audit(db_session, user.id, project_id, "project_deleted")
        db_session.commit()
        return jsonify({"id": project_id, "state_code": "deleting", "deleted": True})
    finally:
        db_session.remove()


@bp.route("/<project_id>/sharing", methods=["GET"])
@project_permission(AccessLevel.VIEWER)
def get_sharing(project_id: str):
    """Get sharing settings and effective permissions for a project.

    Returns visibility, ACL entries, and effective permissions for each listed user.

    Returns:
        {
            "project_id": "uuid",
            "visibility": "none|viewer|editor",
            "acl": [
                {
                    "user_id": "uuid",
                    "role": "viewer|editor|deny",
                    "granted_at": "ISO8601"
                }
            ],
            "effective_permissions": [
                {
                    "user_id": "uuid",
                    "username": "user",
                    "access_level": "viewer|editor|owner|admin",
                    "rule": "owner|admin|explicit_grant|explicit_deny|public_access|default_deny"
                }
            ]
        }

    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Verify project exists
        project = db_session.query(ProjectDirectory).filter_by(id=project_id).first()
        if not project:
            raise ApiError(code="NOT_FOUND", status=404, message="Project not found")

        # Get ACL entries
        acl_entries = db_session.query(ProjectACL).filter_by(project_id=project_id).all()

        # Build ACL list
        acl_list = []
        for entry in acl_entries:
            acl_list.append(
                {
                    "user_id": entry.user_id,
                    "role": entry.role,
                    "granted_at": entry.granted_at.isoformat(),
                }
            )

        # Build effective permissions list
        # Include: owner, all ACL users, and public access users (if public)
        effective_perms = []

        # Owner
        owner = db_session.query(User).filter_by(id=project.owner_user_id).first()
        if owner:
            effective_perms.append(
                {
                    "user_id": owner.id,
                    "username": owner.username,
                    "access_level": "owner",
                    "rule": "owner",
                }
            )

        # ACL users
        for entry in acl_entries:
            user = db_session.query(User).filter_by(id=entry.user_id).first()
            if user:
                decision = authorize(user, project_id, db_session())
                effective_perms.append(
                    {
                        "user_id": user.id,
                        "username": user.username,
                        "access_level": decision.level.value,
                        "rule": decision.rule.value,
                    }
                )

        return jsonify(
            {
                "project_id": project_id,
                "visibility": project.public_access,
                "acl": acl_list,
                "effective_permissions": effective_perms,
            }
        )
    finally:
        db_session.remove()


@bp.route("/<project_id>/sharing", methods=["PUT"])
@project_permission(AccessLevel.OWNER)
@mutating_route(project_scoped=True)
def update_sharing(project_id: str):
    """Update sharing settings for a project.

    Only owners and admins can update sharing.

    Request body:
        {
            "visibility": "none|viewer|editor",  # Optional
            "public_edit_confirmation": true,     # Required if setting visibility to "editor"
            "acl": [
                {"user_id": "uuid", "role": "viewer|editor|deny"},
                ...
            ]
        }

    Returns the updated sharing settings.
    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Lock the catalogue transaction before reading the old sharing values.
        # The mutation and audit event must commit (or roll back) together.
        db_session.execute(text("BEGIN IMMEDIATE"))
        user, project = _lifecycle_owner(db_session, project_id)
        if project.state_code != "ready":
            raise ApiError(
                code="CONFLICT",
                status=409,
                message="Project unavailable for sharing changes",
                details={
                    "detail": (
                        "PROJECT_ARCHIVED"
                        if project.state_code == "archived"
                        else "PROJECT_UNAVAILABLE"
                    )
                },
            )

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Expected sharing object")

        old_acl = [
            {"user_id": entry.user_id, "role": entry.role}
            for entry in db_session.query(ProjectACL)
            .filter_by(project_id=project_id)
            .order_by(ProjectACL.user_id)
            .all()
        ]
        old = {"visibility": project.public_access, "acl": old_acl}
        visibility = data.get("visibility", project.public_access)
        if visibility not in ("none", "viewer", "editor"):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Invalid visibility value")
        if (
            "visibility" in data
            and visibility == "editor"
            and data.get("public_edit_confirmation") is not True
        ):
            raise ApiError(
                code="VALIDATION_ERROR", status=400, message="Public edit confirmation required"
            )

        new_acl = old_acl
        if "acl" in data:
            if not isinstance(data["acl"], list):
                raise ApiError(code="VALIDATION_ERROR", status=400, message="ACL must be a list")
            new_acl = []
            seen = set()
            for entry in data["acl"]:
                if not isinstance(entry, dict):
                    raise ApiError(code="VALIDATION_ERROR", status=400, message="Invalid ACL entry")
                user_id_acl = entry.get("user_id")
                role = entry.get("role")
                if (
                    not isinstance(user_id_acl, str)
                    or not user_id_acl
                    or role not in ("viewer", "editor", "deny")
                ):
                    raise ApiError(code="VALIDATION_ERROR", status=400, message="Invalid ACL entry")
                if user_id_acl in seen:
                    raise ApiError(
                        code="VALIDATION_ERROR", status=400, message="Duplicate ACL user"
                    )
                seen.add(user_id_acl)
                target_user = db_session.get(User, user_id_acl)
                if not target_user:
                    raise ApiError(
                        code="VALIDATION_ERROR", status=400, message="ACL user does not exist"
                    )
                if role == "deny" and target_user.role == "admin":
                    raise ApiError(
                        code="VALIDATION_ERROR", status=400, message="Cannot deny admin access"
                    )
                new_acl.append({"user_id": user_id_acl, "role": role})
            new_acl.sort(key=lambda entry: entry["user_id"])

        new = {"visibility": visibility, "acl": new_acl}
        if new != old:
            now = datetime.now(timezone.utc)
            project.public_access = visibility
            project.updated_at = now
            if new_acl != old_acl:
                # Preserve unchanged grants and their original timestamps.
                existing = {
                    entry.user_id: entry
                    for entry in db_session.query(ProjectACL).filter_by(project_id=project_id)
                }
                for entry in new_acl:
                    old_entry = existing.pop(entry["user_id"], None)
                    if old_entry is None:
                        db_session.add(
                            ProjectACL(
                                id=str(uuid4()),
                                project_id=project_id,
                                user_id=entry["user_id"],
                                role=entry["role"],
                                granted_at=now,
                                updated_at=now,
                            )
                        )
                    elif old_entry.role != entry["role"]:
                        old_entry.role = entry["role"]
                        old_entry.updated_at = now
                for old_entry in existing.values():
                    db_session.delete(old_entry)
            _lifecycle_audit(
                db_session, user.id, project_id, "sharing_changed", {"old": old, "new": new}
            )
        db_session.commit()

        # Return updated sharing settings
        return get_sharing(project_id)
    finally:
        db_session.remove()


def _audit_time_filter(name: str) -> str | None:
    """Parse a timestamp into UTC; missing bounds are open-ended."""
    value = request.args.get(name)
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        raise ApiError("VALIDATION_ERROR", 400, f"Invalid {name} timestamp") from None


@bp.route("/<project_id>/audit-events", methods=["GET"])
@project_permission(AccessLevel.VIEWER)
def get_audit_events(project_id: str):
    """Get audit events for a project.

    Merges catalogue audit events (sharing, admin access) with project audit events.
    Paginated and filterable by actor, action, and time.

    Query parameters:
        - actor_user_id: Filter by actor (optional)
        - action: Filter by action (optional)
        - limit: Maximum results (default 50, max 500)
        - offset: Results offset (default 0)

    Returns:
        {
            "items": [
                {
                    "id": "uuid",
                    "actor_user_id": "uuid",
                    "action": "project_opened",
                    "resource_type": "project",
                    "resource_id": "uuid",
                    "details": "Admin opened project",
                    "created_at": "ISO8601"
                }
            ],
            "pagination": {
                "offset": 0,
                "limit": 50,
                "total": 100
            }
        }

    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Verify project exists
        project = db_session.query(ProjectDirectory).filter_by(id=project_id).first()
        if not project:
            raise ApiError(code="NOT_FOUND", status=404, message="Project not found")

        if project.state_code not in ("ready", "archived") or (
            project.project_schema_version != get_latest_project_schema_version()
        ):
            raise ApiError(
                "CONFLICT", 409, "Project unavailable", {"detail": "PROJECT_UNAVAILABLE"}
            )
        actor = request.args.get("actor_user_id")
        action = request.args.get("action")
        limit, offset = parse_offset_pagination(50, 500)
        start = _audit_time_filter("start_time")
        end = _audit_time_filter("end_time")
        if start and end and start > end:
            raise ApiError("VALIDATION_ERROR", 400, "start_time must not follow end_time")

        # Filter and order each source identically; stream the merged page.
        stamp = func.julianday(AuditEvent.created_at)
        query = db_session.query(AuditEvent, stamp.label("stamp")).filter(
            AuditEvent.resource_type == "project", AuditEvent.resource_id == project_id
        )
        clauses = ["project_info_id = ?"]
        params = [project_id]
        if actor:
            query = query.filter(AuditEvent.actor_user_id == actor)
            clauses.append("actor_user_id = ?")
            params.append(actor)
        if action:
            query = query.filter(AuditEvent.action == action)
            clauses.append("action = ?")
            params.append(action)
        if start:
            query = query.filter(stamp >= func.julianday(start))
            clauses.append("julianday(created_at) >= julianday(?)")
            params.append(start)
        if end:
            query = query.filter(stamp <= func.julianday(end))
            clauses.append("julianday(created_at) <= julianday(?)")
            params.append(end)
        where = " AND ".join(clauses)

        def catalogue_row(event, timestamp):
            return (
                timestamp,
                event.id,
                0,
                {
                    "id": event.id,
                    "actor_user_id": event.actor_user_id,
                    "action": event.action,
                    "resource_type": event.resource_type,
                    "resource_id": event.resource_id,
                    "details": event.details,
                    "created_at": event.created_at.isoformat(),
                },
            )

        def project_row(row):
            data = dict(row)
            timestamp = data.pop("stamp")
            data["created_at"] = datetime.fromisoformat(data["created_at"]).isoformat()
            return timestamp, data["id"], 1, data

        try:
            root = Path(current_app.config["DATA_ROOT"])
            path = validate_contained_path(root, Path(project.relative_path) / "project.sqlite")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                project_count = conn.execute(
                    f"SELECT COUNT(*) FROM project_audit_events WHERE {where}", params
                ).fetchone()[0]
                total_count = query.count() + project_count
                rows = conn.execute(
                    f"""SELECT id, actor_user_id, action, resource_type, resource_id, details,
                    created_at, julianday(created_at) AS stamp FROM project_audit_events
                    WHERE {where} ORDER BY stamp DESC, id DESC""",
                    params,
                )
                catalogue_rows = query.order_by(stamp.desc(), AuditEvent.id.desc()).yield_per(100)
                combined = merge(
                    (catalogue_row(event, timestamp) for event, timestamp in catalogue_rows),
                    (project_row(row) for row in rows),
                    key=lambda row: row[:3],
                    reverse=True,
                )
                items = (
                    [row[3] for row in islice(combined, offset, min(offset + limit, total_count))]
                    if offset < total_count
                    else []
                )
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise _project_database_error(exc, project_id) from exc

        return jsonify(
            {
                "items": items,
                "pagination": {
                    "offset": offset,
                    "limit": limit,
                    "total": total_count,
                },
            }
        )
    finally:
        db_session.remove()


# User lookup endpoint (separate blueprint section for clarity)
users_bp = Blueprint("users", __name__, url_prefix="/api/v1/users")


@users_bp.route("/lookup", methods=["GET"])
def lookup_users():
    """Search for enabled users by username or display name.

    Rate-limited to 30 requests per minute per user.
    Returns only UUID, username, and display name (no email or sensitive data).

    Query parameters:
        - q: Search term (username or display name substring)
        - limit: Maximum results (default 20, max 100)

    Returns:
        {
            "items": [
                {
                    "id": "uuid",
                    "username": "user",
                    "display_name": "User Name"
                }
            ]
        }

    """
    user_id = _authenticated_user_id()

    # Check rate limit
    if not _check_rate_limit(user_id):
        raise ApiError(
            code="RATE_LIMITED", status=429, message="Too many requests. Maximum 30 per minute."
        )

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        query_term = request.args.get("q", "").strip()
        limit, _ = parse_offset_pagination(20, 100)

        if not query_term:
            raise ApiError(
                code="VALIDATION_ERROR", status=400, message="Search term 'q' is required"
            )

        if len(query_term) < 2:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Search term must be at least 2 characters",
            )

        # Search for enabled users
        # Match username or display name (case-insensitive)
        results = (
            db_session.query(User)
            .filter(
                User.active.is_(True),
                or_(
                    User.username_normalized.icontains(query_term, autoescape=True),
                    User.username.icontains(query_term, autoescape=True),
                ),
            )
            .limit(limit)
            .all()
        )

        # Build response (no email field)
        items = []
        for user in results:
            items.append(
                {
                    "id": user.id,
                    "username": user.username,
                    "display_name": user.username,  # Use username as display name for now
                }
            )

        return jsonify(
            {
                "items": items,
            }
        )
    finally:
        db_session.remove()


# Admin project operations and canonical owner/admin transfer paths.
admin_bp = Blueprint("admin_projects", __name__, url_prefix="/api/v1/admin/projects")
admin_users_bp = Blueprint("admin_project_users", __name__, url_prefix="/api/v1/admin/users")


def _project_admin(db_session):
    user_id = _authenticated_user_id()
    user = db_session.get(User, user_id)
    if not user or user.role != "admin" or not user.active:
        raise ApiError(code="FORBIDDEN", status=403, message="Admin access required")
    return user


def _set_quarantine_state(project_id: str, target: str):
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        db_session.execute(text("BEGIN IMMEDIATE"))
        user = _project_admin(db_session)
        project = db_session.get(ProjectDirectory, project_id)
        if not project:
            raise ApiError(code="NOT_FOUND", status=404, message="Project not found")
        allowed = (
            ("ready", "archived", "error", "quarantined")
            if target == "quarantined"
            else ("quarantined", "ready")
        )
        old = project.state_code
        if old not in allowed:
            raise ApiError(code="CONFLICT", status=409, message="Project unavailable")
        if old != target:
            project.state_code = target
            project.updated_at = datetime.now(timezone.utc)
            _lifecycle_audit(
                db_session,
                user.id,
                project_id,
                "quarantine" if target == "quarantined" else "release",
                {"old": {"state_code": old}, "new": {"state_code": target}},
            )
        db_session.commit()
        return jsonify({"status": target})
    finally:
        db_session.remove()


@admin_bp.route("/<project_id>/quarantine", methods=["POST"])
@mutating_route(admin_only=True)
def quarantine_project(project_id: str):
    """Admin: Quarantine a project."""
    return _set_quarantine_state(project_id, "quarantined")


@admin_bp.route("/<project_id>/release", methods=["POST"])
@mutating_route(admin_only=True)
def release_project(project_id: str):
    """Admin: Release a quarantined project after repair."""
    return _set_quarantine_state(project_id, "ready")


def _transfer_project(project_id: str, admin_only: bool):
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        db_session.execute(text("BEGIN IMMEDIATE"))
        if admin_only:
            user = _project_admin(db_session)
            project = db_session.get(ProjectDirectory, project_id)
            if not project:
                raise ApiError(code="NOT_FOUND", status=404, message="Project not found")
        else:
            user, project = _lifecycle_owner(db_session, project_id)
        if project.state_code != "ready":
            raise ApiError(
                code="CONFLICT",
                status=409,
                message="Project unavailable",
                details={
                    "detail": (
                        "PROJECT_ARCHIVED"
                        if project.state_code == "archived"
                        else "PROJECT_UNAVAILABLE"
                    )
                },
            )
        data = request.get_json(silent=True)
        new_owner_id = data.get("owner_id") if isinstance(data, dict) else None
        if not isinstance(new_owner_id, str) or not new_owner_id.strip():
            raise ApiError(code="VALIDATION_ERROR", status=400, message="owner_id is required")
        new_owner = db_session.get(User, new_owner_id)
        if not new_owner or not new_owner.active:
            raise ApiError(
                code="VALIDATION_ERROR", status=400, message="New owner must be an active account"
            )
        old_owner = project.owner_user_id
        if old_owner != new_owner.id:
            project.owner_user_id = new_owner.id
            project.updated_at = datetime.now(timezone.utc)
            _lifecycle_audit(
                db_session,
                user.id,
                project.id,
                "transfer_ownership",
                {"old": {"owner_user_id": old_owner}, "new": {"owner_user_id": new_owner.id}},
            )
        db_session.commit()
        return jsonify({"status": "transferred"})
    finally:
        db_session.remove()


@bp.route("/<project_id>/transfer-ownership", methods=["POST"])
@mutating_route()
def transfer_project(project_id: str):
    """Owner or administrator: transfer project without moving files."""
    return _transfer_project(project_id, admin_only=False)


@admin_bp.route("/<project_id>/transfer-to", methods=["POST"])
@mutating_route(admin_only=True)
def admin_transfer_project(project_id: str):
    """Admin-only compatibility route for ownership transfer."""
    return _transfer_project(project_id, admin_only=True)


@admin_bp.route("/transfer-all", methods=["POST"])
@admin_users_bp.route("/<user_id>/transfer-projects", methods=["POST"])
@mutating_route(admin_only=True)
def transfer_all_user_projects(user_id: str | None = None):
    """Administrator: Transfer all projects in one audited transaction."""
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        db_session.execute(text("BEGIN IMMEDIATE"))
        user = _project_admin(db_session)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Expected transfer object")
        from_user_id = user_id if user_id is not None else data.get("from_user_id")
        to_user_id = data.get("to_user_id")
        if not all(
            isinstance(value, str) and value.strip() for value in (from_user_id, to_user_id)
        ):
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Both source and destination are required",
            )
        from_user = db_session.get(User, from_user_id)
        to_user = db_session.get(User, to_user_id)
        if not from_user or not to_user or not to_user.active:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Destination must be active and both users must exist",
            )
        projects = (
            db_session.query(ProjectDirectory)
            .filter(ProjectDirectory.owner_user_id == from_user.id)
            .all()
        )
        now = datetime.now(timezone.utc)
        count = 0
        for project in projects:
            if project.owner_user_id == to_user.id or project.state_code == "deleting":
                continue
            old_owner = project.owner_user_id
            project.owner_user_id = to_user.id
            project.updated_at = now
            _lifecycle_audit(
                db_session,
                user.id,
                project.id,
                "transfer_ownership",
                {"old": {"owner_user_id": old_owner}, "new": {"owner_user_id": to_user.id}},
            )
            count += 1
        db_session.commit()
        return jsonify({"status": "transferred", "projects_count": count})
    finally:
        db_session.remove()
