"""Every processed sign-in attempt is recorded in the system audit log."""

import json
from uuid import uuid4

import pytest

from litfoundry.auth import LocalProvider, create_user_with_password
from litfoundry.catalog import AuditEvent, User
from litfoundry.directory import DirectoryClient
from tests.test_ad_directory_api import CONFIG, PATH, SID, headers, ldap  # noqa: F401
from tests.test_directory_unavailable import directory_outage  # noqa: F401

LOGIN = "/api/v1/auth/login"
SECRET = "Synthetic-Secret-987"


@pytest.fixture
def local_user(db_session):
    """Create a local account with a recognisable password."""
    user = create_user_with_password(str(uuid4()), "testuser", SECRET, account_type="local")
    db_session.add(user)
    db_session.commit()
    return user.id


def _sign_in(client, username="testuser", password=SECRET, provider="local"):
    return client.post(
        LOGIN, json={"username": username, "password": password, "provider": provider}
    )


def _events(db_session):
    db_session.expire_all()
    return (
        db_session.query(AuditEvent)
        .filter_by(action="sign_in")
        .order_by(AuditEvent.created_at)
        .all()
    )


def _only_failure(db_session, response, outcome, identifier="testuser", provider="local"):
    """Assert exactly one failed attempt was recorded, without naming an actor."""
    event = _events(db_session)[-1]
    assert (event.status, event.actor_user_id, event.resource_id) == ("failure", None, None)
    assert event.ip_address == "127.0.0.1"
    assert event.request_id == response.json["request_id"]
    assert json.loads(event.details) == {
        "provider": provider,
        "identifier": identifier,
        "outcome": outcome,
    }


def test_successful_sign_in_is_audited(client, local_user, db_session):
    """A success names the account that signed in."""
    assert _sign_in(client, username="TestUser").status_code == 200
    (event,) = _events(db_session)
    assert (event.status, event.actor_user_id, event.resource_id) == (
        "success",
        local_user,
        local_user,
    )
    assert event.ip_address == "127.0.0.1"
    assert event.request_id
    assert json.loads(event.details) == {
        "provider": "local",
        "identifier": "TestUser",
        "outcome": "SUCCESS",
    }


@pytest.mark.parametrize("username", ["testuser", "nobody"])
def test_invalid_credentials_are_audited(client, local_user, db_session, username):
    """Wrong passwords and unknown usernames are both recorded as submitted."""
    response = _sign_in(client, username=username, password="wrong")
    assert response.status_code == 401
    assert len(_events(db_session)) == 1
    _only_failure(db_session, response, "UNAUTHENTICATED", identifier=username)


def test_throttled_attempt_is_audited(client, local_user, db_session):
    """Refused attempts stay visible after the limit is reached."""
    for _ in range(5):
        _sign_in(client, password="wrong")
    response = _sign_in(client)
    assert response.status_code == 429
    assert len(_events(db_session)) == 6
    _only_failure(db_session, response, "AUTH_THROTTLED")


def test_disabled_provider_is_audited(client, db_session):
    """A directory attempt while AD is off is still a failed sign-in."""
    response = _sign_in(client, username="EXAMPLE\\jane", provider="active_directory")
    assert response.status_code == 403
    _only_failure(
        db_session, response, "AUTH_PROVIDER_DISABLED", "EXAMPLE\\jane", "active_directory"
    )


def test_directory_outage_is_audited(client, directory_outage, db_session):  # noqa: F811
    """An outage is recorded as such rather than as bad credentials."""
    response = _sign_in(client, username="jane", provider="active_directory")
    assert response.status_code == 503
    _only_failure(db_session, response, "DIRECTORY_UNAVAILABLE", "jane", "active_directory")


def test_unexpected_error_is_audited(client, local_user, db_session, monkeypatch):
    """A server fault during sign-in leaves a record too."""

    def explode(*args):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(LocalProvider, "verify_credentials", explode)
    response = _sign_in(client)
    assert response.status_code == 500
    _only_failure(db_session, response, "INTERNAL_ERROR")


def test_directory_sign_ins_are_audited(
    client,
    admin_user_local,
    ldap,  # noqa: F811
    db_session,
    monkeypatch,
):
    """Directory successes and wrong passwords record the provider."""
    csrf = headers(client)
    assert client.put(PATH, json=CONFIG, headers=csrf).status_code == 200
    assert client.post(PATH + "/test", headers=csrf).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=csrf).status_code == 200
    account = {
        "account_type": "active_directory",
        "sid": SID,
        "samaccountname": "jane",
        "upn": "jane@example.test",
    }
    assert client.post("/api/v1/admin/users", json=account, headers=csrf).status_code == 201
    browser = client.application.test_client()
    assert _sign_in(browser, "EXAMPLE\\jane", provider="active_directory").status_code == 200
    event = _events(db_session)[-1]
    jane = db_session.query(User).filter_by(account_type="active_directory").one()
    assert (event.status, event.actor_user_id) == ("success", jane.id)
    assert json.loads(event.details)["provider"] == "active_directory"

    monkeypatch.setattr(DirectoryClient, "bind_as_user", lambda self, dn, password: False)
    response = _sign_in(browser, "jane", provider="active_directory")
    assert response.status_code == 401
    _only_failure(db_session, response, "UNAUTHENTICATED", "jane", "active_directory")


def test_passwords_never_reach_the_audit_log(client, local_user, db_session):
    """Neither accepted nor rejected passwords are stored."""
    _sign_in(client)
    _sign_in(client, password=SECRET + "-wrong")
    events = _events(db_session)
    assert len(events) == 2
    assert all(SECRET not in f"{event.details}{event.error_message}" for event in events)


def test_oversized_identifier_is_truncated(client, db_session):
    """An anonymous caller cannot store an arbitrarily large record."""
    _sign_in(client, username="x" * 100_000)
    assert json.loads(_events(db_session)[-1].details)["identifier"] == "x" * 256


def test_failed_audit_write_is_logged_without_changing_the_response(
    client, local_user, monkeypatch, caplog
):
    """Losing the record is reported, not hidden, and does not mask the outcome."""
    import litfoundry.api.auth as auth

    def broken(**kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(auth, "AuditEvent", broken)
    assert _sign_in(client, password="wrong").status_code == 401
    assert "sign-in audit" in caplog.text


def test_administrator_can_filter_sign_ins_in_the_audit_feed(client, admin_user_local):
    """The existing feed exposes the new records, including the admin's own sign-in."""
    _sign_in(client.application.test_client(), "nobody", "wrong")
    feed = client.get("/api/v1/admin/audit-events?action=sign_in").json
    assert [event["status"] for event in feed["events"]] == ["failure", "success"]
    assert feed["events"][1]["actor_user_id"] == admin_user_local.id
