"""Concurrency regressions through actual login routes and temporary catalogues."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from time import monotonic, sleep
from uuid import uuid4

from litfoundry.auth import LocalProvider, create_user_with_password
from litfoundry.catalog.models import LoginReservation, LoginThrottle
from litfoundry.directory import DirectoryClient
from tests.test_ad_directory_api import BINARY_SID, CONFIG, SID


def _burst(app, monkeypatch, target, method, usernames, provider, limit, same_ip=False):
    released = Event()
    lock = Lock()
    calls = []

    def reject(*args, **kwargs):
        with lock:
            calls.append(1)
        released.wait(20)
        return False if provider == "active_directory" else None

    monkeypatch.setattr(target, method, reject)

    def request_one(index):
        client = app.test_client()
        client.environ_base["REMOTE_ADDR"] = "192.0.2.1" if same_ip else f"192.0.2.{index + 1}"
        return client.post(
            "/api/v1/auth/login",
            json={
                "username": usernames[index % len(usernames)],
                "password": "wrong-password",
                "provider": provider,
            },
        )

    count = 12
    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(request_one, i) for i in range(count)]
        try:
            deadline = monotonic() + 15
            while sum(f.done() for f in futures) < count - limit and monotonic() < deadline:
                sleep(0.02)
            assert sum(f.done() for f in futures) == count - limit
        finally:
            released.set()
        responses = [f.result(timeout=20) for f in futures]
    assert len(calls) == limit
    assert Counter(r.status_code for r in responses) == {401: limit, 429: count - limit}
    assert all(int(r.headers["Retry-After"]) > 0 for r in responses if r.status_code == 429)
    with app.config["DB_SESSION_FACTORY"].session_factory() as db:
        assert db.query(LoginReservation).count() == 0


def test_concurrent_local_identifier_limit(app, db_session, monkeypatch):
    """Distinct IPs cannot bypass one identifier's pending and completed capacity."""
    db_session.add(
        create_user_with_password(str(uuid4()), "testuser", "VerySecure123", account_type="local")
    )
    db_session.commit()
    _burst(app, monkeypatch, LocalProvider, "verify_credentials", ["testuser"], "local", 5)


def test_concurrent_ad_sid_alias_limit(app, client, admin_user_local, monkeypatch):
    """Actual AD route shares capacity even when a stale alias resolves to the SID."""

    def search(self, **kwargs):
        return {
            "dn": "CN=Jane,DC=example,DC=test",
            "attributes": {
                "sAMAccountName": "jane",
                "userPrincipalName": "jane@example.test",
                "displayName": "Jane",
                "objectSid": BINARY_SID,
                "userAccountControl": 0,
            },
        }

    monkeypatch.setattr(DirectoryClient, "connect_and_search", search)
    csrf = {
        "Origin": "http://localhost",
        "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
    }
    path = "/api/v1/admin/ad-directory"
    assert client.put(path, json=CONFIG, headers=csrf).status_code == 200
    assert client.post(path + "/test", headers=csrf).status_code == 200
    assert client.put(path, json={"enabled": True}, headers=csrf).status_code == 200
    assert (
        client.post(
            "/api/v1/admin/users",
            json={
                "account_type": "active_directory",
                "sid": SID,
                "samaccountname": "jane",
                "upn": "jane@example.test",
            },
            headers=csrf,
        ).status_code
        == 201
    )
    _burst(
        app,
        monkeypatch,
        DirectoryClient,
        "bind_as_user",
        ["jane", "EXAMPLE\\jane", "jane@example.test", "renamed@example.test"],
        "active_directory",
        3,
    )


def test_success_releases_only_own_reservation(app):
    """A concurrent success does not erase other in-flight or shared IP failures."""
    from datetime import datetime, timedelta, timezone

    from litfoundry.auth.throttling import LoginThrottler, ThrottlingPolicy

    factory = app.config["DB_SESSION_FACTORY"].session_factory
    throttle = LoginThrottler(ThrottlingPolicy(5, 15), ThrottlingPolicy(2, 15))
    with factory() as db:
        assert not throttle.reserve(db, "failed", "192.0.2.1", "other", False)["throttled"]
        assert throttle.settle(db, "failed", False)
    with factory() as db:
        assert not throttle.reserve(db, "one", "192.0.2.1", "user", False)["throttled"]
        assert not throttle.reserve(db, "two", "192.0.2.1", "user", False)["throttled"]
        assert throttle.reserve(db, "three", "192.0.2.1", "user", False)["throttled"]
        assert throttle.settle(db, "one", True)
        assert db.query(LoginReservation).count() == 1
        assert db.get(LoginThrottle, "ip:192.0.2.1").attempts == 1
        assert throttle.settle(db, "two", False)
        assert db.get(LoginThrottle, "id:local:user").attempts == 1
        assert db.get(LoginThrottle, "ip:192.0.2.1").attempts == 2
        # An orphaned lease conservatively counts until expiry, then recovery
        # releases capacity. It is never settled again.
        assert not throttle.reserve(db, "old", "192.0.2.1", "user", False)["throttled"]
        db.get(LoginReservation, "old").expires_at = datetime.now(timezone.utc) - timedelta(
            seconds=1
        )
        db.commit()
        assert not throttle.reserve(db, "new", "192.0.2.1", "user", False)["throttled"]
        assert not throttle.settle(db, "old", True)
        assert throttle.settle(db, "new", True)


def test_concurrent_shared_ip_limit(app, admin_user_local, monkeypatch):
    """The shared IP limit includes admin even though admin has no identifier cap."""
    _burst(
        app,
        monkeypatch,
        LocalProvider,
        "verify_credentials",
        ["admin", "user1", "user2", "user3"],
        "local",
        10,
        same_ip=True,
    )


def test_login_reservation_migration_preserves_failures(tmp_path):
    """Upgrade from revision 008 without losing prior throttle counters."""
    import sqlite3

    from litfoundry.catalog import run_alembic_upgrade

    catalogue = tmp_path / "catalog.sqlite"
    run_alembic_upgrade(catalogue, "008_catalogue_writer_scope")
    db = sqlite3.connect(catalogue)
    try:
        db.execute(
            "INSERT INTO login_throttle (key, attempts, last_attempt_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            ("id:local:alice", 4, "2026-12-28 00:00:00", "2026-12-28 00:15:00"),
        )
        db.commit()
    finally:
        db.close()
    run_alembic_upgrade(catalogue)
    db = sqlite3.connect(catalogue)
    try:
        assert db.execute("SELECT key, attempts FROM login_throttle").fetchall() == [
            ("id:local:alice", 4)
        ]
        assert db.execute("SELECT COUNT(*) FROM login_reservations").fetchone() == (0,)
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "009_login_reservations",
        )
    finally:
        db.close()
