"""Active Directory user revalidation.

Rechecks every active AD-bound user and revokes the sessions of accounts that are
disabled, locked, deleted or re-created with another SID. Workers run it on the
configured interval through ``litfoundry.jobs.housekeeping``.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from sqlalchemy import text, update
from sqlalchemy.orm import Session

from litfoundry.auth.ad_provider import ActiveDirectoryProvider, binary_sid_filter
from litfoundry.catalog import (
    AuditEvent,
    DirectoryConfig,
    DirectoryIdentityBinding,
    RefreshToken,
    User,
)
from litfoundry.directory import (
    DirectoryBindError,
    DirectoryClient,
    DirectoryConnectionError,
    DirectorySearchError,
)
from litfoundry.directory.client import DirectoryEntryNotFoundError
from litfoundry.secrets import decrypt_secret

if TYPE_CHECKING:
    from litfoundry.jobs.write import WriteCoordinator

logger = logging.getLogger(__name__)


class RevalidationResult(TypedDict):
    """Summary of an AD revalidation run."""

    total_users: int
    revoked_count: int
    errors: list[str]


def run_ad_revalidation(
    coordinator: "WriteCoordinator",
    *,
    data_root: Path | str | None = None,
    should_stop: Callable[[], bool] = lambda: False,
) -> RevalidationResult:
    """Recheck all active AD-bound users and revoke sessions that should end.

    The directory is queried without holding any database transaction. Results are
    then applied together, and only if the configuration is still the one checked.

    Args:
        coordinator: Write coordinator of the catalogue
        data_root: Explicit configured data root for non-Flask worker processes
        should_stop: Checked between users so that a worker can shut down

    Returns:
        The number of users checked, how many had sessions revoked, and errors

    """
    result: RevalidationResult = {"total_users": 0, "revoked_count": 0, "errors": []}
    with Session(coordinator.catalog_engine) as session:
        config = session.get(DirectoryConfig, 1)
        if config is None or not config.enabled:
            return result
        if not config.service_account_username or not config.service_account_password_encrypted:
            result["errors"].append("AD service account credentials are not configured")
            logger.error("AD revalidation: service account credentials are not configured")
            return result
        checked_config = (config.directory_revision, config.created_at)
        service_account_dn = config.service_account_username
        password = decrypt_secret(config.service_account_password_encrypted, data_root=data_root)
        client = DirectoryClient(
            domain_controllers=json.loads(config.domain_controllers_json),
            base_dn=config.base_dn,
            tls_mode=config.tls_mode,
            ca_bundle_pem=(
                decrypt_secret(config.ca_bundle_pem_encrypted, data_root=data_root)
                if config.ca_bundle_pem_encrypted
                else None
            ),
            connection_timeout=config.connection_timeout_seconds,
            read_timeout=config.read_timeout_seconds,
        )
        accounts = [
            (user_id, sid)
            for user_id, sid in session.query(User.id, DirectoryIdentityBinding.sid)
            .join(DirectoryIdentityBinding, User.id == DirectoryIdentityBinding.user_id)
            .filter(User.account_type == "active_directory", User.active.is_(True))
        ]

    result["total_users"] = len(accounts)
    unusable: dict[str, tuple[str, str]] = {}
    last_answer: datetime | None = None
    for user_id, sid in accounts:
        if should_stop():
            break
        try:
            search_filter = binary_sid_filter(sid)
        except ValueError:
            result["errors"].append(f"User {user_id} is bound to an invalid SID")
            logger.warning(f"AD revalidation: user {user_id} is bound to an invalid SID")
            continue
        try:
            reason = _unusable_reason(client, service_account_dn, password, sid, search_filter)
            last_answer = datetime.now(timezone.utc)
            if reason:
                unusable[user_id] = (sid, reason)
        except DirectorySearchError as exc:
            # The directory answered, but not usefully for this one account.
            last_answer = datetime.now(timezone.utc)
            result["errors"].append(f"Could not check user {user_id}")
            logger.warning(f"AD revalidation could not check user {user_id}: {exc}")
        except (DirectoryBindError, DirectoryConnectionError) as exc:
            # Every other user would fail the same way, each after a full timeout.
            result["errors"].append("The directory could not be reached")
            logger.error(f"AD revalidation stopped, directory unavailable: {exc}")
            break

    if last_answer is not None:
        with coordinator.write_unit(), Session(coordinator.catalog_engine) as session:
            session.execute(text("BEGIN IMMEDIATE"))
            config = session.get(DirectoryConfig, 1)
            if (
                config is None
                or not config.enabled
                or (config.directory_revision, config.created_at) != checked_config
            ):
                logger.info("AD revalidation discarded: the configuration changed meanwhile")
                return result
            config.last_directory_success_at = last_answer
            for user_id, (sid, reason) in unusable.items():
                if _revoke_sessions(session, user_id, sid, reason):
                    result["revoked_count"] += 1
            session.commit()

    logger.info(
        f"AD revalidation completed: {result['total_users']} users, "
        f"{result['revoked_count']} revoked, {len(result['errors'])} errors"
    )
    return result


def _unusable_reason(
    client: DirectoryClient, service_account_dn: str, password: str, sid: str, search_filter: str
) -> str | None:
    """Return why an account may no longer hold a session, or None if it may."""
    try:
        # Look up by SID: names change, and a new account can reuse an old name.
        entry = client.connect_and_search(
            service_account_dn=service_account_dn,
            service_account_password=password,
            search_filter=search_filter,
        )
    except DirectoryEntryNotFoundError:
        return "deleted"
    attributes = entry["attributes"]
    found_sid = ActiveDirectoryProvider()._extract_sid(attributes.get("objectSid"))
    if found_sid is None:
        raise DirectorySearchError("the result has no valid SID")
    if found_sid != sid:
        return "sid_changed"
    if attributes.get("userAccountControl", 0) & 0x0002:
        return "disabled"
    if attributes.get("msDS-User-Account-Control-Computed", 0) & 0x0010:
        return "locked"
    return None


def _revoke_sessions(session: Session, user_id: str, sid: str, reason: str) -> bool:
    """End a user's live sessions, unless the account was rebound meanwhile."""
    bound = session.query(DirectoryIdentityBinding).filter_by(user_id=user_id, sid=sid).first()
    if bound is None:
        return False
    now = datetime.now(timezone.utc)
    live = session.query(RefreshToken).filter_by(user_id=user_id, revoked_at=None)
    # Without a live token there is no session, so later runs have nothing to repeat.
    if not live.update({"revoked_at": now}, synchronize_session=False):
        return False
    session.execute(
        update(User).where(User.id == user_id).values(session_version=User.session_version + 1)
    )
    session.add(
        AuditEvent(
            id=str(uuid4()),
            action="directory_sessions_revoked",
            resource_type="user",
            resource_id=user_id,
            details=json.dumps({"reason": reason, "sid": sid}),
            status="success",
            created_at=now,
        )
    )
    logger.warning(f"AD user {user_id} is {reason} in the directory; sessions revoked")
    return True
