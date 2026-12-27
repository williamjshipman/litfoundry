"""JWT session token management and rotation."""

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from flask import current_app, g, request
from flask_jwt_extended import JWTManager, create_access_token, create_refresh_token
from sqlalchemy import select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, scoped_session

from litfoundry.api.errors import ApiError, handle_api_error
from litfoundry.auth.throttling import DEFAULT_AD_IDENTIFIER_MAX_ATTEMPTS
from litfoundry.catalog import AuthSettings, DirectoryConfig, RefreshToken, User


def _session_error() -> ApiError:
    return ApiError(code="UNAUTHENTICATED", status=401, message="Invalid session")


def _password_change_required() -> ApiError:
    return ApiError(
        code="FORBIDDEN",
        status=403,
        message="Password change required",
        details={"detail": "PASSWORD_CHANGE_REQUIRED"},
    )


def _account_matches(
    user: User | None, settings: AuthSettings | None, claims: dict[str, Any]
) -> bool:
    return (
        user is not None
        and user.active
        and settings is not None
        and claims.get("sv") == user.session_version
        and claims.get("ar") == settings.revision
        and claims.get("provider") == user.account_type
    )


def _directory_matches(config: DirectoryConfig | None, claims: dict[str, Any]) -> bool:
    return (
        config is not None
        and config.enabled
        and claims.get("directory_revision") == config.directory_revision
    )


def _directory_grace_valid(config: DirectoryConfig, now: datetime) -> bool:
    last_success = config.last_directory_success_at
    if last_success is None:
        return False
    if last_success.tzinfo is None:
        last_success = last_success.replace(tzinfo=timezone.utc)
    return now - last_success <= timedelta(minutes=config.grace_period_minutes)


def configure_session_validation(jwt: JWTManager) -> None:
    """Revalidate every verified access JWT before any protected handler runs.

    Refresh tokens deliberately bypass this hook: rotation must inspect even
    already-consumed tokens under its own write transaction to detect replay.
    """

    @jwt.token_verification_loader
    def verify_current_session(_header: dict, claims: dict) -> bool:
        if claims.get("type") == "refresh":
            return True
        # Use a separate read session, not the handler's mutable transaction.
        # Failure to open the catalogue propagates its maintenance error.
        with current_app.config["DB_SESSION_FACTORY"].session_factory() as session:
            user_id = claims.get("sub")
            family_id = claims.get("family_id")
            if not isinstance(user_id, str) or not isinstance(family_id, str):
                raise _session_error()
            user = session.get(User, user_id)
            settings = session.get(AuthSettings, 1)
            if user is None or not _account_matches(user, settings, claims):
                raise _session_error()
            if user.account_type == "active_directory":
                config = session.get(DirectoryConfig, 1)
                if config is None or not _directory_matches(config, claims):
                    raise _session_error()
                if request.method not in ("GET", "HEAD", "OPTIONS") and not _directory_grace_valid(
                    config, datetime.now(timezone.utc)
                ):
                    raise _session_error()
            live_token = session.scalar(
                select(RefreshToken.jti)
                .where(
                    RefreshToken.user_id == user_id,
                    RefreshToken.family_id == family_id,
                    RefreshToken.revoked_at.is_(None),
                    RefreshToken.replaced_by.is_(None),
                )
                .limit(1)
            )
            if live_token is None:
                raise _session_error()
            g.session_verified = True
            if user.must_change_password and request.endpoint not in {
                "auth.get_me",
                "auth.change_password",
                "auth.logout",
            }:
                raise _password_change_required()
        return True

    @jwt.unauthorized_loader
    def missing_token(reason: str):
        if "csrf" in reason.lower():
            return handle_api_error(
                ApiError(code="FORBIDDEN", status=403, message="CSRF verification failed")
            )
        return handle_api_error(_session_error())

    @jwt.invalid_token_loader
    def invalid_token(_reason: str):
        return handle_api_error(_session_error())

    @jwt.expired_token_loader
    def expired_token(_header: dict, _claims: dict):
        return handle_api_error(_session_error())

    @jwt.revoked_token_loader
    def revoked_token(_header: dict, _claims: dict):
        return handle_api_error(_session_error())

    @jwt.token_verification_failed_loader
    def invalid_claims(_header: dict, _claims: dict):
        return handle_api_error(_session_error())


def get_or_create_auth_settings(session: Session | scoped_session[Session]) -> AuthSettings:
    """Get or create the single auth_settings row."""
    settings = session.query(AuthSettings).filter_by(id=1).first()
    if not settings:
        now = datetime.now(timezone.utc)
        throttle_policy = {
            "per_ip_max_attempts": 10,
            "per_identifier_max_attempts": 5,
            "ad_per_identifier_max_attempts": DEFAULT_AD_IDENTIFIER_MAX_ATTEMPTS,
            "window_minutes": 15,
            "backoff_base_seconds": 1.0,
            "backoff_max_seconds": 900,
        }
        statement = insert(AuthSettings).values(
            id=1,
            password_policy_json='{"min_length": 8}',
            access_token_minutes=15,
            refresh_token_hours=7 * 24,
            throttle_policy_json=json.dumps(throttle_policy),
            revision=1,
            created_at=now,
            updated_at=now,
        )
        # Multiple first sign-ins can initialize the singleton concurrently.
        session.execute(statement.on_conflict_do_nothing(index_elements=[AuthSettings.id]))
        session.commit()
        settings = session.get(AuthSettings, 1)
        if settings is None:
            raise RuntimeError("Authentication settings initialization failed")
    return settings


def _token_claims(
    user: User,
    settings: AuthSettings,
    session: Session | scoped_session[Session],
) -> dict[str, Any]:
    """Get claims from persisted account and configuration, never request data."""
    claims = {
        "user_id": user.id,
        "username": user.username,
        "role": user.role,
        "provider": user.account_type,
        "sv": user.session_version,
        "ar": settings.revision,
    }
    if user.account_type == "active_directory":
        config = session.get(DirectoryConfig, 1)
        if config is None or not config.enabled:
            raise ValueError("Directory sessions are unavailable")
        claims["directory_revision"] = config.directory_revision
    return claims


def _issue_pair(
    user: User,
    session: Session | scoped_session[Session],
    settings: AuthSettings,
    family_id: str,
    refresh_jti: str,
    now: datetime,
) -> dict[str, Any]:
    access_expires = timedelta(minutes=settings.access_token_minutes)
    refresh_expires = timedelta(hours=settings.refresh_token_hours)
    claims = {**_token_claims(user, settings, session), "family_id": family_id}
    access_token = create_access_token(
        identity=user.id, additional_claims=claims, expires_delta=access_expires
    )
    refresh_token = create_refresh_token(
        identity=user.id,
        additional_claims={**claims, "jti": refresh_jti},
        expires_delta=refresh_expires,
    )
    session.add(
        RefreshToken(
            jti=refresh_jti,
            user_id=user.id,
            family_id=family_id,
            expires_at=now + refresh_expires,
            revoked_at=None,
            replaced_by=None,
            created_at=now,
        )
    )
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expires_in": int(access_expires.total_seconds()),
    }


def create_token_pair(
    user: User,
    session: Session | scoped_session[Session],
    settings: Optional[AuthSettings] = None,
) -> dict[str, Any]:
    """Issue a tracked token family at sign-in and persist its refresh token."""
    if settings is None:
        settings = get_or_create_auth_settings(session)
    if not user.active:
        raise ValueError("Inactive account")
    pair = _issue_pair(
        user, session, settings, str(uuid4()), str(uuid4()), datetime.now(timezone.utc)
    )
    session.commit()
    return pair


def _revoke_family(
    session: Session | scoped_session[Session], family_id: str, user_id: str, now: datetime
) -> None:
    """Revoke every live refresh token in the verified user's family."""
    session.query(RefreshToken).filter_by(
        family_id=family_id, user_id=user_id, revoked_at=None
    ).update({"revoked_at": now}, synchronize_session=False)
    session.commit()


def rotate_refresh_token(
    old_jti: str,
    family_id: str,
    user_id: str,
    session: Session | scoped_session[Session],
    *,
    claims: dict[str, Any],
) -> tuple[str, str]:
    """Atomically rotate a verified refresh token; replay revokes its family.

    The SQLite writer lock is acquired before reading token state so two
    simultaneous requests cannot both consume the same token.
    """
    session.execute(text("BEGIN IMMEDIATE"))
    token = session.get(RefreshToken, old_jti)
    if token is None or token.family_id != family_id or token.user_id != user_id:
        raise ValueError("Invalid refresh token")

    now = datetime.now(timezone.utc)
    # Check replacement first: a rotated token is revoked too, but replay
    # must still revoke its replacement and all other members of the family.
    if token.replaced_by is not None:
        _revoke_family(session, family_id, user_id, now)
        raise ValueError("Refresh token replay")
    if token.revoked_at is not None:
        raise ValueError("Revoked refresh token")

    expires_at = token.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        raise ValueError("Expired refresh token")

    user = session.get(User, user_id)
    settings = session.get(AuthSettings, 1)
    if user is None or settings is None or not _account_matches(user, settings, claims):
        _revoke_family(session, family_id, user_id, now)
        raise ValueError("Session no longer valid")
    if user.must_change_password:
        raise _password_change_required()

    if user.account_type == "active_directory":
        config = session.get(DirectoryConfig, 1)
        if (
            config is None
            or not _directory_matches(config, claims)
            or not _directory_grace_valid(config, now)
        ):
            _revoke_family(session, family_id, user_id, now)
            raise ValueError("Directory session no longer valid")

    new_jti = str(uuid4())
    token.revoked_at = now
    token.replaced_by = new_jti
    pair = _issue_pair(user, session, settings, family_id, new_jti, now)
    session.commit()
    return str(pair["access_token"]), str(pair["refresh_token"])


def revoke_user_sessions(user_id: str, session: Session | scoped_session[Session]) -> int:
    """Revoke all refresh tokens for a user (logout all sessions).

    Args:
        user_id: User ID
        session: SQLAlchemy session

    Returns:
        Number of tokens revoked

    """
    now = datetime.now(timezone.utc)
    tokens = (
        session.query(RefreshToken)
        .filter_by(
            user_id=user_id,
            revoked_at=None,
        )
        .all()
    )

    count = 0
    for token in tokens:
        token.revoked_at = now
        count += 1

    if count > 0:
        session.commit()

    return count


def is_refresh_token_valid(jti: str, session: Session | scoped_session[Session]) -> bool:
    """Check if a refresh token JTI is valid (exists, not revoked, not expired).

    Args:
        jti: Token JTI
        session: SQLAlchemy session

    Returns:
        True if valid, False otherwise

    """
    token = session.query(RefreshToken).filter_by(jti=jti).first()
    if not token:
        return False

    if token.revoked_at:
        return False

    if token.replaced_by:
        return False

    now = datetime.now(timezone.utc)
    expires_at = token.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    return expires_at >= now
