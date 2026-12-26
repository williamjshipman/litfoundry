"""Regression tests for password policy, exact credentials and AD rebind audit."""

import json
from datetime import datetime, timezone

from litfoundry.catalog import AuditEvent, AuthSettings
from litfoundry.directory import DirectoryClient


def headers(client):
    """Provide browser Origin and CSRF header for signed-in mutations."""
    return {
        "Origin": "http://localhost",
        "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
    }


def login(client, username, password, provider="local"):
    """Sign in with the exact submitted credential."""
    return client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "provider": provider},
        headers={"Origin": "http://localhost"},
    )


def test_password_policy_and_exact_local_create_reset_change(app, client, admin_user_local):
    """All password creation paths use the active policy and honor whitespace."""
    reply = client.put(
        "/api/v1/admin/auth-settings",
        json={"password_policy": {"min_length": 14}},
        headers=headers(client),
    )
    assert reply.status_code == 200
    assert login(client, "admin", "AdminPass123").status_code == 200
    invalid = client.post(
        "/api/v1/admin/users",
        json={"username": "exactuser", "password": "Short123"},
        headers=headers(client),
    )
    assert invalid.status_code == 400 and invalid.json["code"] == "VALIDATION_ERROR"
    original = "  exactPassword  "
    created = client.post(
        "/api/v1/admin/users",
        json={"username": "exactuser", "password": original},
        headers=headers(client),
    )
    assert created.status_code == 201, created.json
    uid = created.json["id"]
    user = app.test_client()
    assert login(user, "exactuser", original).status_code == 200
    too_short = user.put(
        "/api/v1/auth/password",
        json={"current_password": original, "new_password": "Short123"},
        headers=headers(user),
    )
    assert too_short.status_code == 400
    changed = "  newPassword123  "
    assert (
        user.put(
            "/api/v1/auth/password",
            json={"current_password": original, "new_password": changed},
            headers=headers(user),
        ).status_code
        == 200
    )
    assert login(app.test_client(), "exactuser", changed).status_code == 200
    invalid = login(app.test_client(), "exactuser", changed.strip())
    assert invalid.status_code == 403 and invalid.json["message"] == "Invalid credentials"
    reset_path = f"/api/v1/admin/users/{uid}/reset-password"
    assert (
        client.post(reset_path, json={"password": "Short123"}, headers=headers(client)).status_code
        == 400
    )
    reset = "  resetPassword123  "
    assert (
        client.post(reset_path, json={"password": reset}, headers=headers(client)).status_code
        == 200
    )
    assert login(app.test_client(), "exactuser", reset).status_code == 200


def test_bootstrap_enforces_persisted_policy_and_exact_password(app, client):
    """A configured bootstrap minimum is enforced without trimming the password."""
    now = datetime.now(timezone.utc)
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        settings = session.get(AuthSettings, 1)
        if settings is None:
            settings = AuthSettings(
                id=1,
                password_policy_json='{"min_length": 16}',
                access_token_minutes=15,
                refresh_token_hours=168,
                throttle_policy_json="{}",
                revision=1,
                created_at=now,
                updated_at=now,
            )
            session.add(settings)
        else:
            settings.password_policy_json = '{"min_length": 16}'
    token = (app.config["DATA_ROOT"] / "bootstrap-token.txt").read_text().strip()
    kwargs = {"headers": {"Origin": "http://localhost"}}
    too_short = client.post(
        "/api/v1/setup/admin", json={"token": token, "password": "shortPassword"}, **kwargs
    )
    assert too_short.status_code == 400
    password = "   bootstrapPassword   "
    assert (
        client.post(
            "/api/v1/setup/admin", json={"token": token, "password": password}, **kwargs
        ).status_code
        == 200
    )
    assert login(client, "admin", password).status_code == 200


def test_ad_login_preserves_raw_password_and_rebind_audit(
    app, client, admin_user_local, monkeypatch
):
    """Pass exact password through to LDAP and audit true old and new binding SID."""
    old_sid = "S-1-5-21-123-456-789"
    new_sid = "S-1-5-21-123-456-790"
    submitted = "  directory password  "
    received = []

    def search(self, **kwargs):
        return {
            "dn": "CN=Jane,DC=example,DC=test",
            "attributes": {
                "sAMAccountName": "jane",
                "userPrincipalName": "jane@example.test",
                "objectSid": old_sid,
                "userAccountControl": 0,
            },
        }

    def bind(self, dn, password):
        received.append(password)
        return password == submitted

    monkeypatch.setattr(DirectoryClient, "connect_and_search", search)
    monkeypatch.setattr(DirectoryClient, "bind_as_user", bind)
    path = "/api/v1/admin/ad-directory"
    config = {
        "domain_name": "example.test",
        "domain_controllers": ["dc.example.test"],
        "base_dn": "DC=example,DC=test",
        "tls_mode": "ldaps",
        "service_account_username": "CN=svc,DC=example,DC=test",
        "service_account_password": "synthetic",
    }
    assert client.put(path, json=config, headers=headers(client)).status_code == 200
    assert client.post(path + "/test", headers=headers(client)).status_code == 200
    assert client.put(path, json={"enabled": True}, headers=headers(client)).status_code == 200
    created = client.post(
        "/api/v1/admin/users",
        json={
            "account_type": "active_directory",
            "sid": old_sid,
            "samaccountname": "jane",
            "upn": "jane@example.test",
        },
        headers=headers(client),
    )
    assert created.status_code == 201, created.json
    user_id = created.json["id"]
    assert login(app.test_client(), "jane", submitted, "active_directory").status_code == 200
    assert received == [submitted]
    assert (
        client.patch(
            f"/api/v1/admin/users/{user_id}",
            json={"rebind": {"sid": new_sid}},
            headers=headers(client),
        ).status_code
        == 200
    )
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        event = (
            session.query(AuditEvent).filter_by(action="rebind_user_ad", resource_id=user_id).one()
        )
        assert json.loads(event.details) == {"old_sid": old_sid, "new_sid": new_sid}
