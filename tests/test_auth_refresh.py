"""End-to-end cookie refresh and persisted token-family regressions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask_jwt_extended import create_refresh_token, decode_token, get_csrf_token

from litfoundry.catalog import AuthSettings, DirectoryConfig, RefreshToken, User

PATH = "/api/v1/auth/refresh"


def refresh_cookie(client):
    """Return the scoped refresh cookie and its double-submit CSRF value."""
    token = client.get_cookie("refresh_token_cookie", path=PATH)
    csrf = client.get_cookie("csrf_refresh_token")
    assert token is not None and csrf is not None
    return token.value, csrf.value


def post_refresh(client, csrf):
    """Perform the actual cookie-based refresh request."""
    return client.post(PATH, headers={"X-CSRF-TOKEN": csrf, "Origin": "http://localhost"})


def decode(app, token):
    """Decode a synthetic test session's token with the test app's signing key."""
    with app.app_context():
        return decode_token(token)


def replay_client(app, token):
    """Make an isolated test browser holding a previously issued refresh cookie."""
    client = app.test_client()
    client.set_cookie("refresh_token_cookie", token, path=PATH)
    return client


def test_login_tracks_token_family_and_refresh_rotates_cookies(app, client, admin_user_local):
    """The normal login endpoint issues a tracked refresh cookie; refresh renews both."""
    before, csrf = refresh_cookie(client)
    old = decode(app, before)
    assert old["sub"] == admin_user_local.id
    assert old["provider"] == "local"
    assert "sv" in old and "ar" in old and "family_id" in old
    assert client.get_cookie("refresh_token_cookie", path=PATH).http_only
    assert client.get_cookie("refresh_token_cookie", path=PATH).same_site == "Lax"
    assert client.get_cookie("refresh_token_cookie") is None
    assert client.get_cookie("csrf_refresh_token").http_only is False
    factory = app.config["DB_SESSION_FACTORY"].session_factory
    with factory() as session:
        token = session.get(RefreshToken, old["jti"])
        assert token.user_id == old["sub"] and token.family_id == old["family_id"]
        assert token.revoked_at is None
    access_before = client.get_cookie("access_token_cookie").value
    response = post_refresh(client, csrf)
    assert response.status_code == 200
    assert response.get_json() == {"success": True}
    assert "no-store" in response.headers["Cache-Control"]
    after, new_csrf = refresh_cookie(client)
    new = decode(app, after)
    assert new["family_id"] == old["family_id"]
    assert new["jti"] != old["jti"] and new_csrf != csrf
    assert client.get_cookie("access_token_cookie").value != access_before
    assert client.get("/api/v1/auth/me").status_code == 200
    with factory() as session:
        old_row = session.get(RefreshToken, old["jti"])
        assert old_row.revoked_at is not None and old_row.replaced_by == new["jti"]
        assert session.get(RefreshToken, new["jti"]).revoked_at is None


def test_refresh_uses_configured_token_lifetimes(app, admin_user_local):
    """Sign-in and rotation both use the administrator-configured lifetimes."""
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        settings = session.get(AuthSettings, 1)
        settings.access_token_minutes = 3
        settings.refresh_token_hours = 10
        settings.revision += 1
    client = app.test_client()
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "AdminPass123"}
    )
    assert response.status_code == 200
    for iteration in range(2):
        token, csrf = refresh_cookie(client)
        refresh_claims = decode(app, token)
        access_claims = decode(app, client.get_cookie("access_token_cookie").value)
        assert refresh_claims["exp"] - refresh_claims["iat"] == 10 * 3600
        assert access_claims["exp"] - access_claims["iat"] == 3 * 60
        if iteration == 0:
            assert post_refresh(client, csrf).status_code == 200


@pytest.mark.parametrize("header", [None, "wrong-token"])
def test_refresh_csrf_required(app, client, admin_user_local, header):
    """A valid refresh cookie without its matching CSRF header cannot rotate."""
    old, csrf = refresh_cookie(client)
    response = client.post(PATH, headers={} if header is None else {"X-CSRF-TOKEN": header})
    assert response.status_code == 403
    assert response.json["code"] == "FORBIDDEN"
    assert refresh_cookie(client)[0] == old
    assert post_refresh(client, csrf).status_code == 200


def test_refresh_replay_revokes_family_but_not_another_session(app, client, admin_user_local):
    """Reuse is detected even though the rotated token is already marked revoked."""
    old, csrf = refresh_cookie(client)
    family = decode(app, old)["family_id"]
    second = app.test_client()
    login = second.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "AdminPass123"}
    )
    assert login.status_code == 200
    other, other_csrf = refresh_cookie(second)
    assert decode(app, other)["family_id"] != family
    assert post_refresh(client, csrf).status_code == 200
    _, replacement_csrf = refresh_cookie(client)

    response = post_refresh(replay_client(app, old), csrf)
    assert response.status_code == 401
    assert response.json["code"] == "UNAUTHENTICATED"
    assert post_refresh(client, replacement_csrf).status_code == 401
    assert post_refresh(second, other_csrf).status_code == 200
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        tokens = session.query(RefreshToken).filter_by(family_id=family).all()
        assert len(tokens) == 2 and all(token.revoked_at is not None for token in tokens)


@pytest.mark.parametrize("change", ["disabled", "session_version", "settings_revision", "expired"])
def test_stale_sessions_cannot_be_renewed(app, client, admin_user_local, change):
    """Account, policy and persisted expiry changes block rotation."""
    token, csrf = refresh_cookie(client)
    jti = decode(app, token)["jti"]
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        if change == "disabled":
            session.get(User, admin_user_local.id).active = False
        elif change == "session_version":
            session.get(User, admin_user_local.id).session_version += 1
        elif change == "settings_revision":
            session.get(AuthSettings, 1).revision += 1
        else:
            session.get(RefreshToken, jti).expires_at = datetime.now(timezone.utc) - timedelta(
                seconds=1
            )
    response = post_refresh(client, csrf)
    assert response.status_code == 401
    assert response.json["code"] == "UNAUTHENTICATED"
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        assert (
            session.query(RefreshToken).filter_by(family_id=decode(app, token)["family_id"]).count()
            == 1
        )


def test_refresh_rejects_expired_jwt_and_access_token(app, client, admin_user_local):
    """JWT expiry and token type are checked before rotation."""
    old, csrf = refresh_cookie(client)
    claims = decode(app, old)
    with app.app_context():
        expired = create_refresh_token(
            identity=claims["sub"],
            expires_delta=timedelta(seconds=-1),
            additional_claims={k: claims[k] for k in ("jti", "family_id", "sv", "ar", "provider")},
        )
        expired_csrf = decode_token(expired, allow_expired=True)["csrf"]
    response = post_refresh(replay_client(app, expired), expired_csrf)
    assert response.status_code == 401
    access = client.get_cookie("access_token_cookie").value
    with app.app_context():
        access_csrf = get_csrf_token(access)
    assert post_refresh(replay_client(app, access), access_csrf).status_code == 401
    assert post_refresh(client, csrf).status_code == 200


def test_refresh_concurrent_reuse_is_serialized(app, client, admin_user_local):
    """Only one simultaneous consumer can rotate; the replay revokes the family."""
    token, csrf = refresh_cookie(client)
    family = decode(app, token)["family_id"]
    barrier = Barrier(2)

    def attempt():
        browser = replay_client(app, token)
        barrier.wait(timeout=5)
        return post_refresh(browser, csrf).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = [workers.submit(attempt) for _ in range(2)]
        assert sorted(f.result(timeout=15) for f in outcomes) == [200, 401]
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        rows = session.query(RefreshToken).filter_by(family_id=family).all()
        assert len(rows) == 2 and all(row.revoked_at is not None for row in rows)


@pytest.mark.parametrize("change", ["directory_revision", "disabled", "outage"])
def test_directory_refresh_revalidates_provider_and_configuration(app, admin_user_local, change):
    """Use a simulated successful directory bind, then reject stale AD renewal."""
    now = datetime.now(timezone.utc)
    user_id = str(uuid4())
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        session.add(
            User(
                id=user_id,
                account_type="active_directory",
                username="directory-user",
                username_normalized="directory-user",
                password_hash=None,
                must_change_password=False,
                role="user",
                active=True,
                session_version=0,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            DirectoryConfig(
                id=1,
                domain_name="example.invalid",
                domain_controllers_json="[]",
                base_dn="dc=example,dc=invalid",
                tls_mode="ldaps",
                enabled=True,
                directory_revision=1,
                created_at=now,
                updated_at=now,
            )
        )

    def verified(_provider, _identifier, _password, session):
        return session.get(User, user_id)

    client = app.test_client()
    with patch("litfoundry.auth.ActiveDirectoryProvider.verify_credentials", verified):
        response = client.post(
            "/api/v1/auth/login",
            json={
                "username": "directory-user",
                "password": "synthetic",
                "provider": "active_directory",
            },
        )
        assert response.status_code == 200
    token, csrf = refresh_cookie(client)
    claims = decode(app, token)
    assert claims["directory_revision"] == 1 and claims["provider"] == "active_directory"
    assert post_refresh(client, csrf).status_code == 200
    _, csrf = refresh_cookie(client)
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        config = session.get(DirectoryConfig, 1)
        if change == "directory_revision":
            config.directory_revision += 1
        elif change == "disabled":
            config.enabled = False
        else:
            config.last_directory_success_at = now - timedelta(hours=3)
    assert post_refresh(client, csrf).status_code == 401
