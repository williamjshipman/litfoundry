"""AD administration and session integration regressions."""

import pytest

from litfoundry.catalog import DirectoryConfig
from litfoundry.directory import DirectoryClient, DirectoryConnectionError
from litfoundry.secrets import decrypt_secret

PATH = "/api/v1/admin/ad-directory"
CA = "synthetic private CA PEM for mocked LDAP transport"
SID = "S-1-5-21-123-456-789"
BINARY_SID = b"\x01\x04\x00\x00\x00\x00\x00\x05" + b"".join(
    n.to_bytes(4, "little") for n in (21, 123, 456, 789)
)
CONFIG = {
    "domain_name": "example.test",
    "netbios_name": "EXAMPLE",
    "upn_suffixes": ["example.test", "alternate.test"],
    "domain_controllers": ["dc1.example.test", "dc2.example.test"],
    "base_dn": "DC=example,DC=test",
    "tls_mode": "ldaps",
    "ca_bundle_pem": CA,
    "service_account_username": "CN=svc,DC=example,DC=test",
    "service_account_password": "synthetic-password",
}


@pytest.fixture
def ldap(app, monkeypatch):
    """Exercise real encryption persisted in the test data root and mock LDAP I/O."""
    calls = []
    fail = set()

    def search(self, **kwargs):
        calls.append((self.domain_controllers, self.tls_obj.ca_certs_data, kwargs))
        if any(host in fail for host in self.domain_controllers):
            raise DirectoryConnectionError("Certificate validation failed")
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
    monkeypatch.setattr(DirectoryClient, "bind_as_user", lambda self, dn, password: True)
    return calls, fail


def headers(client):
    """Use the CSRF cookie from the real sign-in."""
    return {
        "Origin": "http://localhost",
        "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
    }


def test_ad_enable_requires_current_test_and_all_controllers(client, admin_user_local, ldap):
    """Enable only after all controllers pass a test of the current revision."""
    calls, fail = ldap
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 400
    assert (
        client.put(PATH, json={"enabled": True}, headers={"Origin": "http://localhost"}).status_code
        == 403
    )
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    assert [c[0] for c in calls] == [[host] for host in CONFIG["domain_controllers"]]
    assert all(c[1] == CA and c[2]["base_only"] for c in calls)
    config = client.get(PATH).json
    assert config["last_test_passed_revision"] == config["directory_revision"] == 1
    assert "synthetic-password" not in str(config) and CA not in str(config)
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).json["enabled"]
    assert client.get(PATH).json["directory_revision"] == 1
    assert (
        client.put(
            PATH, json={**CONFIG, "base_dn": "DC=other,DC=test"}, headers=headers(client)
        ).status_code
        == 200
    )
    config = client.get(PATH).json
    assert config["directory_revision"] == 2 and not config["enabled"]
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 400
    fail.add("dc2.example.test")
    failed = client.post(PATH + "/test", headers=headers(client))
    assert failed.status_code == 400 and not failed.json["success"]
    assert failed.json["checks"][1]["error"] == "DirectoryConnectionError"
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 400


def test_private_ca_update_resolution_and_real_ad_login_revocation(
    app, client, admin_user_local, ldap
):
    """Use the same private CA and SID for test, lookup and actual sign-in."""
    calls, _ = ldap
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    changed_ca = "updated synthetic private CA"
    assert (
        client.put(
            PATH, json={**CONFIG, "ca_bundle_pem": changed_ca}, headers=headers(client)
        ).status_code
        == 200
    )
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 200
    found = client.post(
        PATH + "/resolve-user", json={"identifier": "jane"}, headers=headers(client)
    )
    assert found.status_code == 200, found.json
    assert found.json["objectSid"] == SID
    created = client.post(
        "/api/v1/admin/users",
        json={
            "account_type": "active_directory",
            "sid": found.json["objectSid"],
            "samaccountname": found.json["sAMAccountName"],
            "upn": found.json["userPrincipalName"],
        },
        headers=headers(client),
    )
    assert created.status_code == 201, created.json
    ad = app.test_client()
    credentials = {
        "provider": "active_directory",
        "username": "jane",
        "password": "directory-password",
    }
    assert ad.post("/api/v1/auth/login", json=credentials).status_code == 200
    assert ad.get("/api/v1/auth/me").status_code == 200
    assert calls[-1][1] == changed_ca and calls[-2][1] == changed_ca
    assert client.put(PATH, json={"enabled": False}, headers=headers(client)).status_code == 200
    assert ad.get("/api/v1/auth/me").status_code == 401
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 200
    assert ad.get("/api/v1/auth/me").status_code == 401
    assert ad.post("/api/v1/auth/login", json=credentials).status_code == 200
    assert ad.get("/api/v1/auth/me").status_code == 200
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        config = session.get(DirectoryConfig, 1)
        assert config.ca_bundle_pem_encrypted != changed_ca
        assert (
            decrypt_secret(config.ca_bundle_pem_encrypted, data_root=app.config["DATA_ROOT"])
            == changed_ca
        )
        assert (
            decrypt_secret(
                config.service_account_password_encrypted, data_root=app.config["DATA_ROOT"]
            )
            == CONFIG["service_account_password"]
        )
    assert client.delete(PATH, headers=headers(client)).status_code == 200
    assert ad.get("/api/v1/auth/me").status_code == 401


def test_ad_stale_test_and_failed_retest_cannot_enable(
    app, client, admin_user_local, ldap, monkeypatch
):
    """An edit during a pending LDAP check and a later failure both invalidate enablement."""
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    original_search = DirectoryClient.connect_and_search

    def racing_search(self, **kwargs):
        if self.domain_controllers == [CONFIG["domain_controllers"][0]]:
            with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
                config = session.get(DirectoryConfig, 1)
                config.directory_revision += 1
                config.base_dn = "DC=other,DC=test"
        return original_search(self, **kwargs)

    monkeypatch.setattr(DirectoryClient, "connect_and_search", racing_search)
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 400
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 400
    monkeypatch.setattr(DirectoryClient, "connect_and_search", original_search)
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    ldap[1].add(CONFIG["domain_controllers"][1])
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 400
    assert client.get(PATH).json["last_test_passed_revision"] is None
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 400


@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("eXaMpLe\\JaNe", "(sAMAccountName=JaNe)"),
        ("JaNe", "(sAMAccountName=JaNe)"),
        ("Jane@ALTERNATE.TEST", "(userPrincipalName=Jane@ALTERNATE.TEST)"),
    ],
)
def test_ad_identifier_resolves_and_signs_in_with_exact_filter(
    app, client, admin_user_local, ldap, identifier, expected
):
    """The real routes use the correct filter for each permitted identifier form."""
    calls, _ = ldap
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 200
    found = client.post(
        PATH + "/resolve-user", json={"identifier": identifier}, headers=headers(client)
    )
    assert found.status_code == 200, found.json
    assert calls[-1][2]["search_filter"] == expected
    created = client.post(
        "/api/v1/admin/users",
        json={
            "account_type": "active_directory",
            "sid": found.json["objectSid"],
            "samaccountname": found.json["sAMAccountName"],
            "upn": found.json["userPrincipalName"],
        },
        headers=headers(client),
    )
    assert created.status_code == 201, created.json
    ad = app.test_client()
    response = ad.post(
        "/api/v1/auth/login",
        json={"provider": "active_directory", "username": identifier, "password": "directory-pass"},
    )
    assert response.status_code == 200, response.json
    assert calls[-1][2]["search_filter"] == expected
    assert ad.get("/api/v1/auth/me").status_code == 200


@pytest.mark.parametrize(
    "identifier",
    [
        "OTHER\\jane",
        "jane@wrong.test",
        "EXAMPLE\\ADMIN",
        "Admin@EXAMPLE.TEST",
        "EXAMPLE\\",
        "\\jane",
        "EXAMPLE\\jane@EXAMPLE.TEST",
        "jane@",
        "jane@@example.test",
        "EXAMPLE\\EXAMPLE\\jane",
    ],
)
def test_invalid_ad_identifiers_never_contact_directory(
    app, client, admin_user_local, ldap, identifier
):
    """Malformed, wrong-domain and reserved admin forms fail before LDAP I/O."""
    calls, _ = ldap
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 200
    calls.clear()
    response = client.post(
        PATH + "/resolve-user", json={"identifier": identifier}, headers=headers(client)
    )
    assert response.status_code == 400, response.json
    response = app.test_client().post(
        "/api/v1/auth/login",
        json={"provider": "active_directory", "username": identifier, "password": "directory-pass"},
    )
    assert response.status_code == 401, response.json
    assert calls == []


def test_ad_domain_account_filter_escapes_only_account(app, client, admin_user_local, ldap):
    """LDAP metacharacters are escaped in the account portion, never interpolated."""
    calls, _ = ldap
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    malicious = r"EXAMPLE\jane*)(objectClass=*"
    response = client.post(
        PATH + "/resolve-user", json={"identifier": malicious}, headers=headers(client)
    )
    assert response.status_code == 200, response.json  # synthetic LDAP response
    assert calls[-1][2]["search_filter"] == r"(sAMAccountName=jane\2a\29\28objectClass=\2a)"


@pytest.mark.parametrize("limit", [3, 2])
def test_ad_alias_throttle_separate_from_local(
    app, client, admin_user_local, ldap, monkeypatch, limit
):
    """AD aliases share failure limits while local users remain separate."""
    from uuid import uuid4

    from litfoundry.auth import create_user_with_password

    calls, _ = ldap
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 200
    found = client.post(
        PATH + "/resolve-user", json={"identifier": "jane"}, headers=headers(client)
    )
    assert found.status_code == 200
    created = client.post(
        "/api/v1/admin/users",
        json={
            "account_type": "active_directory",
            "sid": SID,
            "samaccountname": "jane",
            "upn": "different@example.test",
        },
        headers=headers(client),
    )
    assert created.status_code == 201, created.json
    if limit == 2:
        policy = client.get("/api/v1/admin/auth-settings").json["throttle_policy"]
        policy["ad_per_identifier_max_attempts"] = limit
        updated = client.put(
            "/api/v1/admin/auth-settings", json={"throttle_policy": policy}, headers=headers(client)
        )
        assert updated.status_code == 200, updated.json
        assert updated.json["throttle_policy"]["ad_per_identifier_max_attempts"] == limit
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        session.add(
            create_user_with_password(str(uuid4()), "jane", "LocalPass123", account_type="local")
        )
    binds = []

    def bind(self, dn, password):
        binds.append(dn)
        return password == "correct"

    monkeypatch.setattr(DirectoryClient, "bind_as_user", bind)
    ad = app.test_client()

    # Valid AD credentials can be used repeatedly without consuming limits.
    for _ in range(4):
        assert (
            ad.post(
                "/api/v1/auth/login",
                json={"provider": "active_directory", "username": "jane", "password": "correct"},
            ).status_code
            == 200
        )
    forms = ["jane", "EXAMPLE\\JaNe", "different@example.test"]
    # A success resets the identifier allowance, including attempts made using aliases.
    assert (
        ad.post(
            "/api/v1/auth/login",
            json={"provider": "active_directory", "username": forms[0], "password": "wrong"},
        ).status_code
        == 401
    )
    assert (
        ad.post(
            "/api/v1/auth/login",
            json={"provider": "active_directory", "username": forms[2], "password": "correct"},
        ).status_code
        == 200
    )
    for name in forms[:limit]:
        result = ad.post(
            "/api/v1/auth/login",
            json={"provider": "active_directory", "username": name, "password": "wrong"},
        )
        assert result.status_code == 401, result.json
        assert result.json["code"] == "UNAUTHENTICATED"
    calls.clear()
    for name in forms + ["jane@example.test"]:
        result = ad.post(
            "/api/v1/auth/login",
            json={"provider": "active_directory", "username": name, "password": "correct"},
        )
        assert result.status_code == 429, result.json
        assert result.json["code"] == "AUTH_THROTTLED"
    assert not calls
    # The directory can rename an account while catalogue alias metadata is stale.
    # A lookup may be necessary to resolve a new alias, but the SID check must
    # stop it before any additional password bind.
    binds.clear()
    stale = ad.post(
        "/api/v1/auth/login",
        json={
            "provider": "active_directory",
            "username": "renamed@example.test",
            "password": "wrong",
        },
    )
    assert stale.status_code == 429, stale.json
    assert stale.json["code"] == "AUTH_THROTTLED"
    assert len(calls) == 1
    assert binds == []
    assert (
        ad.post(
            "/api/v1/auth/login", json={"username": "jane", "password": "LocalPass123"}
        ).status_code
        == 200
    )


def test_legacy_auth_settings_expose_effective_ad_limit(app, client, admin_user_local):
    """Existing catalogue settings without the key retain the default without mutation."""
    import json

    from litfoundry.catalog import AuthSettings

    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        settings = session.get(AuthSettings, 1)
        policy = json.loads(settings.throttle_policy_json)
        assert policy.pop("ad_per_identifier_max_attempts") == 3
        settings.throttle_policy_json = json.dumps(policy)
        revision = settings.revision
    response = client.get("/api/v1/admin/auth-settings")
    assert response.status_code == 200
    assert response.json["throttle_policy"]["ad_per_identifier_max_attempts"] == 3
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        settings = session.get(AuthSettings, 1)
        assert "ad_per_identifier_max_attempts" not in json.loads(settings.throttle_policy_json)
        assert settings.revision == revision
