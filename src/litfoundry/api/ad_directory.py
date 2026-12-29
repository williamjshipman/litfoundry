"""Active Directory admin endpoints."""

import json
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify
from sqlalchemy import select, text, update
from sqlalchemy.orm import scoped_session

from litfoundry.api.admin import log_audit_event, require_admin
from litfoundry.api.errors import ApiError
from litfoundry.api.middleware import mutating_route
from litfoundry.api.validation import integer_field, json_object, string_field, string_list_field
from litfoundry.auth.ad_provider import ActiveDirectoryProvider
from litfoundry.catalog import DirectoryConfig, DirectoryIdentityBinding, RefreshToken, User
from litfoundry.directory import (
    DirectoryAmbiguousError,
    DirectoryBindError,
    DirectoryClient,
    DirectoryConnectionError,
    DirectoryEntryNotFoundError,
    DirectorySearchError,
)
from litfoundry.secrets import decrypt_secret, encrypt_secret

bp = Blueprint("admin_directory", __name__, url_prefix="/api/v1/admin/ad-directory")


@bp.route("", methods=["GET"])
def get_directory_config():
    """Get the current AD configuration (without password)."""
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        config = db_session.query(DirectoryConfig).filter_by(id=1).first()

        if not config:
            return jsonify(None), 200

        return jsonify(
            {
                "id": config.id,
                "domain_name": config.domain_name,
                "netbios_name": config.netbios_name,
                "upn_suffixes": json.loads(config.upn_suffixes_json),
                "domain_controllers": json.loads(config.domain_controllers_json),
                "base_dn": config.base_dn,
                "tls_mode": config.tls_mode,
                "connection_timeout_seconds": config.connection_timeout_seconds,
                "read_timeout_seconds": config.read_timeout_seconds,
                "revalidation_interval_minutes": config.revalidation_interval_minutes,
                "grace_period_minutes": config.grace_period_minutes,
                "service_account_username": config.service_account_username,
                "enabled": config.enabled,
                "last_test_passed_revision": config.last_test_passed_revision,
                "last_directory_success_at": config.last_directory_success_at.isoformat()
                if config.last_directory_success_at
                else None,
                "directory_revision": config.directory_revision,
                "created_at": config.created_at.isoformat(),
                "updated_at": config.updated_at.isoformat(),
            }
        ), 200
    finally:
        db_session.remove()


@bp.route("", methods=["PUT"])
@mutating_route(admin_only=True)
def set_directory_config():
    """Set or update the AD configuration."""
    require_admin()

    data = json_object()
    if not data:
        raise ApiError("VALIDATION_ERROR", 400, "Request body required")

    # Enable/disable is a separate operation, not an edit to a tested revision.
    toggle = set(data) == {"enabled"}
    if "enabled" in data and not toggle:
        raise ApiError("VALIDATION_ERROR", 400, "Save and test settings before enabling")
    if toggle:
        if not isinstance(data["enabled"], bool):
            raise ApiError("VALIDATION_ERROR", 400, "enabled must be a boolean")
        return _toggle_directory(data["enabled"])

    # Validate required fields
    required = ["domain_name", "domain_controllers", "base_dn", "tls_mode"]
    for field in required:
        if field not in data:
            raise ApiError("VALIDATION_ERROR", 400, f"Missing required field: {field}")

    for field in ("domain_name", "base_dn"):
        if not string_field(data, field).strip():
            raise ApiError("VALIDATION_ERROR", 400, f"{field} must not be blank")

    # Nullable fields retain their existing semantics: null/empty optional
    # identifiers clear the value, an empty password does not overwrite a
    # stored password, and an empty/null CA bundle clears it.
    for field in (
        "netbios_name",
        "service_account_username",
        "service_account_password",
        "ca_bundle_pem",
    ):
        if field in data and data[field] is not None:
            string_field(data, field)

    string_list_field(data, "domain_controllers", allow_empty=False)
    if "upn_suffixes" in data:
        string_list_field(data, "upn_suffixes")

    # Bound directory I/O to five minutes per connect/read operation. Minute
    # intervals use a signed 32-bit range to avoid overflow in storage and
    # timedelta arithmetic.
    for field in ("connection_timeout_seconds", "read_timeout_seconds"):
        if field in data:
            integer_field(data, field, minimum=1, maximum=300)
    for field in ("revalidation_interval_minutes", "grace_period_minutes"):
        if field in data:
            integer_field(
                data,
                field,
                minimum=0 if field == "grace_period_minutes" else 1,
                maximum=2**31 - 1,
            )

    # Validate TLS mode
    if string_field(data, "tls_mode") not in ("ldaps", "starttls"):
        raise ApiError("VALIDATION_ERROR", 400, "Invalid TLS mode")

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        db_session.execute(text("BEGIN IMMEDIATE"))
        config = db_session.query(DirectoryConfig).filter_by(id=1).first()

        if config:
            config.domain_name = data.get("domain_name", config.domain_name)
            config.netbios_name = data.get("netbios_name", config.netbios_name)
            config.upn_suffixes_json = json.dumps(
                data.get("upn_suffixes", json.loads(config.upn_suffixes_json))
            )
            config.domain_controllers_json = json.dumps(
                data.get("domain_controllers", json.loads(config.domain_controllers_json))
            )
            config.base_dn = data.get("base_dn", config.base_dn)
            config.tls_mode = data.get("tls_mode", config.tls_mode)
            config.connection_timeout_seconds = data.get(
                "connection_timeout_seconds", config.connection_timeout_seconds
            )
            config.read_timeout_seconds = data.get(
                "read_timeout_seconds", config.read_timeout_seconds
            )
            config.revalidation_interval_minutes = data.get(
                "revalidation_interval_minutes", config.revalidation_interval_minutes
            )
            config.grace_period_minutes = data.get(
                "grace_period_minutes", config.grace_period_minutes
            )
            config.service_account_username = data.get(
                "service_account_username", config.service_account_username
            )

            # Handle password update (write-only)
            if "service_account_password" in data:
                if data["service_account_password"]:
                    config.service_account_password_encrypted = encrypt_secret(
                        data["service_account_password"]
                    )

            if "ca_bundle_pem" in data:
                config.ca_bundle_pem_encrypted = (
                    encrypt_secret(data["ca_bundle_pem"]) if data["ca_bundle_pem"] else None
                )

            _revoke_ad_sessions(db_session)
            config.enabled = False  # Require test before enabling
            config.last_test_passed_revision = None
            config.last_directory_success_at = None
            config.directory_revision += 1  # Increment revision on change
            config.updated_at = datetime.now(timezone.utc)
        else:
            # Create new config
            ca_bundle_pem = None
            if "ca_bundle_pem" in data:
                ca_bundle_pem = (
                    encrypt_secret(data["ca_bundle_pem"]) if data["ca_bundle_pem"] else None
                )

            service_account_password = None
            if "service_account_password" in data:
                service_account_password = (
                    encrypt_secret(data["service_account_password"])
                    if data["service_account_password"]
                    else None
                )

            config = DirectoryConfig(
                id=1,
                domain_name=data.get("domain_name"),
                netbios_name=data.get("netbios_name"),
                upn_suffixes_json=json.dumps(data.get("upn_suffixes", [])),
                domain_controllers_json=json.dumps(data.get("domain_controllers", [])),
                base_dn=data.get("base_dn"),
                tls_mode=data.get("tls_mode"),
                ca_bundle_pem_encrypted=ca_bundle_pem,
                connection_timeout_seconds=data.get("connection_timeout_seconds", 30),
                read_timeout_seconds=data.get("read_timeout_seconds", 30),
                revalidation_interval_minutes=data.get("revalidation_interval_minutes", 15),
                grace_period_minutes=data.get("grace_period_minutes", 60),
                service_account_username=data.get("service_account_username"),
                service_account_password_encrypted=service_account_password,
                enabled=False,
                directory_revision=1,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            db_session.add(config)

        db_session.commit()

        # Log audit event
        log_audit_event(
            "update",
            "directory_config",
            "1",
            f"Updated AD configuration: {data.get('domain_name')}",
        )

        return jsonify({"message": "Configuration saved"}), 200
    except ApiError:
        raise
    except Exception as e:
        current_app.logger.error(f"Error setting directory config: {str(e)}")
        raise ApiError("INTERNAL_ERROR", 500, "Failed to save configuration")
    finally:
        db_session.remove()


def _revoke_ad_sessions(session):
    """Permanently revoke existing AD families, including across disable/re-enable."""
    ad_users = select(User.id).where(User.account_type == "active_directory")
    session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id.in_(ad_users), RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(timezone.utc))
    )
    session.execute(
        update(User)
        .where(User.account_type == "active_directory")
        .values(session_version=User.session_version + 1)
    )


def _toggle_directory(enabled: bool):
    session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        session.execute(text("BEGIN IMMEDIATE"))
        config = session.get(DirectoryConfig, 1)
        if not config:
            raise ApiError("VALIDATION_ERROR", 400, "No AD configuration found")
        if enabled and (
            not config.service_account_username
            or not config.service_account_password_encrypted
            or config.last_test_passed_revision != config.directory_revision
        ):
            raise ApiError(
                "VALIDATION_ERROR", 400, "A passing test of the current configuration is required"
            )
        if config.enabled and not enabled:
            _revoke_ad_sessions(session)
        config.enabled = enabled
        config.updated_at = datetime.now(timezone.utc)
        session.commit()
        log_audit_event("enable" if enabled else "disable", "directory_config", "1")
        return jsonify({"message": "Configuration saved", "enabled": enabled}), 200
    finally:
        session.remove()


@bp.route("", methods=["DELETE"])
@mutating_route(admin_only=True)
def delete_directory_config():
    """Delete the AD configuration and revoke AD sessions."""
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        config = db_session.query(DirectoryConfig).filter_by(id=1).first()

        if config:
            _revoke_ad_sessions(db_session)
            db_session.delete(config)

            # Delete all directory bindings
            db_session.query(DirectoryIdentityBinding).delete()

            db_session.commit()

            # Log audit event
            log_audit_event("delete", "directory_config", "1", "Deleted AD configuration")

        return jsonify({"message": "Configuration deleted"}), 200
    except Exception as e:
        current_app.logger.error(f"Error deleting directory config: {str(e)}")
        raise ApiError("INTERNAL_ERROR", 500, "Failed to delete configuration")
    finally:
        db_session.remove()


@bp.route("/test", methods=["POST"])
@mutating_route(admin_only=True)
def test_directory_connection():
    """Test the directory connection and return sanitized results."""
    require_admin()

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        config = db_session.query(DirectoryConfig).filter_by(id=1).first()

        if not config:
            raise ApiError("VALIDATION_ERROR", 400, "No AD configuration found")

        # Validate that service account is configured
        if not config.service_account_username or not config.service_account_password_encrypted:
            raise ApiError("VALIDATION_ERROR", 400, "Service account credentials required")

        # Capture the immutable tested revision. A concurrent edit must never be
        # marked tested by an earlier network request.
        revision = config.directory_revision
        created_at = config.created_at
        controllers = json.loads(config.domain_controllers_json)
        base_dn = config.base_dn
        tls_mode = config.tls_mode
        connection_timeout = config.connection_timeout_seconds
        read_timeout = config.read_timeout_seconds
        service_account_dn = config.service_account_username
        ca_encrypted = config.ca_bundle_pem_encrypted
        password_encrypted = config.service_account_password_encrypted
        db_session.rollback()
        success = False
        checks = []
        try:
            ca_bundle_pem = decrypt_secret(ca_encrypted) if ca_encrypted else None
            password = decrypt_secret(password_encrypted)
            for controller in controllers:
                try:
                    client = DirectoryClient(
                        domain_controllers=[controller],
                        base_dn=base_dn,
                        tls_mode=tls_mode,
                        ca_bundle_pem=ca_bundle_pem,
                        connection_timeout=connection_timeout,
                        read_timeout=read_timeout,
                    )
                    client.connect_and_search(
                        service_account_dn=service_account_dn,
                        service_account_password=password,
                        search_filter="(objectClass=*)",
                        attributes=["cn"],
                        base_only=True,
                    )
                    checks.append({"controller": controller, "success": True})
                except (DirectoryConnectionError, DirectorySearchError, DirectoryBindError) as exc:
                    checks.append(
                        {"controller": controller, "success": False, "error": type(exc).__name__}
                    )
            success = bool(checks) and all(check["success"] for check in checks)
        except Exception:
            # Never expose decrypted secrets or unsanitized LDAP exception text.
            success = False

        db_session.execute(text("BEGIN IMMEDIATE"))
        current = db_session.get(DirectoryConfig, 1)
        if (
            not current
            or current.directory_revision != revision
            or current.created_at != created_at
        ):
            raise ApiError("VALIDATION_ERROR", 400, "Configuration changed during test; test again")
        current.last_test_passed_revision = revision if success else None
        if success:
            current.last_directory_success_at = datetime.now(timezone.utc)
        elif current.enabled:
            current.enabled = False
            _revoke_ad_sessions(db_session)
        db_session.commit()
        log_audit_event(
            "test" if success else "directory_check_failed",
            "directory_config",
            "1",
            json.dumps(checks),
            status="success" if success else "failure",
        )

        return jsonify(
            {
                "success": success,
                "message": "Directory connection successful"
                if success
                else "Connection test failed",
                "checks": checks,
            }
        ), 200 if success else 400

    except ApiError:
        raise
    except Exception as e:
        current_app.logger.error(f"Error testing directory connection: {str(e)}")
        raise ApiError("INTERNAL_ERROR", 500, "Failed to test connection")
    finally:
        db_session.remove()


@bp.route("/resolve-user", methods=["POST"])
def resolve_ad_user():
    """Resolve an AD user and return their details."""
    require_admin()

    data = json_object()
    identifier = string_field(data, "identifier").strip()
    if not identifier:
        raise ApiError("VALIDATION_ERROR", 400, "identifier required")

    db_session = scoped_session(current_app.config["DB_SESSION_FACTORY"])
    try:
        config = db_session.query(DirectoryConfig).filter_by(id=1).first()

        if not config:
            raise ApiError("VALIDATION_ERROR", 400, "No AD configuration found")

        if not config.service_account_username or not config.service_account_password_encrypted:
            raise ApiError("VALIDATION_ERROR", 400, "Service account not configured")

        search_filter = ActiveDirectoryProvider.build_search_filter(identifier, config)
        if search_filter is None:
            raise ApiError("VALIDATION_ERROR", 400, "Invalid directory identifier")

        # Decrypt service account password
        service_account_password = decrypt_secret(config.service_account_password_encrypted)

        # Create directory client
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

            result = client.connect_and_search(
                service_account_dn=config.service_account_username,
                service_account_password=service_account_password,
                search_filter=search_filter,
            )

            sid_value = ActiveDirectoryProvider()._extract_sid(
                result["attributes"].get("objectSid")
            )
            if not sid_value:
                raise ApiError("VALIDATION_ERROR", 400, "Directory user has no valid SID")

            return jsonify(
                {
                    "dn": result["dn"],
                    "sAMAccountName": result["attributes"].get("sAMAccountName"),
                    "userPrincipalName": result["attributes"].get("userPrincipalName"),
                    "displayName": result["attributes"].get("displayName"),
                    "objectSid": sid_value,
                    "enabled": not (result["attributes"].get("userAccountControl", 0) & 0x2),
                }
            ), 200

        except DirectoryAmbiguousError as exc:
            raise ApiError(
                "AD_IDENTITY_AMBIGUOUS", 409, "More than one directory account matches"
            ) from exc
        except DirectoryEntryNotFoundError as exc:
            raise ApiError("NOT_FOUND", 404, "No matching directory account") from exc
        except DirectoryConnectionError as exc:
            # LDAP messages can name internal hosts, so they only go to the log.
            current_app.logger.warning(f"Could not resolve a directory user: {exc}")
            raise ApiError(
                "DIRECTORY_UNAVAILABLE",
                503,
                "The directory could not complete the lookup. Test the connection for details.",
            ) from exc

    except ApiError:
        raise
    except Exception as e:
        current_app.logger.error(f"Error resolving AD user: {str(e)}")
        raise ApiError("INTERNAL_ERROR", 500, "Failed to resolve user")
    finally:
        db_session.remove()
