r"""Active Directory authentication provider."""

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

from sqlalchemy.orm import Session

from litfoundry.directory import (
    DirectoryBindError,
    DirectoryClient,
    DirectoryConnectionError,
    DirectorySearchError,
)
from litfoundry.secrets import decrypt_secret

if TYPE_CHECKING:
    from litfoundry.catalog import DirectoryConfig, User


logger = logging.getLogger(__name__)


def binary_sid_filter(sid: str) -> str:
    """Return an exact LDAP filter for a SID given as text.

    Raises:
        ValueError: If the text is not a valid SID

    """
    if not re.fullmatch(r"S-1-[0-9]{1,15}(-[0-9]{1,10}){1,15}", sid):
        raise ValueError("Invalid SID format")
    authority, *parts = (int(part) for part in sid.split("-")[2:])
    try:
        value = bytes([1, len(parts)]) + authority.to_bytes(6, "big")
        value += b"".join(part.to_bytes(4, "little") for part in parts)
    except OverflowError as exc:
        raise ValueError("Invalid SID format") from exc
    return "(objectSid=" + "".join(f"\\{byte:02x}" for byte in value) + ")"


class ActiveDirectoryProvider:
    r"""Active Directory / LDAP authentication provider.

    Extends IdentityProvider interface with AD-specific authentication logic.
    """

    # Minimum time to equalize failed attempts (prevent timing attacks)
    MIN_ATTEMPT_TIME_SECONDS = 0.5

    def __init__(self, before_user_bind: Callable[[str], bool] | None = None):
        """Initialize an optional resolved-SID admission check for user binds."""
        self.before_user_bind = before_user_bind

    @property
    def provider_name(self) -> str:
        """Return the identity provider name."""
        return "active_directory"

    def verify_credentials(
        self, identifier: str, password: str, session: Session
    ) -> Optional["User"]:
        r"""Verify AD credentials and return the user if valid and provisioned.

        Args:
            identifier: UPN, sAMAccountName, or DOMAIN\username
            password: Plaintext password
            session: SQLAlchemy session

        Returns:
            User object if credentials valid and user provisioned, None otherwise

        """
        # Import here to avoid circular imports
        from litfoundry.catalog import DirectoryConfig, DirectoryIdentityBinding, User

        start_time = time.time()

        try:
            # Reject empty password before any directory call
            if not password:
                self._pad_timing(start_time)
                return None

            # Reject admin in any form (admin accounts must use local auth)
            if identifier.lower() == "admin":
                self._pad_timing(start_time)
                return None

            # Get AD configuration
            config = session.query(DirectoryConfig).filter_by(id=1).first()
            if (
                not config
                or not config.enabled
                or not config.service_account_username
                or not config.service_account_password_encrypted
            ):
                self._pad_timing(start_time)
                return None

            # Validate and normalize the identifier before any directory access.
            search_filter = self.build_search_filter(identifier, config)
            if search_filter is None:
                self._pad_timing(start_time)
                return None

            # Get or create directory client
            try:
                client = DirectoryClient(
                    domain_controllers=json.loads(config.domain_controllers_json),
                    base_dn=config.base_dn,
                    tls_mode=config.tls_mode,
                    ca_bundle_pem=decrypt_secret(config.ca_bundle_pem_encrypted)
                    if config.ca_bundle_pem_encrypted
                    else None,
                    connection_timeout=config.connection_timeout_seconds,
                    read_timeout=config.read_timeout_seconds,
                )
            except DirectoryConnectionError:
                self._pad_timing(start_time)
                return None

            # Decrypt service account password
            service_account_password = decrypt_secret(config.service_account_password_encrypted)

            # Search for the user through the service account
            try:
                result = client.connect_and_search(
                    service_account_dn=config.service_account_username,
                    service_account_password=service_account_password,
                    search_filter=search_filter,
                )

                user_dn = result["dn"]
                attributes = result["attributes"]

            except (DirectorySearchError, DirectoryBindError):
                self._pad_timing(start_time)
                return None
            except DirectoryConnectionError:
                # An outage is not a credential failure. Nothing about the account
                # is known yet, so reporting it reveals nothing.
                self._pad_timing(start_time)
                raise

            # Extract SID from search result
            sid = self._extract_sid(attributes.get("objectSid"))
            if not sid:
                self._pad_timing(start_time)
                return None

            # Check SID binding exists
            binding = session.query(DirectoryIdentityBinding).filter_by(sid=sid).first()
            if not binding:
                self._pad_timing(start_time)
                return None

            # The stable SID may be known under an alias not yet in our catalogue.
            # Never verify that user's password until the caller admits this SID.
            if self.before_user_bind is not None and not self.before_user_bind(sid):
                self._pad_timing(start_time)
                return None

            # Load the user
            user = session.query(User).filter_by(id=binding.user_id).first()
            if not user or not user.active:
                self._pad_timing(start_time)
                return None

            # Check userAccountControl to verify not disabled or locked
            uac = attributes.get("userAccountControl", 0)
            computed_uac = attributes.get("msDS-User-Account-Control-Computed", 0)

            # Bit 1 (0x2) = disabled, Bit 4 (0x10) = lockout
            if (uac & 0x2) or (computed_uac & 0x2) or (computed_uac & 0x10):
                self._pad_timing(start_time)
                return None

            # Now bind as the user to verify their password
            try:
                authenticated = client.bind_as_user(user_dn, password)
                if not authenticated:
                    self._pad_timing(start_time)
                    return None
            except DirectoryBindError:
                self._pad_timing(start_time)
                return None
            except DirectoryConnectionError:
                self._pad_timing(start_time)
                return None

            # Update last login timestamp
            user.last_login_at = datetime.now(timezone.utc)
            session.commit()

            self._pad_timing(start_time)
            return user

        except DirectoryConnectionError:
            raise
        except Exception:
            # The caller sees a failed sign-in, so a defect here would be invisible.
            logger.exception("Active Directory sign-in failed unexpectedly")
            self._pad_timing(start_time)
            return None

    def change_password(self, user, new_password: str, session: Session) -> None:
        """Reject password changes for AD users.

        Args:
            user: User object
            new_password: New plaintext password
            session: SQLAlchemy session

        Raises:
            ValueError: Always, since AD users cannot change passwords locally

        """
        # Import here to avoid circular imports
        from litfoundry.catalog import DirectoryIdentityBinding

        # Check if this is an AD user
        binding = session.query(DirectoryIdentityBinding).filter_by(user_id=user.id).first()
        if binding:
            raise ValueError("Password changes are not allowed for Active Directory users")

    @staticmethod
    def parse_identifier(identifier: str, config: "DirectoryConfig") -> tuple[str, str, str] | None:
        """Validate an identifier and return account portion, LDAP attribute and value."""
        if not identifier or identifier != identifier.strip():
            return None

        account = identifier
        attribute = "sAMAccountName"
        if "\\" in identifier:
            if identifier.count("\\") != 1 or "@" in identifier:
                return None
            domain, account = identifier.split("\\", 1)
            if (
                not config.netbios_name
                or not domain
                or domain.casefold() != config.netbios_name.casefold()
            ):
                return None
            value = account
        elif "@" in identifier:
            if identifier.count("@") != 1:
                return None
            account, suffix = identifier.split("@", 1)
            suffixes = json.loads(config.upn_suffixes_json)
            if (
                not suffix
                or not isinstance(suffixes, list)
                or not any(
                    isinstance(allowed, str) and allowed.casefold() == suffix.casefold()
                    for allowed in suffixes
                )
            ):
                return None
            attribute = "userPrincipalName"
            value = identifier
        else:
            value = identifier

        if not account or account != account.strip() or account.casefold() == "admin":
            return None

        return account, attribute, value

    @staticmethod
    def build_search_filter(identifier: str, config: "DirectoryConfig") -> Optional[str]:
        """Validate a configured-domain identifier and escape its LDAP filter value."""
        parsed = ActiveDirectoryProvider.parse_identifier(identifier, config)
        if parsed is None:
            return None
        _, attribute, value = parsed
        return f"({attribute}={DirectoryClient.escape_filter_value(value)})"

    def _extract_sid(self, sid_value) -> Optional[str]:
        """Extract SID from ldap3 raw bytes or string.

        ldap3 returns objectSid as bytes in binary format. This method converts
        to string SID format (e.g., "S-1-5-21-...").
        """
        if not sid_value:
            return None

        if isinstance(sid_value, bytes):
            # Convert binary SID to string format
            return self._convert_binary_sid_to_string(sid_value)
        elif isinstance(sid_value, str):
            # Already a string SID
            return sid_value

        return None

    def _convert_binary_sid_to_string(self, binary_sid: bytes) -> Optional[str]:
        """Convert binary SID to string format.

        SID Format (binary):
        - Byte 0: Revision (always 0x01)
        - Byte 1: SubAuthority count (N)
        - Bytes 2-7: Authority (48-bit big-endian)
        - Bytes 8+: SubAuthorities (N * 4-byte little-endian integers)
        """
        if len(binary_sid) < 8:
            return None

        revision = binary_sid[0]
        sub_auth_count = binary_sid[1]

        if revision != 1:
            return None  # Only revision 1 SIDs are supported

        # Extract authority (6 bytes, big-endian)
        authority = int.from_bytes(binary_sid[2:8], byteorder="big")

        # Build SID string
        sid_string = f"S-{revision}-{authority}"

        # Extract and append sub-authorities (4 bytes each, little-endian)
        offset = 8
        for i in range(sub_auth_count):
            if offset + 4 > len(binary_sid):
                return None  # Corrupted SID

            sub_auth = int.from_bytes(binary_sid[offset : offset + 4], byteorder="little")
            sid_string += f"-{sub_auth}"
            offset += 4

        return sid_string

    def _pad_timing(self, start_time: float) -> None:
        """Pad execution time to minimize timing attacks."""
        elapsed = time.time() - start_time
        if elapsed < self.MIN_ATTEMPT_TIME_SECONDS:
            time.sleep(self.MIN_ATTEMPT_TIME_SECONDS - elapsed)
