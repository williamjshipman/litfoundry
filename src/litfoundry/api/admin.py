"""Admin endpoints."""

import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
from sqlalchemy.orm import scoped_session

from litfoundry.api.errors import ApiError, catalogue_unavailable_error, get_or_create_request_id
from litfoundry.api.middleware import mutating_route
from litfoundry.api.pagination import parse_offset_pagination
from litfoundry.api.validation import integer_field, json_object, require_object, string_field
from litfoundry.auth.ad_provider import binary_sid_filter
from litfoundry.auth.password_policy import minimum_password_length, validate_password
from litfoundry.auth.sessions import get_or_create_auth_settings, revoke_user_sessions
from litfoundry.auth.throttle_policy import load_throttle_policy, validate_throttle_policy
from litfoundry.catalog import AuditEvent, AuthSettings, RefreshToken, User
from litfoundry.filesystem import validate_contained_path

bp = Blueprint("admin", __name__, url_prefix="/api/v1/admin")


def require_admin():
    """Revalidate the session, then require the persisted active admin role."""
    verify_jwt_in_request()
    user_id = get_jwt_identity()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        user = db_session.query(User).filter_by(id=user_id).first()
        if not user or user.role != "admin" or not user.active:
            raise ApiError(code="FORBIDDEN", status=403, message="Admin access required")
    finally:
        db_session.remove()


def _require_valid_sid(sid: str) -> None:
    """Refuse a SID that could never match a directory account."""
    try:
        binary_sid_filter(sid)
    except ValueError as exc:
        raise ApiError(code="VALIDATION_ERROR", status=400, message=str(exc)) from exc


def log_audit_event(
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    details: str | None = None,
    status: str = "success",
    error_message: str | None = None,
):
    """Log an audit event for an admin action."""
    # Use a distinct session so auditing cannot close the caller's transaction.
    db_session = current_app.config["DB_SESSION_FACTORY"].session_factory()
    try:
        # Admin handlers have already verified the request. Revalidating after a
        # mutation that intentionally changes session revisions can lose the actor.
        actor_user_id = get_jwt_identity()

        request_id = get_or_create_request_id()
        ip_address = request.remote_addr or "unknown"

        event = AuditEvent(
            id=str(uuid4()),
            actor_user_id=actor_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            status=status,
            error_message=error_message,
            request_id=request_id,
            ip_address=ip_address,
            created_at=datetime.now(timezone.utc),
        )
        db_session.add(event)
        db_session.commit()
    except Exception as e:
        current_app.logger.warning(f"Failed to log audit event: {str(e)}")
    finally:
        db_session.close()


def _audited_auth_settings(settings: AuthSettings) -> dict[str, object]:
    """Describe the effective settings, leaving out unrecognised submitted fields."""
    min_length: int | None
    try:
        min_length = minimum_password_length(json.loads(settings.password_policy_json))
    except (ApiError, ValueError):
        # An unusable stored policy must stay repairable.
        min_length = None
    return {
        "min_length": min_length,
        "access_token_minutes": settings.access_token_minutes,
        "refresh_token_hours": settings.refresh_token_hours,
        **load_throttle_policy(settings.throttle_policy_json),
        "revision": settings.revision,
    }


@bp.route("/auth-settings", methods=["GET"])
def get_auth_settings():
    """Get authentication settings (policy, lifetimes, throttling).

    Admin-only endpoint.

    Returns:
        {
            "password_policy": {"min_length": 8, ...},
            "access_token_minutes": 15,
            "refresh_token_hours": 168,
            "throttle_policy": {
                "per_ip_max_attempts": 10,
                "per_identifier_max_attempts": 5,
                "window_minutes": 15,
                ...
            },
            "revision": 1
        }

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        settings = get_or_create_auth_settings(db_session)

        return jsonify(
            {
                "password_policy": json.loads(settings.password_policy_json),
                "access_token_minutes": settings.access_token_minutes,
                "refresh_token_hours": settings.refresh_token_hours,
                "throttle_policy": load_throttle_policy(settings.throttle_policy_json),
                "revision": settings.revision,
            }
        ), 200
    finally:
        db_session.remove()


@bp.route("/auth-settings", methods=["PUT"])
@mutating_route(admin_only=True)
def update_auth_settings():
    """Update authentication settings.

    Admin-only endpoint. Changes to settings invalidate existing sessions
    (via revision bump).

    Request body:
        {
            "password_policy": {"min_length": 8, ...},
            "access_token_minutes": 15,
            "refresh_token_hours": 168,
            "throttle_policy": {...}
        }

    Returns:
        Updated settings with new revision

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        data = json_object()
        settings = get_or_create_auth_settings(db_session)
        before = _audited_auth_settings(settings)

        # Update fields that were provided
        if "password_policy" in data:
            minimum_password_length(data["password_policy"])
            settings.password_policy_json = json.dumps(data["password_policy"])

        if "access_token_minutes" in data:
            settings.access_token_minutes = integer_field(
                data, "access_token_minutes", minimum=1, maximum=60 * 24
            )

        if "refresh_token_hours" in data:
            settings.refresh_token_hours = integer_field(
                data, "refresh_token_hours", minimum=1, maximum=365 * 24
            )

        if "throttle_policy" in data:
            throttle_policy = require_object(data["throttle_policy"], "throttle_policy")
            try:
                validate_throttle_policy(throttle_policy)
            except ValueError as exc:
                raise ApiError("VALIDATION_ERROR", 400, str(exc)) from exc
            settings.throttle_policy_json = json.dumps(throttle_policy)

        # Bump revision to invalidate sessions
        settings.revision += 1
        settings.updated_at = datetime.now(timezone.utc)
        db_session.add(settings)
        db_session.commit()

        after = _audited_auth_settings(settings)
        log_audit_event(
            action="update_auth_settings",
            resource_type="auth_settings",
            details=json.dumps(
                {
                    field: {"old": before[field], "new": value}
                    for field, value in after.items()
                    if value != before[field]
                }
            ),
        )

        return jsonify(
            {
                "password_policy": json.loads(settings.password_policy_json),
                "access_token_minutes": settings.access_token_minutes,
                "refresh_token_hours": settings.refresh_token_hours,
                "throttle_policy": load_throttle_policy(settings.throttle_policy_json),
                "revision": settings.revision,
            }
        ), 200

    except ApiError:
        raise
    except Exception:
        current_app.logger.exception("Failed to update auth settings")
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Failed to update auth settings")
    finally:
        db_session.remove()


@bp.route("/users", methods=["GET"])
def list_users():
    """List all users.

    Admin-only endpoint.

    Returns:
        Array of user objects with id, username, account_type, role, active, last_login_at

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        users = db_session.query(User).all()

        return jsonify(
            [
                {
                    "id": user.id,
                    "username": user.username,
                    "account_type": user.account_type,
                    "role": user.role,
                    "active": user.active,
                    "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                    "created_at": user.created_at.isoformat(),
                    "updated_at": user.updated_at.isoformat(),
                }
                for user in users
            ]
        ), 200
    finally:
        db_session.remove()


@bp.route("/users", methods=["POST"])
@mutating_route(admin_only=True)
def create_user():
    """Create a new user (local or Active Directory).

    Admin-only endpoint.

    Request body for local user:
        {
            "username": "newuser",
            "password": "SecurePass123",
            "role": "user",
            "account_type": "local"  # optional, defaults to "local"
        }

    Request body for AD user:
        {
            "account_type": "active_directory",
            "sid": "S-1-5-21-...",  # required for AD users
            "upn": "user@domain.com",  # optional but recommended
            "samaccountname": "username",  # optional
            "role": "user"
        }

    Returns:
        Created user object

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        data = json_object()
        account_type = string_field(data, "account_type", "local").lower()
        role = string_field(data, "role", "user").lower()

        # Validate role
        if role not in ["admin", "user"]:
            raise ApiError(
                code="VALIDATION_ERROR", status=400, message="role must be 'admin' or 'user'"
            )

        if role == "admin":
            raise ApiError(
                code="FORBIDDEN", status=403, message="Only the built-in admin is allowed"
            )

        if account_type == "local":
            # Local user creation
            if not data.get("username"):
                raise ApiError(
                    code="VALIDATION_ERROR",
                    status=400,
                    message="username is required for local accounts",
                )

            if not data.get("password"):
                raise ApiError(
                    code="VALIDATION_ERROR",
                    status=400,
                    message="password is required for local accounts",
                )

            username = string_field(data, "username").strip()
            password = validate_password(
                data.get("password"), get_or_create_auth_settings(db_session).password_policy_json
            )

            # Validate username
            if not username or len(username) > 255:
                raise ApiError(
                    code="VALIDATION_ERROR", status=400, message="username must be 1-255 characters"
                )

            # Normalize username (lowercase for uniqueness check)
            username_normalized = username.lower()

            # Check for duplicate username (case-insensitive)
            existing = (
                db_session.query(User)
                .filter_by(account_type="local", username_normalized=username_normalized)
                .first()
            )

            if existing:
                raise ApiError(code="CONFLICT", status=409, message="Username already exists")

            # Get LocalProvider and hash password
            from litfoundry.auth import get_password_hasher

            hasher = get_password_hasher()
            password_hash = hasher.hash(password)

            # Create the user
            user = User(
                id=str(uuid4()),
                account_type="local",
                username=username,
                username_normalized=username_normalized,
                password_hash=password_hash,
                must_change_password=True,
                role=role,
                active=True,
                session_version=0,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )

            db_session.add(user)
            db_session.commit()

            # Log audit event
            log_audit_event(
                action="create_user",
                resource_type="user",
                resource_id=user.id,
                details=json.dumps({"username": username, "role": role, "account_type": "local"}),
            )

            return jsonify(
                {
                    "id": user.id,
                    "username": user.username,
                    "account_type": user.account_type,
                    "role": user.role,
                    "active": user.active,
                    "must_change_password": user.must_change_password,
                    "session_version": user.session_version,
                    "created_at": user.created_at.isoformat(),
                    "updated_at": user.updated_at.isoformat(),
                }
            ), 201

        elif account_type == "active_directory":
            # AD user creation
            from litfoundry.catalog import DirectoryIdentityBinding

            if not data.get("sid"):
                raise ApiError(
                    code="VALIDATION_ERROR",
                    status=400,
                    message="sid is required for Active Directory accounts",
                )

            sid = string_field(data, "sid").strip()
            upn = string_field(data, "upn").strip().lower() or None
            samaccountname = string_field(data, "samaccountname").strip().lower() or None
            guid = string_field(data, "guid") or None

            _require_valid_sid(sid)

            # Check for duplicate SID (collision)
            existing_binding = db_session.query(DirectoryIdentityBinding).filter_by(sid=sid).first()
            if existing_binding:
                raise ApiError(
                    code="DUPLICATE_SID",
                    status=409,
                    message="This SID is already bound to another user",
                )

            # Derive username from UPN or sAMAccountName
            if upn:
                username = upn.split("@")[0]  # Use the local part of UPN
            elif samaccountname:
                username = samaccountname
            else:
                # Fallback: use SID (last component)
                username = sid.split("-")[-1]

            username_normalized = username.lower()

            # Local and directory accounts are separate sign-in namespaces.
            existing_user = (
                db_session.query(User)
                .filter_by(account_type="active_directory", username_normalized=username_normalized)
                .first()
            )

            if existing_user:
                raise ApiError(code="CONFLICT", status=409, message="Username already exists")

            # Create the AD user
            user = User(
                id=str(uuid4()),
                account_type="active_directory",
                username=username,
                username_normalized=username_normalized,
                password_hash=None,  # AD users don't have local passwords
                must_change_password=False,
                role=role,
                active=True,
                session_version=0,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )

            # Create the SID binding
            binding = DirectoryIdentityBinding(
                id=str(uuid4()),
                user_id=user.id,
                sid=sid,
                guid=guid,
                samaccountname_normalized=samaccountname,
                upn_normalized=upn,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )

            db_session.add(user)
            db_session.add(binding)
            db_session.commit()

            # Log audit event
            log_audit_event(
                action="create_user",
                resource_type="user",
                resource_id=user.id,
                details=json.dumps(
                    {"account_type": "active_directory", "sid": sid, "upn": upn, "role": role}
                ),
            )

            return jsonify(
                {
                    "id": user.id,
                    "username": user.username,
                    "account_type": user.account_type,
                    "role": user.role,
                    "active": user.active,
                    "sid": sid,
                    "created_at": user.created_at.isoformat(),
                    "updated_at": user.updated_at.isoformat(),
                }
            ), 201

        else:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="account_type must be 'local' or 'active_directory'",
            )

    except ApiError:
        raise
    except Exception as e:
        current_app.logger.exception("Failed to create user")
        log_audit_event(
            action="create_user", resource_type="user", status="failure", error_message=str(e)
        )
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Failed to create user")
    finally:
        db_session.remove()


@bp.route("/users/<user_id>", methods=["PATCH"])
@mutating_route(admin_only=True)
def update_user(user_id):
    """Update a user's properties or rebind AD identity.

    Admin-only endpoint. Direct account_type changes through PATCH are rejected
    (conversions come through dedicated actions).

    Request body for property update:
        {
            "active": true,
            "role": "user"
        }

    Request body for AD rebinding (updates SID binding):
        {
            "rebind": {
                "sid": "S-1-5-21-...",  # new SID
                "upn": "user@domain.com",  # optional
                "samaccountname": "username"  # optional
            }
        }

    Returns:
        Updated user object

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        data = json_object()

        user = db_session.query(User).filter_by(id=user_id).first()
        if not user:
            raise ApiError(code="NOT_FOUND", status=404, message="User not found")

        if "conversion" in data:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Converting between local and directory accounts is not available yet",
            )

        # Handle AD rebinding
        if "rebind" in data:
            from litfoundry.catalog import DirectoryIdentityBinding

            if user.account_type != "active_directory":
                raise ApiError(
                    code="VALIDATION_ERROR",
                    status=400,
                    message="rebind is only for Active Directory users",
                )

            rebind_data = require_object(data["rebind"], "rebind")
            if not rebind_data.get("sid"):
                raise ApiError(
                    code="VALIDATION_ERROR", status=400, message="rebind.sid is required"
                )

            new_sid = string_field(rebind_data, "sid").strip()
            new_upn = string_field(rebind_data, "upn").strip().lower()
            new_sam = string_field(rebind_data, "samaccountname").strip().lower()

            _require_valid_sid(new_sid)

            binding = db_session.query(DirectoryIdentityBinding).filter_by(user_id=user.id).first()
            old_sid = binding.sid if binding else None
            if new_sid != old_sid:
                collision = (
                    db_session.query(DirectoryIdentityBinding).filter_by(sid=new_sid).first()
                )
                if collision:
                    raise ApiError(
                        code="DUPLICATE_SID",
                        status=409,
                        message="This SID is already bound to another user",
                    )

            now = datetime.now(timezone.utc)
            if binding is None:
                # Removing the AD configuration removes bindings but keeps users.
                binding = DirectoryIdentityBinding(id=str(uuid4()), user_id=user.id, created_at=now)
                db_session.add(binding)
            binding.sid = new_sid
            binding.upn_normalized = new_upn or binding.upn_normalized
            binding.samaccountname_normalized = new_sam or binding.samaccountname_normalized
            binding.updated_at = now
            user.updated_at = now
            if new_sid != old_sid:
                # Sessions belong to the previous directory identity.
                binding.guid = None
                user.session_version += 1
                db_session.query(RefreshToken).filter_by(user_id=user.id, revoked_at=None).update(
                    {"revoked_at": now}, synchronize_session=False
                )
            details = {"old_sid": old_sid, "new_sid": new_sid}
            for field, value in (("upn", new_upn), ("samaccountname", new_sam)):
                if value:
                    details[field] = value
            db_session.commit()

            log_audit_event(
                action="rebind_user_ad",
                resource_type="user",
                resource_id=user_id,
                details=json.dumps(details),
            )

            return jsonify(
                {
                    "id": user.id,
                    "username": user.username,
                    "account_type": user.account_type,
                    "role": user.role,
                    "active": user.active,
                    "sid": new_sid,
                    "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                    "created_at": user.created_at.isoformat(),
                    "updated_at": user.updated_at.isoformat(),
                }
            ), 200

        if "role" in data:
            string_field(data, "role")
        if "active" in data and not isinstance(data["active"], bool):
            raise ApiError("VALIDATION_ERROR", 400, "active must be boolean")

        # Only one admin exists; it cannot be disabled or demoted
        if user.role == "admin":
            if "active" in data and not data["active"]:
                raise ApiError(
                    code="FORBIDDEN", status=403, message="Cannot disable the admin account"
                )
            if "role" in data and data["role"] != "admin":
                raise ApiError(
                    code="FORBIDDEN", status=403, message="Cannot change role of the admin account"
                )

        # Reject direct account_type changes
        if "account_type" in data:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Cannot change account_type directly (use dedicated actions)",
            )

        # Update fields. Only these are audited: the raw body could hold a password.
        applied: dict[str, object] = {}
        if "active" in data:
            if user.active and not data["active"]:
                # A later re-enable must not revive sessions that were ended by disabling.
                # Revoke families and increment the version in the same transaction.
                user.session_version += 1
                db_session.query(RefreshToken).filter_by(user_id=user.id, revoked_at=None).update(
                    {"revoked_at": datetime.now(timezone.utc)}, synchronize_session=False
                )
            user.active = data["active"]
            applied["active"] = user.active

        if "role" in data:
            role = string_field(data, "role").lower()
            if role not in ["admin", "user"]:
                raise ApiError(
                    code="VALIDATION_ERROR", status=400, message="role must be 'admin' or 'user'"
                )
            if role == "admin" and user.role != "admin":
                raise ApiError(
                    code="FORBIDDEN", status=403, message="Only the built-in admin is allowed"
                )
            user.role = role
            applied["role"] = role

        user.updated_at = datetime.now(timezone.utc)
        db_session.add(user)
        db_session.commit()

        # Log audit event
        log_audit_event(
            action="update_user",
            resource_type="user",
            resource_id=user.id,
            details=json.dumps(applied),
        )

        return jsonify(
            {
                "id": user.id,
                "username": user.username,
                "account_type": user.account_type,
                "role": user.role,
                "active": user.active,
                "must_change_password": user.must_change_password,
                "session_version": user.session_version,
                "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                "created_at": user.created_at.isoformat(),
                "updated_at": user.updated_at.isoformat(),
            }
        ), 200

    except ApiError:
        raise
    except Exception as e:
        current_app.logger.exception("Failed to update user")
        log_audit_event(
            action="update_user",
            resource_type="user",
            resource_id=user_id,
            status="failure",
            error_message=str(e),
        )
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Failed to update user")
    finally:
        db_session.remove()


@bp.route("/users/<user_id>/reset-password", methods=["POST"])
@mutating_route(admin_only=True)
def reset_user_password(user_id):
    """Reset a user's password and revoke their sessions.

    Admin-only endpoint.

    Request body:
        {
            "password": "NewSecurePass123"
        }

    Returns:
        Updated user object

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        data = json_object()

        if not data.get("password"):
            raise ApiError(code="VALIDATION_ERROR", status=400, message="password is required")

        user = db_session.query(User).filter_by(id=user_id).first()
        if not user:
            raise ApiError(code="NOT_FOUND", status=404, message="User not found")

        if user.account_type != "local":
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Cannot reset password for non-local accounts",
            )

        if user.role == "admin":
            raise ApiError(code="FORBIDDEN", status=403, message="Use host-only admin recovery")

        # Hash new password
        from litfoundry.auth import get_password_hasher

        hasher = get_password_hasher()
        password = validate_password(
            data.get("password"), get_or_create_auth_settings(db_session).password_policy_json
        )
        password_hash = hasher.hash(password)
        user.password_hash = password_hash
        user.must_change_password = True
        user.session_version += 1
        user.updated_at = datetime.now(timezone.utc)
        db_session.add(user)
        db_session.commit()

        # Revoke all sessions for this user
        revoke_user_sessions(user_id, db_session)

        # Log audit event
        log_audit_event(action="reset_password", resource_type="user", resource_id=user_id)

        return jsonify(
            {
                "id": user.id,
                "username": user.username,
                "account_type": user.account_type,
                "role": user.role,
                "active": user.active,
                "must_change_password": user.must_change_password,
                "session_version": user.session_version,
                "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                "created_at": user.created_at.isoformat(),
                "updated_at": user.updated_at.isoformat(),
            }
        ), 200

    except ApiError:
        raise
    except Exception as e:
        current_app.logger.exception("Failed to reset password")
        log_audit_event(
            action="reset_password",
            resource_type="user",
            resource_id=user_id,
            status="failure",
            error_message=str(e),
        )
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Failed to reset password")
    finally:
        db_session.remove()


@bp.route("/users/<user_id>/revoke-sessions", methods=["POST"])
@mutating_route(admin_only=True)
def revoke_user_sessions_endpoint(user_id):
    """Revoke all sessions for a user (force logout).

    Admin-only endpoint.

    Returns:
        Updated user object

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        user = db_session.query(User).filter_by(id=user_id).first()
        if not user:
            raise ApiError(code="NOT_FOUND", status=404, message="User not found")

        # Increment session_version to invalidate all sessions
        user.session_version += 1
        user.updated_at = datetime.now(timezone.utc)
        db_session.add(user)
        db_session.commit()

        # Revoke refresh tokens
        revoke_user_sessions(user_id, db_session)

        # Log audit event
        log_audit_event(action="revoke_sessions", resource_type="user", resource_id=user_id)

        return jsonify(
            {
                "id": user.id,
                "username": user.username,
                "account_type": user.account_type,
                "role": user.role,
                "active": user.active,
                "must_change_password": user.must_change_password,
                "session_version": user.session_version,
                "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                "created_at": user.created_at.isoformat(),
                "updated_at": user.updated_at.isoformat(),
            }
        ), 200

    except ApiError:
        raise
    except Exception as e:
        current_app.logger.exception("Failed to revoke sessions")
        log_audit_event(
            action="revoke_sessions",
            resource_type="user",
            resource_id=user_id,
            status="failure",
            error_message=str(e),
        )
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Failed to revoke sessions")
    finally:
        db_session.remove()


def _audit_details(details: str | None):
    """Decode structured audit details without discarding legacy text."""
    if details is None:
        return None
    try:
        return json.loads(details)
    except json.JSONDecodeError:
        return details


@bp.route("/audit-events", methods=["GET"])
def get_audit_events():
    """Get audit events with optional filters.

    Admin-only endpoint.

    Query parameters:
    - action: Filter by action (e.g., 'create_user', 'reset_password')
    - resource_type: Filter by resource type (e.g., 'user', 'auth_settings')
    - resource_id: Filter by resource ID
    - actor_user_id: Filter by actor user ID
    - status: Filter by status ('success' or 'failure')
    - limit: Maximum number of events to return (default: 100, max: 1000)
    - offset: Number of events to skip (default: 0)

    Returns:
        Array of audit events

    """
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Get query parameters
        action_filter = request.args.get("action")
        resource_type_filter = request.args.get("resource_type")
        resource_id_filter = request.args.get("resource_id")
        actor_user_id_filter = request.args.get("actor_user_id")
        status_filter = request.args.get("status")

        limit, offset = parse_offset_pagination(100, 1000)

        # Build query
        query = db_session.query(AuditEvent)

        if action_filter:
            query = query.filter_by(action=action_filter)
        if resource_type_filter:
            query = query.filter_by(resource_type=resource_type_filter)
        if resource_id_filter:
            query = query.filter_by(resource_id=resource_id_filter)
        if actor_user_id_filter:
            query = query.filter_by(actor_user_id=actor_user_id_filter)
        if status_filter:
            query = query.filter_by(status=status_filter)

        # Get total count
        total = query.count()

        # Get events (most recent first)
        events = query.order_by(AuditEvent.created_at.desc()).limit(limit).offset(offset).all()

        return jsonify(
            {
                "events": [
                    {
                        "id": event.id,
                        "actor_user_id": event.actor_user_id,
                        "action": event.action,
                        "resource_type": event.resource_type,
                        "resource_id": event.resource_id,
                        "details": _audit_details(event.details),
                        "status": event.status,
                        "error_message": event.error_message,
                        "request_id": event.request_id,
                        "ip_address": event.ip_address,
                        "created_at": event.created_at.isoformat(),
                    }
                    for event in events
                ],
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        ), 200
    finally:
        db_session.remove()


@bp.route("/logs", methods=["GET"])
def logs():
    """Get recent log entries, filterable by level, process and correlation ID.

    Admin-only endpoint. Non-admin users receive 401/403 without detail.

    Query parameters:
    - level: Filter by log level (INFO, WARNING, ERROR, etc.)
    - process: Filter by process name (e.g., 'litfoundry-server')
    - request_id: Filter by request correlation ID
    - job_id: Filter by job ID
    - limit: Maximum number of log entries to return (default: 100, max: 1000)

    Returns:
    - logs: Array of log entries (JSON objects)
    - total: Total number of entries in the current log files
    - filtered: Number of entries matching filters

    """
    require_admin()

    level_filter = request.args.get("level", "").upper()
    process_filter = request.args.get("process", "")
    request_id_filter = request.args.get("request_id", "")
    job_id_filter = request.args.get("job_id", "")

    try:
        limit = max(1, min(int(request.args.get("limit", 100)), 1000))
    except (ValueError, TypeError):
        limit = 100

    data_root = current_app.config.get("DATA_ROOT")
    if not data_root:
        raise catalogue_unavailable_error()

    entries = []
    try:
        # Each process writes its own file, because they cannot share a rotating one.
        for path in sorted((Path(data_root) / "logs").glob("litfoundry*.log")):
            # Refuse symlinks that would expose files outside the data root.
            log_file = validate_contained_path(Path(data_root), Path("logs") / path.name)
            with open(log_file, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue  # Skip malformed or half-written lines
                    if isinstance(entry, dict):
                        entries.append(entry)
    except (OSError, ValueError):
        current_app.logger.exception("Could not read the log files")
        raise ApiError(
            code="INTERNAL_ERROR", status=500, message="Could not read the log files"
        ) from None

    matching = [
        entry
        for entry in entries
        if (not level_filter or str(entry.get("level", "")).upper() == level_filter)
        and (not process_filter or entry.get("process") == process_filter)
        and (not request_id_filter or entry.get("request_id") == request_id_filter)
        and (not job_id_filter or entry.get("job_id") == job_id_filter)
    ]
    # Newest first; reversing before the stable sort keeps same-time entries in order.
    matching.reverse()
    matching.sort(key=lambda entry: str(entry.get("timestamp", "")), reverse=True)

    return jsonify(
        {
            "logs": matching[:limit],
            "total": len(entries),
            "filtered": len(matching),
            "limit": limit,
        }
    ), 200
