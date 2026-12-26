"""Persisted session-state regressions through production cookie endpoints."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask_jwt_extended import create_access_token
from playwright.sync_api import expect

from litfoundry.auth import create_user_with_password
from litfoundry.catalog import AuditEvent, AuthSettings, DirectoryConfig, RefreshToken, User
from tests.browser_fixtures import (
    browser_chromium as browser_chromium,
)
from tests.browser_fixtures import (
    browser_page as browser_page,
)
from tests.browser_fixtures import (
    browser_url as browser_url,
)
from tests.test_auth_refresh import post_refresh, refresh_cookie, replay_client


def _login(client, username, password):
    response = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.json


def _csrf(client):
    return {
        "Origin": "http://localhost",
        "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
    }


def _assert_auth_error(response, status=401, code="UNAUTHENTICATED"):
    assert response.status_code == status, response.json
    assert response.json["code"] == code
    assert response.json["request_id"] == response.headers["X-Request-ID"]
    assert "logs" not in response.json and "checks" not in response.json


@pytest.mark.parametrize("change", ["disabled", "session_version", "settings_revision", "family"])
def test_all_protected_route_families_revalidate_on_next_request(
    app, client, admin_user_local, change
):
    """A signed JWT alone cannot continue accessing any protected route."""
    for path in (
        "/api/v1/auth/me",
        "/api/v1/admin/logs",
        "/api/v1/admin/users",
        "/api/v1/jobs",
        "/api/v1/projects",
        "/api/v1/health/ready",
    ):
        assert client.get(path).status_code == 200, path

    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        user = session.get(User, admin_user_local.id)
        if change == "disabled":
            user.active = False
        elif change == "session_version":
            user.session_version += 1
        elif change == "settings_revision":
            session.get(AuthSettings, 1).revision += 1
        else:
            session.query(RefreshToken).filter_by(user_id=user.id).update(
                {"revoked_at": datetime.now(timezone.utc)}
            )

    for path in (
        "/api/v1/auth/me",
        "/api/v1/admin/logs",
        "/api/v1/admin/users",
        "/api/v1/jobs",
        "/api/v1/projects",
        "/api/v1/projects/missing",
        "/api/v1/health/ready",
    ):
        _assert_auth_error(client.get(path))
    # No mutation occurs through stale authorization.
    _assert_auth_error(client.post("/api/v1/jobs/missing/cancel", headers=_csrf(client)))
    assert client.get("/api/v1/health/live").status_code == 200
    assert client.get("/api/v1/auth/methods").status_code == 200


def test_disable_and_reenable_does_not_revive_old_sessions(app, client, admin_user_local):
    """Administrative account disabling irreversibly ends existing session families."""
    user_id = str(uuid4())
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        session.add(create_user_with_password(user_id, "regular", "RegularPass123"))
    regular = app.test_client()
    _login(regular, "regular", "RegularPass123")
    old, csrf = refresh_cookie(regular)
    assert regular.get("/api/v1/jobs").status_code == 200
    for active in (False, True):
        response = client.patch(
            f"/api/v1/admin/users/{user_id}", headers=_csrf(client), json={"active": active}
        )
        assert response.status_code == 200, response.json
        _assert_auth_error(regular.get("/api/v1/jobs"))
    assert post_refresh(replay_client(app, old), csrf).status_code == 401
    _login(regular, "regular", "RegularPass123")
    assert regular.get("/api/v1/jobs").status_code == 200


def test_signed_but_untracked_token_cannot_authenticate(app, client, admin_user_local):
    """A valid signature alone cannot establish a tracked session."""
    with app.app_context():
        token = create_access_token(identity=admin_user_local.id)
    client.set_cookie("access_token_cookie", token)
    _assert_auth_error(client.get("/api/v1/admin/logs"))
    _assert_auth_error(client.get("/api/v1/jobs"))


def test_admin_logs_never_disclosed_to_regular_user(app, client):
    """Anonymous and non-admin callers cannot read operational logs."""
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        session.add(create_user_with_password(str(uuid4()), "regular", "RegularPass123"))
    _assert_auth_error(client.get("/api/v1/admin/logs"))
    _login(client, "regular", "RegularPass123")
    _assert_auth_error(client.get("/api/v1/admin/logs"), 403, "FORBIDDEN")


def test_revoked_refresh_family_invalidates_access_not_other_session(app, client, admin_user_local):
    """Replay revokes access immediately without affecting other sessions."""
    original, csrf = refresh_cookie(client)
    second = app.test_client()
    _login(second, "admin", "AdminPass123")
    assert post_refresh(client, csrf).status_code == 200
    assert client.get("/api/v1/jobs").status_code == 200
    assert post_refresh(replay_client(app, original), csrf).status_code == 401
    _assert_auth_error(client.get("/api/v1/jobs"))
    assert second.get("/api/v1/jobs").status_code == 200


def test_forced_password_change_and_logout_are_only_allowed_actions(app, client):
    """Forced password changes gate protected routes and revoke other sessions."""
    user_id = str(uuid4())
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        user = create_user_with_password(user_id, "temporary", "TemporaryPass123")
        user.must_change_password = True
        session.add(user)
    _login(client, "temporary", "TemporaryPass123")
    other = app.test_client()
    _login(other, "temporary", "TemporaryPass123")

    assert client.get("/api/v1/auth/me").json["must_change_password"]
    for path in ("/api/v1/projects", "/api/v1/jobs", "/api/v1/admin/logs"):
        denied = client.get(path)
        _assert_auth_error(denied, 403, "FORBIDDEN")
        assert denied.json["details"]["detail"] == "PASSWORD_CHANGE_REQUIRED"

    previous, previous_csrf = refresh_cookie(client)
    assert post_refresh(client, previous_csrf).status_code == 403
    data = {"current_password": "TemporaryPass123", "new_password": "NewPassword123"}
    _assert_auth_error(client.put("/api/v1/auth/password", json=data), 403, "FORBIDDEN")
    bad_current = {**data, "current_password": "incorrect"}
    _assert_auth_error(
        client.put("/api/v1/auth/password", headers=_csrf(client), json=bad_current),
        403,
        "FORBIDDEN",
    )
    assert client.put("/api/v1/auth/password", headers=_csrf(client), json=data).status_code == 200
    assert not client.get("/api/v1/auth/me").json["must_change_password"]
    assert client.get("/api/v1/projects").status_code == 200
    _assert_auth_error(other.get("/api/v1/jobs"))
    assert post_refresh(replay_client(app, previous), previous_csrf).status_code == 401

    access = client.get_cookie("access_token_cookie").value
    refresh, csrf = refresh_cookie(client)
    assert client.post("/api/v1/auth/logout", headers=_csrf(client)).status_code == 200
    assert client.get_cookie("access_token_cookie") is None
    assert client.get_cookie("refresh_token_cookie", path="/api/v1/auth/refresh") is None
    assert post_refresh(replay_client(app, refresh), csrf).status_code == 401
    client.set_cookie("access_token_cookie", access)
    _assert_auth_error(client.get("/api/v1/auth/me"))


@pytest.mark.parametrize("change", ["disabled", "revision", "outage"])
def test_ad_access_revalidates_directory_state_and_grace(app, client, change):
    """AD configuration and outage state revalidate on protected requests."""
    user_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        user = create_user_with_password(user_id, "directoryuser", "Synthetic123")
        user.account_type = "active_directory"
        user.password_hash = None
        session.add(user)
        session.add(
            DirectoryConfig(
                id=1,
                domain_name="example.invalid",
                domain_controllers_json="[]",
                base_dn="dc=example,dc=invalid",
                tls_mode="ldaps",
                enabled=True,
                directory_revision=1,
                grace_period_minutes=30,
                created_at=now,
                updated_at=now,
            )
        )

    def verified(_provider, _identifier, _password, session):
        return session.get(User, user_id)

    with patch("litfoundry.auth.ActiveDirectoryProvider.verify_credentials", verified):
        response = client.post(
            "/api/v1/auth/login",
            json={
                "username": "directoryuser",
                "password": "synthetic",
                "provider": "active_directory",
            },
        )
        assert response.status_code == 200
    assert client.get("/api/v1/projects").status_code == 200
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        config = session.get(DirectoryConfig, 1)
        if change == "disabled":
            config.enabled = False
        elif change == "revision":
            config.directory_revision += 1
        else:
            config.last_directory_success_at = now - timedelta(hours=1)
    if change == "outage":
        assert client.get("/api/v1/projects").status_code == 200
    else:
        _assert_auth_error(client.get("/api/v1/projects"))
    _assert_auth_error(
        client.post("/api/v1/projects", json={"title": "Forbidden"}, headers=_csrf(client))
    )
    _, csrf = refresh_cookie(client)
    assert post_refresh(client, csrf).status_code == 401


def test_browser_forced_password_change_completes_with_real_csrf(app, browser_page, browser_url):
    """Sign in and change a temporary password in the actual shipped UI."""
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        user = create_user_with_password(str(uuid4()), "temporary", "TemporaryPass123")
        user.must_change_password = True
        session.add(user)

    page = browser_page
    page.goto(browser_url + "/sign-in")
    page.get_by_placeholder("username", exact=True).fill("temporary")
    page.locator("input[type=password]").fill("TemporaryPass123")
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page).to_have_url(browser_url + "/password-change")
    expect(page.get_by_role("heading", name="Change Your Password")).to_be_visible()
    page.get_by_label("Current Password").fill("TemporaryPass123")
    page.get_by_label("New Password", exact=True).fill("NewPassword123")
    page.get_by_label("Confirm Password").fill("NewPassword123")
    with page.expect_response(lambda r: r.url.endswith("/api/v1/auth/password")) as changed:
        page.get_by_role("button", name="Change Password").click()
    assert changed.value.ok
    assert changed.value.request.headers["x-csrf-token"]
    expect(page).to_have_url(browser_url + "/")
    expect(page.get_by_text("No projects found", exact=True)).to_be_visible()
    response = page.request.get(browser_url + "/api/v1/auth/me")
    assert response.ok and not response.json()["must_change_password"]


def test_admin_password_change_is_audited_without_secrets(app, client, admin_user_local):
    """The new admin password route writes a correlated audit event atomically."""
    response = client.put(
        "/api/v1/auth/password",
        json={"current_password": "AdminPass123", "new_password": "NewAdminPass123"},
        headers={**_csrf(client), "X-Request-ID": "untrusted"},
    )
    assert response.status_code == 200, response.json
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        event = session.query(AuditEvent).filter_by(action="change_password").one()
        assert event.actor_user_id == admin_user_local.id
        assert event.resource_id == admin_user_local.id
        assert event.request_id == response.headers["X-Request-ID"]
        assert event.request_id != "untrusted"
        assert "AdminPass123" not in event.details and "NewAdminPass123" not in event.details
