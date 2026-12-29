"""Authentication and setup API endpoints."""

import json
from collections.abc import Callable
from datetime import datetime, timezone
from time import sleep
from typing import TypeVar
from uuid import uuid4

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, scoped_session

from litfoundry.api.errors import ApiError, get_or_create_request_id
from litfoundry.api.middleware import mutating_route
from litfoundry.api.validation import json_object, string_field
from litfoundry.auth import (
    ActiveDirectoryProvider,
    LocalProvider,
    create_user_with_password,
    get_password_hasher,
)
from litfoundry.auth.bootstrap import (
    delete_bootstrap_token_file,
    is_bootstrap_token_expired,
    verify_bootstrap_token,
)
from litfoundry.auth.password_policy import validate_password
from litfoundry.auth.sessions import (
    create_token_pair,
    get_or_create_auth_settings,
    rotate_refresh_token,
)
from litfoundry.auth.throttle_policy import load_throttle_policy
from litfoundry.auth.throttling import (
    LoginThrottler,
    ThrottleResult,
    ThrottlingPolicy,
)
from litfoundry.catalog import (
    AuditEvent,
    AuthSettings,
    BootstrapToken,
    DirectoryConfig,
    DirectoryIdentityBinding,
    RefreshToken,
    User,
)
from litfoundry.directory import DirectoryClient, DirectoryConnectionError

auth_bp = Blueprint("auth", __name__, url_prefix="/api/v1/auth")
setup_bp = Blueprint("setup", __name__, url_prefix="/api/v1/setup")

_T = TypeVar("_T")
# Longest legitimate identifier is far shorter; bounds anonymous audit records.
_MAX_AUDITED_IDENTIFIER = 256


def _write_reliably(description: str, operation: Callable[[Session], _T]) -> _T | None:
    """Run a short catalogue write, retrying one lock timeout.

    A final failure is logged and returns None: it must not replace the response
    to the sign-in itself.
    """
    factory = current_app.config["DB_SESSION_FACTORY"].session_factory
    for final in (False, True):
        try:
            with factory() as session:
                return operation(session)
        except OperationalError:
            if final:
                current_app.logger.exception("Failed to write %s", description)
            else:
                sleep(0.1)
        except Exception:
            current_app.logger.exception("Failed to write %s", description)
            break
    return None


def _sign_in_event(attempt: dict[str, str], outcome: str, user: User | None = None) -> AuditEvent:
    """Describe one sign-in attempt; only a verified user is named as the actor."""
    user_id = user.id if user is not None else None
    return AuditEvent(
        id=str(uuid4()),
        actor_user_id=user_id,
        action="sign_in",
        resource_type="user",
        resource_id=user_id,
        details=json.dumps({**attempt, "outcome": outcome}),
        status="success" if user is not None else "failure",
        request_id=get_or_create_request_id(),
        ip_address=request.remote_addr or "unknown",
        created_at=datetime.now(timezone.utc),
    )


def _record_failed_sign_in(session: Session, attempt: dict[str, str], outcome: str) -> None:
    session.add(_sign_in_event(attempt, outcome))
    session.commit()


def check_admin_exists(session) -> bool:
    """Check if an admin user already exists."""
    return session.query(User).filter_by(role="admin").first() is not None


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
        data = json_object()
        token = string_field(data, "token").strip()
        password = string_field(data, "password")

        if not token:
            raise ApiError(code="VALIDATION_ERROR", status=400, message="Bootstrap token required")

        settings = get_or_create_auth_settings(db_session)
        password = validate_password(password, settings.password_policy_json)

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
    reservation_id = None
    active_throttler = None
    keep_counters = False
    attempt: dict[str, str] | None = None
    failure: str | None = None
    try:
        data = json_object()
        username = string_field(data, "username").strip()
        password = string_field(data, "password")
        provider_name = string_field(data, "provider", "local").strip()

        # Only trust the peer address or an address rewritten by the trusted proxy middleware.
        client_ip = request.remote_addr or "unknown"

        if not username or not isinstance(password, str) or not password:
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

        # Well-formed from here on, so every outcome is audited.
        attempt = {
            "provider": provider_name,
            "identifier": string_field(data, "username")[:_MAX_AUDITED_IDENTIFIER],
        }

        # Get auth settings and set up throttling
        auth_settings = get_or_create_auth_settings(db_session)
        throttle_policy_dict = load_throttle_policy(auth_settings.throttle_policy_json)

        ip_policy = ThrottlingPolicy(
            max_attempts=int(throttle_policy_dict.get("per_ip_max_attempts", 10)),
            window_minutes=int(throttle_policy_dict.get("window_minutes", 15)),
            backoff_base_seconds=float(throttle_policy_dict.get("backoff_base_seconds", 1.0)),
            backoff_max_seconds=float(throttle_policy_dict.get("backoff_max_seconds", 900)),
        )

        # For AD throttling, use 3 per identifier per 15 minutes
        ad_identifier_policy = ThrottlingPolicy(
            max_attempts=int(throttle_policy_dict["ad_per_identifier_max_attempts"]),
            window_minutes=15,
            backoff_base_seconds=float(throttle_policy_dict.get("backoff_base_seconds", 1.0)),
            backoff_max_seconds=float(throttle_policy_dict.get("backoff_max_seconds", 900)),
        )

        identifier_policy = ThrottlingPolicy(
            max_attempts=int(throttle_policy_dict.get("per_identifier_max_attempts", 5)),
            window_minutes=int(throttle_policy_dict.get("window_minutes", 15)),
            backoff_base_seconds=float(throttle_policy_dict.get("backoff_base_seconds", 1.0)),
            backoff_max_seconds=float(throttle_policy_dict.get("backoff_max_seconds", 900)),
        )

        throttler = LoginThrottler(ip_policy, identifier_policy)
        ad_throttler = LoginThrottler(ip_policy, ad_identifier_policy, provider="ad")

        # Check if admin account exists and if this is an admin login
        admin_user = db_session.query(User).filter_by(role="admin").first()
        is_admin_account = (
            provider_name == "local"
            and admin_user is not None
            and admin_user.username.lower() == username.lower()
        )

        # Known AD aliases share a stable SID-keyed allowance, including UPNs
        # whose local part differs from sAMAccountName. Unknown identifiers use
        # a normalized name until LDAP resolves the provisioned SID.
        throttle_identifier = username
        if provider_name == "active_directory":
            ad_config = db_session.query(DirectoryConfig).filter_by(id=1).first()
            if not ad_config or not ad_config.enabled:
                raise ApiError(
                    code="AUTH_PROVIDER_DISABLED",
                    status=403,
                    message="Active Directory authentication is not available",
                )
            # The reservation is renewed before the user bind, so it has to outlast
            # one directory phase rather than the whole sign-in.
            ad_throttler.reservation_seconds += DirectoryClient.slowest_phase_seconds(
                len(json.loads(ad_config.domain_controllers_json)),
                ad_config.connection_timeout_seconds,
                ad_config.read_timeout_seconds,
            )
            throttle_identifier = f"name:{username}"
            parsed = ActiveDirectoryProvider.parse_identifier(username, ad_config)
            if parsed is not None:
                account, attribute, value = parsed
                throttle_identifier = f"name:{account.casefold()}"
                binding = None
                if attribute == "userPrincipalName":
                    binding = (
                        db_session.query(DirectoryIdentityBinding)
                        .filter_by(upn_normalized=value.lower())
                        .first()
                    )
                if binding is None:
                    binding = (
                        db_session.query(DirectoryIdentityBinding)
                        .filter_by(samaccountname_normalized=account.lower())
                        .first()
                    )
                if binding is not None:
                    throttle_identifier = f"sid:{binding.sid}"

        active_throttler = ad_throttler if provider_name == "active_directory" else throttler
        # Keep admission transactions independent of provider queries and network work.
        admission_factory = current_app.config["DB_SESSION_FACTORY"].session_factory
        candidate_id = str(uuid4())
        with admission_factory() as admission:
            throttle_check = active_throttler.reserve(
                admission, candidate_id, client_ip, throttle_identifier, is_admin_account
            )
        if throttle_check["throttled"]:
            raise ApiError(
                code="AUTH_THROTTLED",
                status=429,
                message="Too many login attempts. Please try again later.",
                details={"retry_after_seconds": throttle_check["retry_after_seconds"]},
            )

        reservation_id = candidate_id

        # If AD alias metadata is stale, recheck the actual SID after the service
        # lookup but before the user-password bind; a renamed alias must not
        # grant extra password attempts. Known aliases are blocked above,
        # without contacting LDAP at all.
        resolved_throttle: ThrottleResult | None = None

        def admit_resolved_sid(sid: str) -> bool:
            nonlocal reservation_id, resolved_throttle
            if reservation_id is None or active_throttler is None:
                return False
            with admission_factory() as admission:
                resolved_throttle = active_throttler.transfer(
                    admission, reservation_id, f"sid:{sid}"
                )
            if resolved_throttle["throttled"]:
                reservation_id = None
            return not resolved_throttle["throttled"]

        provider: ActiveDirectoryProvider | LocalProvider
        if provider_name == "active_directory":
            provider = ActiveDirectoryProvider(before_user_bind=admit_resolved_sid)
        else:
            provider = LocalProvider()
        try:
            user = provider.verify_credentials(username, password, db_session)
        except DirectoryConnectionError as exc:
            # No password was checked, so the slot is released without a failure.
            keep_counters = True
            raise ApiError(
                code="DIRECTORY_UNAVAILABLE",
                status=503,
                message="The directory is currently unavailable. Please try again later.",
            ) from exc
        if resolved_throttle is not None and resolved_throttle["throttled"]:
            raise ApiError(
                code="AUTH_THROTTLED",
                status=429,
                message="Too many login attempts. Please try again later.",
                details={"retry_after_seconds": resolved_throttle["retry_after_seconds"]},
            )

        # Only failed sign-ins consume the IP and identifier allowances.
        if not user or user.account_type != provider_name:
            raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid credentials")

        # A successful directory bind is verified domain contact. Persist it
        # alongside the directory revision used in the token claims.
        if provider_name == "active_directory":
            ad_config = db_session.query(DirectoryConfig).filter_by(id=1).first()
            if ad_config is None or not ad_config.enabled:
                raise ApiError(code="UNAUTHENTICATED", status=401, message="Invalid credentials")
            ad_config.last_directory_success_at = datetime.now(timezone.utc)

        keep_counters = True
        user.last_login_at = datetime.now(timezone.utc)
        db_session.add(user)
        db_session.commit()

        settled = _write_reliably(
            "sign-in slot",
            lambda session: active_throttler.settle(session, reservation_id, success=True),
        )
        if settled is False:
            raise ApiError(code="INTERNAL_ERROR", status=500, message="Login admission expired")
        if settled:
            reservation_id = None

        from flask_jwt_extended import set_access_cookies, set_refresh_cookies

        # Commits together with the session, so no session starts unrecorded.
        db_session.add(_sign_in_event(attempt, "SUCCESS", user))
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

    except ApiError as exc:
        failure = exc.code
        raise
    except Exception:
        failure = "INTERNAL_ERROR"
        current_app.logger.exception("Login failed")
        raise ApiError(code="INTERNAL_ERROR", status=500, message="Login failed")
    finally:
        db_session.remove()
        if reservation_id is not None and active_throttler is not None:
            _write_reliably(
                "sign-in slot",
                lambda session: (
                    active_throttler.release(session, reservation_id)
                    if keep_counters
                    else active_throttler.settle(session, reservation_id, success=False)
                ),
            )
        if attempt is not None and failure is not None:
            _write_reliably(
                "sign-in audit event",
                lambda session: _record_failed_sign_in(session, attempt, failure),
            )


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

    def current_session() -> tuple[User, AuthSettings]:
        """Return the account and settings if the caller's session is still valid."""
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
        return user, settings

    try:
        user, settings = current_session()
        if user.account_type != "local":
            raise ApiError(code="FORBIDDEN", status=403, message="Local password change only")
        new = validate_password(new, settings.password_policy_json)
        if LocalProvider().verify_credentials(user.username, current, db_session()) is None:
            raise ApiError(code="FORBIDDEN", status=403, message="Invalid current password")
        # Hashing is deliberately slow, so finish it before locking the catalogue.
        new_hash = get_password_hasher().hash(new)
        db_session.rollback()

        # Serialize password changes and session rotation with a catalogue write transaction.
        # Another change in the meantime ended this session, which the second check notices.
        db_session.execute(text("BEGIN IMMEDIATE"))
        user, settings = current_session()
        now = datetime.now(timezone.utc)
        user.password_hash = new_hash
        user.updated_at = now
        user.must_change_password = False
        user.session_version += 1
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
