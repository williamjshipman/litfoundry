"""Active Directory user revalidation logic.

Periodic revalidation checks each AD user's account state and revokes sessions
if the account is disabled, locked, deleted, or has changed SID.

This module encapsulates the revalidation logic and will be integrated with
the background job framework (m2-background-jobs) once it is available.
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict

from sqlalchemy import and_
from sqlalchemy.orm import Session

from litfoundry.auth.ad_provider import ActiveDirectoryProvider
from litfoundry.catalog import DirectoryConfig, DirectoryIdentityBinding, User
from litfoundry.directory import DirectoryClient
from litfoundry.directory.client import DirectoryEntryNotFoundError, escape_filter_chars
from litfoundry.secrets import decrypt_secret

logger = logging.getLogger(__name__)


class RevalidationResult(TypedDict):
    """Summary of an AD revalidation run."""

    total_users: int
    revoked_count: int
    errors: list[str]


def run_ad_revalidation(
    db_session: Session, *, data_root: Path | str | None = None
) -> RevalidationResult:
    """Run periodic revalidation of all active AD-bound users.

    Checks each user's account state in the directory:
    - If disabled, locked, deleted, or SID changed: revoke sessions via session_version
    - Update last_directory_success_at on successful domain contact

    Args:
        db_session: Catalogue session
        data_root: Explicit configured data root for non-Flask worker processes

    Returns:
        dict with keys:
            - total_users: number of AD users checked
            - revoked_count: number of users who had sessions revoked
            - errors: list of error messages

    """
    result: RevalidationResult = {
        "total_users": 0,
        "revoked_count": 0,
        "errors": [],
    }

    try:
        # Get AD configuration
        ad_config = db_session.query(DirectoryConfig).filter_by(id=1).first()
        if not ad_config or not ad_config.enabled:
            logger.info("AD revalidation: AD not configured or disabled")
            return result

        if (
            not ad_config.service_account_username
            or not ad_config.service_account_password_encrypted
        ):
            raise ValueError("AD service account credentials are not configured")
        service_account_dn = ad_config.service_account_username
        password = decrypt_secret(ad_config.service_account_password_encrypted, data_root=data_root)
        ca_bundle_pem = (
            decrypt_secret(ad_config.ca_bundle_pem_encrypted, data_root=data_root)
            if ad_config.ca_bundle_pem_encrypted
            else None
        )
        client = DirectoryClient(
            domain_controllers=json.loads(ad_config.domain_controllers_json),
            base_dn=ad_config.base_dn,
            tls_mode=ad_config.tls_mode,
            ca_bundle_pem=ca_bundle_pem,
            connection_timeout=ad_config.connection_timeout_seconds,
            read_timeout=ad_config.read_timeout_seconds,
        )

        try:
            # Get all active AD users with bindings
            ad_users = (
                db_session.query(User, DirectoryIdentityBinding)
                .join(DirectoryIdentityBinding, User.id == DirectoryIdentityBinding.user_id)
                .filter(
                    and_(
                        User.account_type == "active_directory",
                        User.active.is_(True),
                    )
                )
                .all()
            )

            result["total_users"] = len(ad_users)

            for user, binding in ad_users:
                try:
                    # Search for the user in AD
                    if binding.samaccountname_normalized:
                        escaped = escape_filter_chars(binding.samaccountname_normalized)
                        search_filter = f"(sAMAccountName={escaped})"
                    elif binding.upn_normalized:
                        escaped = escape_filter_chars(binding.upn_normalized)
                        search_filter = f"(userPrincipalName={escaped})"
                    else:
                        raise ValueError("AD binding is missing a searchable identifier")

                    try:
                        entry = client.connect_and_search(
                            service_account_dn=service_account_dn,
                            service_account_password=password,
                            search_filter=search_filter,
                        )
                    except DirectoryEntryNotFoundError:
                        # User deleted in AD - revoke sessions
                        logger.warning(
                            f"AD user revocation: {user.id} deleted in directory",
                            extra={"user_id": user.id, "reason": "deleted"},
                        )
                        user.session_version += 1
                        db_session.add(user)
                        result["revoked_count"] += 1
                        continue

                    # Get the user object
                    user_entry = entry["attributes"]

                    # Check SID - if changed, revoke
                    new_sid = ActiveDirectoryProvider()._extract_sid(user_entry.get("objectSid"))
                    if new_sid is None:
                        raise ValueError("AD result is missing a valid SID")
                    if new_sid != binding.sid:
                        logger.warning(
                            f"AD user revocation: {user.id} SID changed",
                            extra={"user_id": user.id, "reason": "sid_changed"},
                        )
                        user.session_version += 1
                        db_session.add(user)
                        result["revoked_count"] += 1
                        continue

                    # Check account state flags
                    user_account_control = user_entry.get("userAccountControl")
                    computed_uac = user_entry.get("msDS-User-Account-Control-Computed")

                    # Check if disabled (bit 1 in userAccountControl)
                    if user_account_control and (user_account_control & 0x0002):
                        logger.warning(
                            f"AD user revocation: {user.id} disabled in directory",
                            extra={"user_id": user.id, "reason": "disabled"},
                        )
                        user.session_version += 1
                        db_session.add(user)
                        result["revoked_count"] += 1
                        continue

                    # Check if locked (bit 4 in msDS-User-Account-Control-Computed)
                    if computed_uac and (computed_uac & 0x0010):
                        logger.warning(
                            f"AD user revocation: {user.id} locked in directory",
                            extra={"user_id": user.id, "reason": "locked"},
                        )
                        user.session_version += 1
                        db_session.add(user)
                        result["revoked_count"] += 1
                        continue

                except Exception as e:
                    result["errors"].append(f"Error checking user {user.id}: {str(e)}")
                    logger.exception(f"Error revalidating user {user.id}")
                    continue

            # Update last_directory_success_at
            if not result["errors"] and ad_users:
                ad_config.last_directory_success_at = datetime.now(timezone.utc)
                db_session.add(ad_config)
            db_session.commit()

            logger.info(
                f"AD revalidation completed: {result['total_users']} users, "
                f"{result['revoked_count']} revoked",
                extra={
                    "total_users": result["total_users"],
                    "revoked_count": result["revoked_count"],
                },
            )

        finally:
            try:
                client.disconnect()
            except Exception as e:
                logger.warning(f"Error disconnecting from directory: {e}")

    except Exception as e:
        result["errors"].append(f"Revalidation failed: {str(e)}")
        logger.exception("AD revalidation failed")

    return result
