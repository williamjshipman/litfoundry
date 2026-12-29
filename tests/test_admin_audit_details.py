"""Administrative audit records are complete and never store submitted secrets."""

import json

import pytest
from sqlalchemy import text

from litfoundry.auth.sessions import get_or_create_auth_settings
from litfoundry.catalog import AuditEvent
from tests.test_ad_directory_api import headers

SETTINGS = "/api/v1/admin/auth-settings"
SECRET = "Synthetic-Secret-987"


def _events(db_session, action):
    db_session.expire_all()
    return db_session.query(AuditEvent).filter_by(action=action).all()


@pytest.fixture
def account(client, admin_user_local):
    """Create a local account through the API and return its path."""
    response = client.post(
        "/api/v1/admin/users",
        json={"username": "jane", "password": "InitialPass123"},
        headers=headers(client),
    )
    assert response.status_code == 201
    return f"/api/v1/admin/users/{response.json['id']}"


def test_settings_change_records_old_and_new_values(client, admin_user_local, db_session):
    """Only the settings that changed are listed, with who changed them."""
    current = client.get(SETTINGS).json
    change = {
        "password_policy": {"min_length": 14},
        "access_token_minutes": 20,
        "refresh_token_hours": current["refresh_token_hours"],
        "throttle_policy": {**current["throttle_policy"], "per_ip_max_attempts": 12},
    }
    assert client.put(SETTINGS, json=change, headers=headers(client)).status_code == 200
    (event,) = _events(db_session, "update_auth_settings")
    assert (event.actor_user_id, event.resource_type, event.status) == (
        admin_user_local.id,
        "auth_settings",
        "success",
    )
    revision = current["revision"]
    assert json.loads(event.details) == {
        "min_length": {"old": 8, "new": 14},
        "access_token_minutes": {"old": current["access_token_minutes"], "new": 20},
        "per_ip_max_attempts": {"old": 10, "new": 12},
        "revision": {"old": revision, "new": revision + 1},
    }


def test_rejected_settings_change_is_not_recorded_as_a_change(client, admin_user_local, db_session):
    """Validation failures alter nothing, so they leave no change record."""
    response = client.put(SETTINGS, json={"access_token_minutes": 0}, headers=headers(client))
    assert response.status_code == 400
    assert _events(db_session, "update_auth_settings") == []


def test_unknown_settings_fields_are_not_recorded(client, admin_user_local, db_session):
    """Text sent in unrecognised fields never reaches the audit log."""
    change = {"password": SECRET, "password_policy": {"min_length": 9, "example": SECRET}}
    assert client.put(SETTINGS, json=change, headers=headers(client)).status_code == 200
    (event,) = _events(db_session, "update_auth_settings")
    assert SECRET not in event.details


@pytest.mark.parametrize("stored", ["not json", "[]", '{"min_length": 1}'])
def test_unusable_stored_password_policy_can_still_be_repaired(
    client, admin_user_local, db_session, stored
):
    """Describing the old value must not block replacing it."""
    csrf = headers(client)
    get_or_create_auth_settings(db_session).password_policy_json = stored
    db_session.commit()
    change = {"password_policy": {"min_length": 10}}
    assert client.put(SETTINGS, json=change, headers=csrf).status_code == 200
    (event,) = _events(db_session, "update_auth_settings")
    assert json.loads(event.details)["min_length"] == {"old": None, "new": 10}


def test_user_update_records_only_applied_fields(client, account, db_session):
    """A password sent by mistake is ignored and is not written to the audit log."""
    change = {"active": False, "role": "USER", "password": SECRET}
    assert client.patch(account, json=change, headers=headers(client)).status_code == 200
    (event,) = _events(db_session, "update_user")
    assert json.loads(event.details) == {"active": False, "role": "user"}


def test_database_errors_never_expose_password_hashes(client, admin_user_local, db_session, caplog):
    """A failed insert stays diagnosable without the values it was writing."""
    csrf = headers(client)
    db_session.execute(
        text(
            "CREATE TRIGGER reject_users BEFORE INSERT ON users "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    )
    db_session.commit()
    account = {"username": "jane", "password": SECRET}
    assert client.post("/api/v1/admin/users", json=account, headers=csrf).status_code == 500
    (event,) = _events(db_session, "create_user")
    assert event.status == "failure"
    feed = client.get("/api/v1/admin/audit-events?action=create_user").text
    for exposed in (event.error_message, feed, caplog.text):
        assert "synthetic failure" in exposed
        assert "INSERT INTO users" in exposed
        assert "$argon2" not in exposed
        assert SECRET not in exposed
