"""Authentication and setup API endpoints."""

import json
from datetime import datetime, timezone
from uuid import uuid4

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text
from sqlalchemy.orm import Session, scoped_session

from litfoundry.api.errors import ApiError, get_or_create_request_id
from litfoundry.api.middleware import mutating_route
from litfoundry.auth import LocalProvider, create_user_with_password
from litfoundry.auth.bootstrap import (
    delete_bootstrap_token_file,
    is_bootstrap_token_expired,
    verify_bootstrap_token,
)
from litfoundry.auth.sessions import create_token_pair, rotate_refresh_token
from litfoundry.auth.throttling import LoginThrottler, ThrottlingPolicy
from litfoundry.catalog import AuditEvent, AuthSettings, BootstrapToken, RefreshToken, User

auth_bp = Blueprint("auth", __name__, url_prefix="/api/v1/auth")
setup_bp = Blueprint("setup", __name__, url_prefix="/api/v1/setup")


def check_admin_exists(session) -> bool:
    """Check if an admin user already exists."""
    return session.query(User).filter_by(role="admin").first() is not None


def get_or_create_auth_settings(session: Session | scoped_session[Session]) -> AuthSettings:
    """Get or create the single auth_settings row."""
    settings = session.query(AuthSettings).filter_by(id=1).first()
    if not settings:
        # Create default auth settings
        now = datetime.now(timezone.utc)
        # Default throttling policy: 10 attempts per IP per 15 minutes, 5 per username per 15
        # minutes
        throttle_policy = {
            "per_ip_max_attempts": 10,
            "per_identifier_max_attempts": 5,
            "window_minutes": 15,
            "backoff_base_seconds": 1.0,
            "backoff_max_seconds": 900,  # 15 minutes
        }
        settings = AuthSettings(
            id=1,
            password_policy_json='{"min_length": 8}',
            access_token_minutes=15,
            refresh_token_hours=7 * 24,
            throttle_policy_json=json.dumps(throttle_policy),
            revision=1,
            created_at=now,
            updated_at=now,
        )
        session.add(settings)
        session.commit()
    return settings


@setup_bp.route("/status", methods=["GET"])
def setup_status():
    """Get the current setup status (whether admin exists).

    No authentication required - this endpoint is part of the setup gate.
    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        admin_exists = check_admin_exists(db_session)
        return jsonify({"setup_required": not admin_exists}), 200
    finally:
        db_session.remove()


@setup_bp.route("/admin", methods=["POST"])
@mutating_route(authenticated=False)
def setup_admin():
    """Complete first-run setup by creating the admin account.

    Accepts a valid bootstrap token and a new password, creates the admin
    account, and invalidates the token. Only works once (until admin exists).

    Request body:
        {
            "token": "base32-encoded-token",
            "password": "password"
        }

    Returns:
        {"success": true} on success
        Error response if token invalid/expired, password weak, or admin already exists

    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Check if admin already exists
        if check_admin_exists(db_session):
            raise ApiError(code="FORBIDDEN", status=403, message="Setup already complete")

        # Get request data
        data = request.get_json() or {}
        token = data.get("token", "").strip()
        password = data.get("password", "").strip()

        if not token:
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Bootstrap token required")

        if not password:
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Password required")

        # Validate password policy (basic: 8+ chars)
        if len(password) < 8:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message="Password must be at least 8 characters",
            )

        # Find unconsumed bootstrap token
        bootstrap_token = db_session.query(BootstrapToken).filter_by(consumed_at=None).first()

        if not bootstrap_token:
            raise ApiError(
                code="FORBIDDEN", status=403, message="No valid bootstrap token available"
            )

        # Check if token has expired
        if is_bootstrap_token_expired(bootstrap_token.expires_at):
            raise ApiError(code="FORBIDDEN", status=403, message="Bootstrap token has expired")

        # Verify token
        if not verify_bootstrap_token(token, bootstrap_token.token_hash):
            raise ApiError(code="FORBIDDEN", status=403, message="Invalid bootstrap token")

        # Atomic: consume token and create admin
        # Mark token as consumed
        bootstrap_token.consumed_at = datetime.now(timezone.utc)
        db_session.add(bootstrap_token)

        # Create admin account
        admin = create_user_with_password(
            str(uuid4()), "admin", password, role="admin", account_type="local"
        )
        db_session.add(admin)

        # Commit atomically
        db_session.commit()

        # Delete token file
        try:
            delete_bootstrap_token_file(current_app.config["DATA_ROOT"])
        except Exception:
            pass  # File might not exist or permissions might prevent deletion

        return jsonify({"success": True}), 200

    except ApiError:
        raise
    except Exception:
        current_app.logger.exception("Setup failed")
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Setup failed")
    finally:
        db_session.remove()


@auth_bp.route("/login", methods=["POST"])
def login():
    """Authenticate a user with username/password.

    Supports local and active_directory providers.

    Request body:
        {
            "username": "username",
            "password": "password",
            "provider": "local"  # optional, defaults to "local"; can also be "active_directory"
        }

    Returns:
        {
            "user": {
                "id": "user-uuid",
                "username": "username",
                "must_change_password": false
            }
        }
        Sets secure HttpOnly cookies: access_token, refresh_token, csrf_token

    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        data = request.get_json() or {}
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        provider_name = data.get("provider", "local").strip()

        # Only trust the peer address or an address rewritten by the trusted proxy middleware.
        client_ip = request.remote_addr or "unknown"

        if not username or not password:
            raise ApiError(
                code="VALIDATION_ERROR", status=400, message="Username and password required"
            )

        # Validate provider
        if provider_name not in ("local", "active_directory"):
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message=f"Provider '{provider_name}' not available",
            )

        # Get auth settings and set up throttling
        auth_settings = get_or_create_auth_settings(db_session)
        throttle_policy_dict = json.loads(auth_settings.throttle_policy_json)

        ip_policy = ThrottlingPolicy(
            max_attempts=throttle_policy_dict.get("per_ip_max_attempts", 10),
            window_minutes=throttle_policy_dict.get("window_minutes", 15),
            backoff_base_seconds=throttle_policy_dict.get("backoff_base_seconds", 1.0),
            backoff_max_seconds=throttle_policy_dict.get("backoff_max_seconds", 900),
        )

        # For AD throttling, use 3 per identifier per 15 minutes
        ad_identifier_policy = ThrottlingPolicy(
            max_attempts=3,
            window_minutes=15,
            backoff_base_seconds=throttle_policy_dict.get("backoff_base_seconds", 1.0),
            backoff_max_seconds=throttle_policy_dict.get("backoff_max_seconds", 900),
        )

        identifier_policy = ThrottlingPolicy(
            max_attempts=throttle_policy_dict.get("per_identifier_max_attempts", 5),
            window_minutes=throttle_policy_dict.get("window_minutes", 15),
            backoff_base_seconds=throttle_policy_dict.get("backoff_base_seconds", 1.0),
            backoff_max_seconds=throttle_policy_dict.get("backoff_max_seconds", 900),
        )

        throttler = LoginThrottler(ip_policy, identifier_policy)
        ad_throttler = LoginThrottler(ip_policy, ad_identifier_policy)

        # Check if admin account exists and if this is an admin login
        admin_user = db_session.query(User).filter_by(role="admin").first()
        is_admin_account = (
            admin_user and admin_user.username.lower().strip() == username.lower().strip()
        )

        # Check throttle (admin only checks per-IP, regular users check both)
        # Use AD throttler if provider is AD
        active_throttler = ad_throttler if provider_name == "active_directory" else throttler
        throttle_check = active_throttler.check_throttle(
            db_session, client_ip, identifier=username, is_admin=is_admin_account
        )

        if throttle_check["throttled"]:
            raise ApiError(
                code="AUTH_THROTTLED",
                status=429,
                message="Too many login attempts. Please try again later.",
                details={"retry_after_seconds": throttle_check["retry_after_seconds"]},
            )

        # Select provider and verify credentials
        if provider_name == "active_directory":
            from litfoundry.auth import ActiveDirectoryProvider
            from litfoundry.catalog import DirectoryConfig

            # Check if AD is enabled
            ad_config = db_session.query(DirectoryConfig).filter_by(id=1).first()
            if not ad_config or not ad_config.enabled:
                raise ApiError(
                    code="AUTH_PROVIDER_DISABLED",
                    status=403,
                    message="Active Directory authentication is not available",
                )

            provider = ActiveDirectoryProvider()
        else:
            provider = LocalProvider()

        # Verify credentials
        user = provider.verify_credentials(username, password, db_session)

        # Always record the attempt, even on failure (for throttling)
        active_throttler.record_attempt(
            db_session, client_ip, identifier=username, is_admin=is_admin_account
        )

        if not user:
            db_session.commit()  # Commit the throttle recording
            # Return generic error message (same for AD and local)
            if provider_name == "active_directory":
                # Could be disabled account, locked account, or wrong password
                # Return generic error to avoid enumeration
                raise ApiError(code="FORBIDDEN", status=403, message="Invalid credentials")
            else:
                raise ApiError(code="FORBIDDEN", status=403, message="Invalid credentials")

        # Trust only the provider's verified immutable user identity.
        if user.account_type != provider_name:
            raise ApiError(code="FORBIDDEN", status=403, message="Invalid credentials")

        # Update last login
        user.last_login_at = datetime.now(timezone.utc)
        db_session.add(user)
        db_session.commit()

        # A successful directory bind is verified domain contact. Persist it
        # alongside the directory revision used in the token claims.
        if provider_name == "active_directory":
            ad_config = db_session.query(DirectoryConfig).filter_by(id=1).first()
            if ad_config is None or not ad_config.enabled:
                raise ApiError(code="FORBIDDEN", status=403, message="Invalid credentials")
            ad_config.last_directory_success_at = datetime.now(timezone.utc)

        from flask_jwt_extended import set_access_cookies, set_refresh_cookies

        pair = create_token_pair(user, db_session, auth_settings)
        access_token = pair["access_token"]
        refresh_token = pair["refresh_token"]

        response_data = jsonify(
            {
                "user": {
                    "id": user.id,
                    "username": user.username,
                    "must_change_password": user.must_change_password,
                }
            }
        )

        # Set JWT cookies
        set_access_cookies(response_data, access_token)
        set_refresh_cookies(response_data, refresh_token)
        response_data.cache_control.no_store = True

        return response_data, 200

    except ApiError:
        raise
    except Exception:
        current_app.logger.exception("Login failed")
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Login failed")
    finally:
        db_session.remove()


@auth_bp.route("/refresh", methods=["POST"])
def refresh():
    """Rotate the HttpOnly refresh cookie and replace both session cookies."""
    from flask_jwt_extended import (
        get_jwt,
        get_jwt_identity,
        set_access_cookies,
        set_refresh_cookies,
        verify_jwt_in_request,
    )
    from flask_jwt_extended.exceptions import CSRFError

    try:
        # A refresh token must be presented in its cookie, not an access
        # token or an Authorization header. The extension validates double-submit CSRF.
        verify_jwt_in_request(refresh=True, locations=["cookies"])
    except CSRFError:
        raise ApiError(code="FORBIDDEN", status=403, message="CSRF verification failed") from None
    except Exception:
        raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid session") from None

    claims = get_jwt()
    user_id = get_jwt_identity()
    jti = claims.get("jti")
    family = claims.get("family_id")
    if not all(isinstance(value, str) and value for value in (user_id, jti, family)):
        raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid session")

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        access_token, refresh_token = rotate_refresh_token(
            jti, family, user_id, db_session, claims=claims
        )
        response = jsonify({"success": True})
        set_access_cookies(response, access_token)
        set_refresh_cookies(response, refresh_token)
        response.cache_control.no_store = True
        return response, 200
    except ValueError:
        raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid session") from None
    finally:
        db_session.remove()


@auth_bp.route("/password", methods=["PUT"])
@mutating_route()
def change_password():
    """Change the caller's local password and replace all previous sessions."""
    from flask_jwt_extended import (
        get_jwt,
        get_jwt_identity,
        set_access_cookies,
        set_refresh_cookies,
        verify_jwt_in_request,
    )

    verify_jwt_in_request()
    data = request.get_json() or {}
    if not isinstance(data, dict):
        raise ApiError(code="VALIDATION_ERROR", status=400, message="Expected an object")
    current = data.get("current_password")
    new = data.get("new_password")
    if not isinstance(current, str) or not isinstance(new, str):
        raise ApiError(
            code="VALIDATION_ERROR", status=400, message="Current and new passwords are required"
        )

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Serialize password changes and session rotation with a catalogue write transaction.
        db_session.execute(text("BEGIN IMMEDIATE"))
        user = db_session.get(User, get_jwt_identity())
        settings = db_session.get(AuthSettings, 1)
        claims = get_jwt()
        if (
            user is None
            or not user.active
            or settings is None
            or user.session_version != claims["sv"]
            or settings.revision != claims["ar"]
            or db_session.query(RefreshToken)
            .filter_by(
                user_id=user.id,
                family_id=claims["family_id"],
                revoked_at=None,
                replaced_by=None,
            )
            .first()
            is None
        ):
            raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid session")
        if user.account_type != "local":
            raise ApiError(code="FORBIDDEN", status=403, message="Local password change only")
        policy = json.loads(settings.password_policy_json)
        min_length = max(8, int(policy.get("min_length", 8)))
        new = new.strip()
        if len(new) < min_length:
            raise ApiError(
                code="VALIDATION_ERROR",
                status=400,
                message=f"Password must be at least {min_length} characters",
            )
        provider = LocalProvider()
        if provider.verify_credentials(user.username, current.strip(), db_session()) is None:
            raise ApiError(code="FORBIDDEN", status=403, message="Invalid current password")
        provider.change_password(user, new, db_session())
        user.must_change_password = False
        user.session_version += 1
        now = datetime.now(timezone.utc)
        db_session.query(RefreshToken).filter_by(user_id=user.id, revoked_at=None).update(
            {"revoked_at": now}, synchronize_session=False
        )
        if user.role == "admin":
            db_session.add(
                AuditEvent(
                    id=str(uuid4()),
                    actor_user_id=user.id,
                    action="change_password",
                    resource_type="user",
                    resource_id=user.id,
                    details=json.dumps({"changed": True}),
                    status="success",
                    request_id=get_or_create_request_id(),
                    ip_address=request.remote_addr,
                    created_at=now,
                )
            )
        # Token creation commits password update, revocations and the new family together.
        pair = create_token_pair(user, db_session, settings)
        response = jsonify({"success": True})
        set_access_cookies(response, pair["access_token"])
        set_refresh_cookies(response, pair["refresh_token"])
        response.cache_control.no_store = True
        return response, 200
    finally:
        db_session.remove()


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """Revoke the caller's session family and clear both browser cookies."""
    from flask_jwt_extended import (
        get_jwt,
        get_jwt_identity,
        unset_jwt_cookies,
        verify_jwt_in_request,
    )

    verify_jwt_in_request()
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        # Serialize with refresh rotation, including a concurrently issued replacement.
        db_session.execute(text("BEGIN IMMEDIATE"))
        db_session.query(RefreshToken).filter_by(
            user_id=get_jwt_identity(), family_id=get_jwt()["family_id"], revoked_at=None
        ).update({"revoked_at": datetime.now(timezone.utc)}, synchronize_session=False)
        db_session.commit()
        response = jsonify({"success": True})
        unset_jwt_cookies(response)
        response.cache_control.no_store = True
        return response, 200
    finally:
        db_session.remove()


@auth_bp.route("/methods", methods=["GET"])
def get_auth_methods():
    """Get the list of available authentication methods.

    No authentication required - this endpoint is part of the sign-in flow.

    Returns:
        {
            "methods": [
                {"name": "local", "display_name": "Local Account"},
                {"name": "active_directory", "display_name": "Active Directory"}  # if enabled
            ]
        }

    """
    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        from litfoundry.catalog import DirectoryConfig

        methods = [{"name": "local", "display_name": "Local Account"}]

        # Check if AD is enabled
        ad_config = db_session.query(DirectoryConfig).filter_by(id=1).first()
        if ad_config and ad_config.enabled:
            methods.append({"name": "active_directory", "display_name": "Active Directory"})

        return jsonify({"methods": methods}), 200

    except ApiError:
        raise
    except Exception:
        current_app.logger.exception("Failed to get auth methods")
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Failed to get auth methods")
    finally:
        db_session.remove()


@auth_bp.route("/me", methods=["GET"])
def get_me():
    """Get the current authenticated user information.

    Requires: Valid access token

    Returns:
        {
            "id": "user-uuid",
            "username": "username",
            "display_name": "Display Name",
            "must_change_password": false,
            "role": "admin",
            "provider": "local"
        }

    """
    from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request

    # JWTManager revalidates persisted session state and provides structured errors.
    verify_jwt_in_request()

    try:
        user_id = get_jwt_identity()

        if not user_id:
            raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid token")

        db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
        try:
            # Check user still exists and is active
            user = db_session.query(User).filter_by(id=user_id).first()
            if not user or not user.active:
                raise ApiError(
                    code="UNAUTHENTICATED", status=401, message="User not found or inactive"
                )

            return jsonify(
                {
                    "id": user.id,
                    "username": user.username,
                    "display_name": user.username,  # Can be extended later for full names
                    "must_change_password": user.must_change_password,
                    "role": user.role,
                    "provider": user.account_type,
                }
            ), 200
        finally:
            db_session.remove()

    except ApiError:
        raise
    except Exception:
        current_app.logger.exception("Failed to get user info")
        raise ApiError(
            code="INTERNAL_ERROR", status=500, message="Failed to retrieve user information"
        )
