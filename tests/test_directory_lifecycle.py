"""Directory sign-in, provisioning and scheduled revalidation against ldap3's mock server."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ldap3 import (
    MOCK_SYNC,
    NONE,
    Connection,
    Server,
    get_config_parameter,
    set_config_parameter,
)
from ldap3.core.exceptions import LDAPSocketOpenError

import litfoundry.directory.client as directory_client
from litfoundry.catalog import (
    AuditEvent,
    DirectoryConfig,
    DirectoryIdentityBinding,
    RefreshToken,
    User,
)
from litfoundry.directory import (
    DirectoryBindError,
    DirectoryClient,
    DirectoryConnectionError,
    DirectorySearchError,
)
from litfoundry.directory.revalidation import run_ad_revalidation
from litfoundry.jobs.housekeeping import Housekeeper
from litfoundry.jobs.worker import Worker
from tests.test_ad_directory_api import CONFIG, PATH, headers

BASE = "DC=example,DC=test"
USERS = "/api/v1/admin/users"


def binary_sid(rid):
    """Return a realistic domain SID in the directory's binary form."""
    parts = (21, 3569595041, 3098015461, 4074887881, rid)
    return b"\x01\x05\x00\x00\x00\x00\x00\x05" + b"".join(n.to_bytes(4, "little") for n in parts)


def text_sid(rid):
    """Return the same SID as text."""
    return f"S-1-5-21-3569595041-3098015461-4074887881-{rid}"


class FakeDirectory:
    """People in a mock directory, plus a record of the connections made to it."""

    def __init__(self):
        """Start empty and reachable."""
        self.people = {}
        self.connections = []
        self.down = False

    def add(self, name, rid, uac=512, computed=0, **extra):
        """Add or replace a person, storing flags as text as a real server sends them."""
        self.people[name] = {
            "objectClass": "user",
            "userPassword": "Right-Pass-1",
            "sAMAccountName": name,
            "userPrincipalName": f"{name}@example.test",
            "displayName": name.title(),
            "objectSid": binary_sid(rid),
            "userAccountControl": str(uac),
            "msDS-User-Account-Control-Computed": str(computed),
            **extra,
        }

    def connect(self, _pool, **kwargs):
        """Stand in for ldap3's Connection class."""
        if self.down:
            self.connections.append(None)
            raise LDAPSocketOpenError("unable to open socket to dc1.internal.example")
        kwargs.pop("receive_timeout", None)
        connection = Connection(Server("mock", get_info=NONE), client_strategy=MOCK_SYNC, **kwargs)
        connection.strategy.add_entry(
            f"CN=svc,{BASE}",
            {"objectClass": "user", "userPassword": "synthetic-password", "sAMAccountName": "svc"},
        )
        for name, attributes in self.people.items():
            connection.strategy.add_entry(f"CN={name},{BASE}", dict(attributes))
        self.connections.append(connection)
        return connection


@pytest.fixture
def directory(app, client, admin_user_local, db_session, monkeypatch):
    """Configure and enable AD against the fake directory."""
    fake = FakeDirectory()
    monkeypatch.setattr(directory_client, "Connection", fake.connect)
    monkeypatch.setattr(DirectoryClient, "_build_server_pool", lambda _self: None)
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    config = db_session.query(DirectoryConfig).one()
    config.enabled = True
    config.last_directory_success_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db_session.commit()
    # The mock server reads binary filters in the console's encoding, so on Windows it
    # would not find anyone by SID. The bytes sent to a real server don't depend on it.
    console_encoding = get_config_parameter("DEFAULT_CLIENT_ENCODING")
    set_config_parameter("DEFAULT_CLIENT_ENCODING", "utf-8")
    yield fake
    set_config_parameter("DEFAULT_CLIENT_ENCODING", console_encoding)


@pytest.fixture
def provision(client, directory):
    """Create a directory person and the LitFoundry user bound to them."""

    def create(name, rid, **attributes):
        directory.add(name, rid, **attributes)
        response = client.post(
            USERS,
            json={
                "account_type": "active_directory",
                "sid": text_sid(rid),
                "samaccountname": name,
                "upn": f"{name}@example.test",
            },
            headers=headers(client),
        )
        assert response.status_code == 201, response.json
        return response.json["id"]

    return create


@pytest.fixture
def sign_in(app):
    """Sign in through the real endpoint and return the client and response."""

    def attempt(name, password="Right-Pass-1", provider="active_directory"):
        browser = app.test_client()
        response = browser.post(
            "/api/v1/auth/login",
            json={"username": name, "password": password, "provider": provider},
        )
        return browser, response

    return attempt


def revalidate(app, db_session):
    """Run one revalidation as a worker would, then reload the test's session."""
    result = run_ad_revalidation(app.config["write_coordinator"], data_root=app.config["DATA_ROOT"])
    db_session.expire_all()
    return result


def success_age(db_session):
    """Return how long ago the directory last answered."""
    db_session.expire_all()
    when = db_session.query(DirectoryConfig).one().last_directory_success_at
    return datetime.now(timezone.utc) - when.replace(tzinfo=timezone.utc)


# --- Sign-in and lookup ---------------------------------------------------------------


def test_sign_in_accepts_text_account_flags(provision, sign_in):
    """Without a schema, ldap3 returns integer attributes as text."""
    provision("jane", 1105)
    assert sign_in("jane")[1].status_code == 200


@pytest.mark.parametrize("flags", [{"uac": 514}, {"computed": 16}])
def test_disabled_or_locked_people_cannot_sign_in(provision, sign_in, flags):
    """Text flags must still be honoured, not only parsed."""
    provision("jane", 1105, **flags)
    assert sign_in("jane")[1].status_code == 401


def test_failed_user_bind_releases_its_connection(directory, monkeypatch):
    """A wrong password or an outage must not leak a socket."""
    directory.add("jane", 1105)
    client = DirectoryClient(["mock"], BASE, "ldaps")
    released = []
    original = Connection.unbind
    monkeypatch.setattr(
        Connection, "unbind", lambda self, *a, **k: (released.append(self), original(self))[1]
    )
    with pytest.raises(DirectoryBindError):
        client.bind_as_user(f"CN=jane,{BASE}", "wrong")
    assert directory.connections[-1] in released

    monkeypatch.setattr(
        Connection, "bind", lambda _self: (_ for _ in ()).throw(LDAPSocketOpenError("gone"))
    )
    with pytest.raises(DirectoryConnectionError):
        client.bind_as_user(f"CN=jane,{BASE}", "Right-Pass-1")
    assert directory.connections[-1] in released


def _resolve(client, identifier):
    return client.post(
        PATH + "/resolve-user", json={"identifier": identifier}, headers=headers(client)
    )


def test_resolving_an_ambiguous_name_has_its_own_error(client, directory):
    """The administrator must learn that two people matched."""
    directory.add("jane", 1105)
    directory.add("other", 1106, sAMAccountName="jane")
    response = _resolve(client, "jane")
    assert (response.status_code, response.json["code"]) == (409, "AD_IDENTITY_AMBIGUOUS")


def test_resolving_reports_standard_errors_without_internal_details(client, directory):
    """Raw LDAP errors can name internal hosts."""
    response = _resolve(client, "nobody")
    assert (response.status_code, response.json["code"]) == (404, "NOT_FOUND")
    directory.down = True
    response = _resolve(client, "jane")
    assert (response.status_code, response.json["code"]) == (503, "DIRECTORY_UNAVAILABLE")
    assert "internal.example" not in response.text


def test_resolving_shows_whether_the_account_is_enabled(client, directory):
    """The enabled state comes from the same text flags."""
    directory.add("jane", 1105)
    directory.add("gone", 1106, uac=514)
    assert _resolve(client, "jane").json["enabled"] is True
    assert _resolve(client, "gone").json["enabled"] is False


# --- Provisioning and rebinding ---------------------------------------------------------


def test_directory_user_may_share_a_local_username(client, provision, sign_in):
    """Local and directory accounts are separate namespaces."""
    created = client.post(
        USERS,
        json={"account_type": "local", "username": "jane", "password": "Local-Pass-12345"},
        headers=headers(client),
    )
    assert created.status_code == 201, created.json
    directory_id = provision("jane", 1105)
    assert sign_in("jane")[1].json["user"]["id"] == directory_id
    local = sign_in("jane", "Local-Pass-12345", "local")[1]
    assert local.json["user"]["id"] == created.json["id"]


def test_two_directory_users_cannot_share_a_username(client, provision):
    """Within one account type a duplicate is still a mistake."""
    provision("jane", 1105)
    response = client.post(
        USERS,
        json={"account_type": "active_directory", "sid": text_sid(1200), "samaccountname": "JANE"},
        headers=headers(client),
    )
    assert response.status_code == 409


def _rebind(client, user_id, **body):
    return client.patch(f"{USERS}/{user_id}", json={"rebind": body}, headers=headers(client))


def _rebind_events(db_session):
    db_session.expire_all()
    events = db_session.query(AuditEvent).filter_by(action="rebind_user_ad").all()
    return [json.loads(event.details) for event in events]


def test_rebinding_restores_a_missing_binding(client, provision, sign_in, db_session):
    """Deleting the AD configuration removes bindings; rebinding must bring one back."""
    user_id = provision("jane", 1105)
    db_session.query(DirectoryIdentityBinding).delete()
    db_session.commit()
    response = _rebind(
        client, user_id, sid=text_sid(1105), upn="jane@example.test", samaccountname="jane"
    )
    assert (response.status_code, response.json["sid"]) == (200, text_sid(1105))
    assert _rebind_events(db_session)[0]["new_sid"] == text_sid(1105)
    assert _rebind_events(db_session)[0]["old_sid"] is None
    assert sign_in("jane")[1].status_code == 200


def test_rebinding_the_same_sid_updates_names(client, provision, db_session):
    """A renamed directory account keeps its SID."""
    user_id = provision("jane", 1105)
    response = _rebind(client, user_id, sid=text_sid(1105), samaccountname="Jane.Smith")
    assert response.status_code == 200
    db_session.expire_all()
    binding = db_session.query(DirectoryIdentityBinding).filter_by(user_id=user_id).one()
    assert binding.samaccountname_normalized == "jane.smith"
    assert binding.upn_normalized == "jane@example.test"
    assert len(_rebind_events(db_session)) == 1


def test_rebinding_to_a_taken_sid_is_refused_without_a_binding(client, provision, db_session):
    """Collisions are checked whether or not the user still has a binding."""
    first, _second = provision("jane", 1105), provision("sam", 1106)
    db_session.query(DirectoryIdentityBinding).filter_by(user_id=first).delete()
    db_session.commit()
    assert _rebind(client, first, sid=text_sid(1106)).status_code == 409


@pytest.mark.parametrize(
    "sid", ["S-1-", "S-1-5-abc", "S-1-5-21-99999999999", "S-1-5-21-4294967296"]
)
def test_malformed_sids_are_refused(client, directory, sid):
    """A SID that cannot exist would never match, or would break revalidation."""
    response = client.post(
        USERS,
        json={"account_type": "active_directory", "sid": sid, "samaccountname": "x"},
        headers=headers(client),
    )
    assert (response.status_code, response.json["code"]) == (400, "VALIDATION_ERROR")


def test_conversion_is_refused_rather_than_ignored(client, provision, db_session):
    """Conversion is not available yet, so it must not look successful."""
    user_id = provision("jane", 1105)
    response = client.patch(
        f"{USERS}/{user_id}", json={"conversion": {"to": "local"}}, headers=headers(client)
    )
    assert (response.status_code, response.json["code"]) == (400, "VALIDATION_ERROR")


# --- Revalidation -----------------------------------------------------------------------


@pytest.mark.parametrize("change", [{"uac": 514}, {"computed": 16}, "deleted", "replaced"], ids=str)
def test_revalidation_ends_sessions_of_unusable_accounts(
    app, directory, provision, sign_in, db_session, change
):
    """Disabled, locked, deleted and re-created accounts lose their sessions once."""
    user_id = provision("jane", 1105)
    provision("sam", 1106)
    jane, sam = sign_in("jane")[0], sign_in("sam")[0]
    if change == "deleted":
        del directory.people["jane"]
    elif change == "replaced":
        directory.add("jane", 1999)
    else:
        directory.add("jane", 1105, **change)

    assert revalidate(app, db_session)["revoked_count"] == 1
    assert jane.get("/api/v1/auth/me").status_code == 401
    assert sam.get("/api/v1/auth/me").status_code == 200
    live = db_session.query(RefreshToken).filter_by(user_id=user_id, revoked_at=None)
    assert live.count() == 0
    events = db_session.query(AuditEvent).filter_by(action="directory_sessions_revoked")
    assert [event.resource_id for event in events] == [user_id]
    assert revalidate(app, db_session)["revoked_count"] == 0


def test_renamed_people_keep_their_sessions(app, directory, provision, sign_in, db_session):
    """People are matched by SID, so a new account name is not a deletion."""
    provision("jane", 1105)
    jane = sign_in("jane")[0]
    del directory.people["jane"]
    directory.add("jane.smith", 1105)
    assert revalidate(app, db_session)["revoked_count"] == 0
    assert jane.get("/api/v1/auth/me").status_code == 200


def test_one_unreadable_account_does_not_expire_everyone(
    app, directory, provision, db_session, monkeypatch
):
    """The grace period depends on reaching the directory, not on every account."""
    provision("jane", 1105)
    provision("sam", 1106)
    original = DirectoryClient.connect_and_search

    def search(self, **kwargs):
        assert self.tls_obj.ca_certs_data == CONFIG["ca_bundle_pem"]
        entry = original(self, **kwargs)
        if entry["attributes"]["sAMAccountName"] == "jane":
            entry["attributes"]["objectSid"] = None
        return entry

    monkeypatch.setattr(DirectoryClient, "connect_and_search", search)
    result = revalidate(app, db_session)
    assert (len(result["errors"]), result["revoked_count"]) == (1, 0)
    assert success_age(db_session) < timedelta(minutes=1)


def test_refused_lookups_do_not_extend_the_grace_period(
    app, directory, provision, db_session, monkeypatch
):
    """Otherwise a service account without read access would keep every session alive."""
    provision("jane", 1105)
    provision("sam", 1106)

    def refuse(self, **kwargs):
        raise DirectorySearchError("insufficientAccessRights")

    monkeypatch.setattr(DirectoryClient, "connect_and_search", refuse)
    result = revalidate(app, db_session)
    assert (len(result["errors"]), result["revoked_count"]) == (2, 0)
    assert success_age(db_session) > timedelta(minutes=29)


def test_outage_stops_at_the_first_failure_and_revokes_nobody(
    app, directory, provision, sign_in, db_session
):
    """Waiting for a timeout per user would take hours in a large directory."""
    for index in range(3):
        provision(f"user{index}", 1105 + index)
    user = sign_in("user0")[0]
    db_session.query(DirectoryConfig).one().last_directory_success_at = datetime.now(
        timezone.utc
    ) - timedelta(minutes=30)
    db_session.commit()
    directory.connections.clear()
    directory.down = True
    result = revalidate(app, db_session)
    assert (len(directory.connections), result["revoked_count"]) == (1, 0)
    assert success_age(db_session) > timedelta(minutes=29)
    assert user.get("/api/v1/auth/me").status_code == 200


def test_results_are_dropped_if_the_configuration_changed_meanwhile(
    app, directory, provision, sign_in, db_session, monkeypatch
):
    """Answers from the old directory say nothing about the new one."""
    user_id = provision("jane", 1105)
    sign_in("jane")
    directory.add("jane", 1105, uac=514)
    original = DirectoryClient.connect_and_search

    def search(self, **kwargs):
        with app.config["DB_SESSION_FACTORY"].session_factory() as session:
            session.query(DirectoryConfig).one().directory_revision += 1
            session.commit()
        return original(self, **kwargs)

    monkeypatch.setattr(DirectoryClient, "connect_and_search", search)
    assert revalidate(app, db_session)["revoked_count"] == 0
    assert db_session.get(User, user_id).session_version == 0


# --- Scheduling -------------------------------------------------------------------------


@pytest.fixture
def housekeepers(app):
    """Return two workers' schedulers over one catalogue."""
    coordinator, root = app.config["write_coordinator"], Path(app.config["DATA_ROOT"])
    return [Housekeeper(coordinator.catalog_engine, root) for _ in range(2)]


def test_only_one_worker_runs_each_due_revalidation(directory, provision, housekeepers, db_session):
    """Several workers share one schedule, taken from the saved interval."""
    provision("jane", 1105)
    directory.connections.clear()
    now = datetime.now(timezone.utc)
    threads = [threading.Thread(target=h.run_due, args=(now,)) for h in housekeepers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(directory.connections) == 1
    housekeepers[0].run_due(now + timedelta(minutes=14))
    assert len(directory.connections) == 1
    housekeepers[1].run_due(now + timedelta(minutes=16))
    assert len(directory.connections) == 2


def test_disabled_directory_is_not_contacted(directory, provision, housekeepers, db_session):
    """Turning AD off stops the checks."""
    provision("jane", 1105)
    db_session.query(DirectoryConfig).one().enabled = False
    db_session.commit()
    directory.connections.clear()
    housekeepers[0].run_due(datetime.now(timezone.utc))
    assert directory.connections == []


def test_running_worker_revalidates_without_being_asked(
    app, directory, provision, sign_in, monkeypatch
):
    """The schedule must actually be wired into the worker process."""
    monkeypatch.setattr("litfoundry.jobs.housekeeping.POLL_SECONDS", 0.05)
    provision("jane", 1105)
    jane = sign_in("jane")[0]
    assert jane.get("/api/v1/auth/me").status_code == 200
    directory.add("jane", 1105, uac=514)
    worker = Worker(app.config["write_coordinator"].catalog_engine, Path(app.config["DATA_ROOT"]))
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while jane.get("/api/v1/auth/me").status_code == 200 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert jane.get("/api/v1/auth/me").status_code == 401
    finally:
        worker._running = False
        thread.join(20)
    assert not thread.is_alive()
