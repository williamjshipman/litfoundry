"""Outage regressions using the real ldap3 server pool against loopback sockets."""

import socket
from datetime import datetime, timedelta, timezone
from threading import Event, Thread

import pytest

from litfoundry.catalog import DirectoryConfig
from litfoundry.catalog.models import LoginReservation, LoginThrottle
from litfoundry.directory import DirectoryClient, DirectoryConnectionError
from tests.test_ad_directory_api import CONFIG, PATH, headers

# Below ldap3's default ten-second pause between passes over the server pool.
DEADLINE_SECONDS = 8


def _closed_controller():
    """Return a loopback controller address on which nothing is listening."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"ldaps://127.0.0.1:{probe.getsockname()[1]}"


def _client(controllers):
    return DirectoryClient(
        controllers, "DC=example,DC=test", "ldaps", connection_timeout=1, read_timeout=1
    )


def _run_bounded(operation):
    """Run in a daemon thread so an endless retry fails the test, not the suite."""
    raised = []

    def target():
        try:
            operation()
        except Exception as exc:
            raised.append(exc)

    thread = Thread(target=target, daemon=True)
    thread.start()
    thread.join(DEADLINE_SECONDS)
    assert not thread.is_alive(), f"Directory call still running after {DEADLINE_SECONDS}s"
    return raised


@pytest.mark.parametrize(
    "operation",
    [
        lambda client: client.connect_and_search("CN=svc", "synthetic", "(cn=jane)"),
        lambda client: client.bind_as_user("CN=jane", "synthetic"),
    ],
    ids=["search", "user-bind"],
)
def test_unreachable_controllers_fail_after_one_pass(operation):
    """An outage raises a connection error instead of retrying forever."""
    client = _client([_closed_controller(), _closed_controller()])
    raised = _run_bounded(lambda: operation(client))
    assert [type(exc) for exc in raised] == [DirectoryConnectionError]


def test_first_controller_down_falls_back_to_second():
    """One pass over the pool still tries every configured controller."""
    contacted = Event()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(DEADLINE_SECONDS)

        def accept():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            contacted.set()
            connection.close()

        Thread(target=accept, daemon=True).start()
        client = _client([_closed_controller(), f"ldaps://127.0.0.1:{listener.getsockname()[1]}"])
        _run_bounded(lambda: client.connect_and_search("CN=svc", "synthetic", "(cn=jane)"))
        assert contacted.is_set()


@pytest.fixture
def directory_outage(client, admin_user_local, db_session):
    """Enable AD with every configured controller unreachable."""
    config = {
        **CONFIG,
        "domain_controllers": [_closed_controller()],
        "connection_timeout_seconds": 1,
        "read_timeout_seconds": 1,
    }
    assert client.put(PATH, json=config, headers=headers(client)).status_code == 200
    db_session.get(DirectoryConfig, 1).enabled = True
    db_session.commit()


def _sign_in(client, username, password, provider):
    responses = []
    raised = _run_bounded(
        lambda: responses.append(
            client.post(
                "/api/v1/auth/login",
                json={"username": username, "password": password, "provider": provider},
            )
        )
    )
    assert raised == []
    return responses[0]


def test_outage_returns_directory_unavailable(client, directory_outage):
    """The specified 503 replaces a misleading invalid-credentials response."""
    response = _sign_in(client, "jane", "synthetic", "active_directory")
    assert response.status_code == 503
    assert response.json["code"] == "DIRECTORY_UNAVAILABLE"
    assert "jane" not in response.text


def test_outage_does_not_consume_sign_in_allowance(client, directory_outage, db_session):
    """More tries than the AD limit neither throttle nor erase earlier failures."""
    now = datetime.now(timezone.utc)
    db_session.add(
        LoginThrottle(
            key="id:ad:name:jane",
            attempts=1,
            last_attempt_at=now,
            expires_at=now + timedelta(minutes=15),
        )
    )
    db_session.commit()
    codes = [
        _sign_in(client, "jane", "synthetic", "active_directory").status_code for _ in range(4)
    ]
    assert codes == [503] * 4
    db_session.expire_all()
    assert db_session.query(LoginReservation).count() == 0
    assert {row.key: row.attempts for row in db_session.query(LoginThrottle)} == {
        "id:ad:name:jane": 1
    }


def test_admin_signs_in_locally_during_outage(client, directory_outage):
    """Local sign-in is independent of the directory."""
    _sign_in(client, "jane", "synthetic", "active_directory")
    assert _sign_in(client, "admin", "AdminPass123", "local").status_code == 200
