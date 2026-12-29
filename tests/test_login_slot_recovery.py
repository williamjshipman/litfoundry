"""Regressions for sign-in slots abandoned by crashes or a locked catalogue."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

import litfoundry.auth.throttling as throttling
from litfoundry.auth import LocalProvider, create_user_with_password
from litfoundry.auth.throttling import LoginThrottler, ThrottlingPolicy
from litfoundry.catalog import DirectoryConfig
from litfoundry.catalog.models import LoginReservation, LoginThrottle
from litfoundry.directory import DirectoryClient
from litfoundry.directory.client import DirectoryEntryNotFoundError
from tests.test_ad_directory_api import CONFIG, PATH, headers

LOGIN = "/api/v1/auth/login"
WINDOW_SECONDS = 15 * 60


@pytest.fixture
def local_user(db_session):
    """Create the local account whose slots are under test."""
    db_session.add(
        create_user_with_password(str(uuid4()), "testuser", "VerySecure123", account_type="local")
    )
    db_session.commit()


def _sign_in(client, password="VerySecure123", **fields):
    return client.post(LOGIN, json={"username": "testuser", "password": password, **fields})


def _advance(monkeypatch, seconds):
    """Move the throttler's clock forward."""

    class Shifted(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=seconds)

    monkeypatch.setattr(throttling, "datetime", Shifted)


def _slot_seconds(app):
    """Return how much longer the only pending slot lasts."""
    with app.config["DB_SESSION_FACTORY"].session_factory() as db:
        expires_at = db.query(LoginReservation).one().expires_at.replace(tzinfo=timezone.utc)
    return (expires_at - datetime.now(timezone.utc)).total_seconds()


def _locked(*args, **kwargs):
    raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))


def test_local_slot_outlives_verification_but_not_the_failure_window(
    app, client, local_user, monkeypatch
):
    """A crash during a local sign-in blocks capacity for minutes, not a day."""
    seen = []
    monkeypatch.setattr(
        LocalProvider, "verify_credentials", lambda *args: seen.append(_slot_seconds(app))
    )
    _sign_in(client)
    assert 60 <= seen[0] <= 5 * 60


def test_directory_slot_outlives_the_slowest_directory_phase(
    app, client, admin_user_local, db_session, monkeypatch
):
    """The slot follows the configured controllers and timeouts."""
    config = {**CONFIG, "connection_timeout_seconds": 40, "read_timeout_seconds": 50}
    assert client.put(PATH, json=config, headers=headers(client)).status_code == 200
    db_session.get(DirectoryConfig, 1).enabled = True
    db_session.commit()
    seen = []

    def search(self, **kwargs):
        seen.append(_slot_seconds(app))
        raise DirectoryEntryNotFoundError("none")

    monkeypatch.setattr(DirectoryClient, "connect_and_search", search)
    _sign_in(client, provider="active_directory")
    # ldap3 probes both controllers twice, opens one, then StartTLS, bind and search.
    slowest = 5 * 40 + 3 * 50
    assert slowest < seen[0] <= slowest + 2 * 60


def test_abandoned_slots_free_capacity_when_they_expire(app, monkeypatch):
    """Retry-After for abandoned slots is the time at which one really frees up."""
    factory = app.config["DB_SESSION_FACTORY"].session_factory
    throttler = LoginThrottler(
        ThrottlingPolicy(10, 15), ThrottlingPolicy(2, 15), reservation_seconds=120
    )
    with factory() as db:
        for slot in ("one", "two"):
            assert not throttler.reserve(db, slot, "192.0.2.1", "user", False)["throttled"]
        blocked = throttler.reserve(db, "three", "192.0.2.1", "user", False)
    assert blocked["throttled"]
    assert 115 <= blocked["retry_after_seconds"] <= 120
    _advance(monkeypatch, blocked["retry_after_seconds"] + 1)
    with factory() as db:
        assert not throttler.reserve(db, "three", "192.0.2.1", "user", False)["throttled"]


def test_retry_after_covers_failures_and_slots_together(app):
    """Expiry of one short slot is not enough while failures fill the allowance."""
    factory = app.config["DB_SESSION_FACTORY"].session_factory
    throttler = LoginThrottler(
        ThrottlingPolicy(10, 15), ThrottlingPolicy(2, 15), reservation_seconds=120
    )
    with factory() as db:
        for slot in ("one", "two"):
            throttler.reserve(db, slot, "192.0.2.1", "user", False)
        throttler.settle(db, "one", False)
        # One failure and one slot: the slot expires first and frees capacity.
        assert throttler.reserve(db, "x", "192.0.2.1", "user", False)["retry_after_seconds"] <= 120
        throttler.settle(db, "two", False)
        # Two failures: nothing frees until the failure window ends.
        retry = throttler.reserve(db, "x", "192.0.2.1", "user", False)["retry_after_seconds"]
    assert WINDOW_SECONDS - 10 <= retry <= WINDOW_SECONDS


def test_retry_after_reports_the_longer_of_ip_and_identifier_blocks(app):
    """Waiting out only the shorter block would lead to another refusal."""
    factory = app.config["DB_SESSION_FACTORY"].session_factory
    throttler = LoginThrottler(ThrottlingPolicy(1, 5), ThrottlingPolicy(1, 15))
    with factory() as db:
        throttler.reserve(db, "one", "192.0.2.1", "user", False)
        throttler.settle(db, "one", False)
        retry = throttler.reserve(db, "two", "192.0.2.1", "user", False)["retry_after_seconds"]
    assert WINDOW_SECONDS - 10 <= retry <= WINDOW_SECONDS


def test_throttled_sign_in_reports_the_rest_of_the_window(client, local_user):
    """A client that waits for Retry-After is not refused again."""
    assert [_sign_in(client, "wrong").status_code for _ in range(5)] == [401] * 5
    response = _sign_in(client)
    assert response.status_code == 429
    assert WINDOW_SECONDS - 30 <= int(response.headers["Retry-After"]) <= WINDOW_SECONDS


def test_slot_cleanup_is_retried_after_a_transient_lock(
    client, local_user, db_session, monkeypatch
):
    """One locked attempt neither leaks the slot nor loses the failure."""
    settle = LoginThrottler.settle
    calls = []

    def flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            _locked()
        return settle(self, *args, **kwargs)

    monkeypatch.setattr(LoginThrottler, "settle", flaky)
    assert _sign_in(client, "wrong").status_code == 401
    assert db_session.query(LoginReservation).count() == 0
    assert db_session.get(LoginThrottle, "id:local:testuser").attempts == 1


def test_persistent_lock_keeps_the_real_response_and_is_logged(
    client, local_user, monkeypatch, caplog
):
    """A cleanup failure must not turn invalid credentials into a server error."""
    monkeypatch.setattr(LoginThrottler, "settle", _locked)
    assert _sign_in(client, "wrong").status_code == 401
    assert "sign-in slot" in caplog.text


def test_correct_password_is_never_recorded_as_a_failure(
    client, local_user, db_session, monkeypatch
):
    """If settling a success keeps failing, the slot is released without a penalty."""
    monkeypatch.setattr(LoginThrottler, "settle", _locked)
    assert _sign_in(client).status_code == 200
    assert db_session.query(LoginReservation).count() == 0
    assert db_session.query(LoginThrottle).count() == 0
