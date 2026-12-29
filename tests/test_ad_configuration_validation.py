"""Regression tests for AD configuration save validation."""

import json

import pytest

from litfoundry.catalog import DirectoryConfig
from litfoundry.directory import DirectoryClient
from litfoundry.secrets import decrypt_secret
from tests.test_ad_directory_api import BINARY_SID, CONFIG, PATH, SID, headers


def assert_invalid(response):
    """Require a structured input error rather than a server failure."""
    assert response.status_code == 400, response.get_json()
    assert response.json["code"] == "VALIDATION_ERROR"
    assert response.json["request_id"] == response.headers["X-Request-ID"]


def test_ad_config_rejects_non_object_and_wrong_types(client, admin_user_local):
    """Bad shapes and field types must not create a config."""
    for value in (None, 1, False, [], ["domain_name"], "bad"):
        assert_invalid(
            client.put(
                PATH,
                data=json.dumps(value),
                content_type="application/json",
                headers=headers(client),
            )
        )
    assert_invalid(
        client.put(PATH, data="{", content_type="application/json", headers=headers(client))
    )
    for field in ("domain_name", "base_dn", "tls_mode"):
        for value in (None, 123, False, [], {}, "", " "):
            assert_invalid(client.put(PATH, json={**CONFIG, field: value}, headers=headers(client)))
    for field in (
        "netbios_name",
        "service_account_username",
        "service_account_password",
        "ca_bundle_pem",
    ):
        for value in (123, False, [], {}):
            assert_invalid(client.put(PATH, json={**CONFIG, field: value}, headers=headers(client)))
    for field in ("upn_suffixes", "domain_controllers"):
        for value in (None, "dc.example.test", 123, False, {}, [123], [None], [" "]):
            assert_invalid(client.put(PATH, json={**CONFIG, field: value}, headers=headers(client)))
    assert_invalid(
        client.put(PATH, json={**CONFIG, "domain_controllers": []}, headers=headers(client))
    )
    for field in (
        "connection_timeout_seconds",
        "read_timeout_seconds",
        "revalidation_interval_minutes",
        "grace_period_minutes",
    ):
        for value in (None, "10", True, False, -1, 1.5, [], {}, 2**63):
            assert_invalid(client.put(PATH, json={**CONFIG, field: value}, headers=headers(client)))
        if field != "grace_period_minutes":
            assert_invalid(client.put(PATH, json={**CONFIG, field: 0}, headers=headers(client)))
    for field in ("connection_timeout_seconds", "read_timeout_seconds"):
        assert_invalid(client.put(PATH, json={**CONFIG, field: 301}, headers=headers(client)))
    assert client.get(PATH).json is None


@pytest.fixture
def active_ad(app, client, admin_user_local, monkeypatch):
    """Create, test and enable a directory, provisioning and signing in a real AD user."""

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
    monkeypatch.setattr(DirectoryClient, "bind_as_user", lambda self, dn, password: True)
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    assert client.post(PATH + "/test", headers=headers(client)).status_code == 200
    assert client.put(PATH, json={"enabled": True}, headers=headers(client)).status_code == 200
    assert (
        client.post(
            "/api/v1/admin/users",
            json={
                "account_type": "active_directory",
                "sid": SID,
                "samaccountname": "jane",
                "upn": "jane@example.test",
            },
            headers=headers(client),
        ).status_code
        == 201
    )
    ad = app.test_client()
    assert (
        ad.post(
            "/api/v1/auth/login",
            json={"provider": "active_directory", "username": "jane", "password": "test"},
        ).status_code
        == 200
    )
    assert ad.get("/api/v1/auth/me").status_code == 200
    return ad


def test_invalid_ad_update_leaves_revision_secrets_and_session(app, client, active_ad):
    """An invalid edit preserves the tested revision, secrets and live AD session."""
    before = client.get(PATH).json
    assert before["enabled"] and before["last_test_passed_revision"] == before["directory_revision"]
    invalid_updates = (
        {"netbios_name": 123},
        {"upn_suffixes": ["example.test", 123]},
        {"domain_controllers": []},
        {"connection_timeout_seconds": "not-a-number"},
        {"read_timeout_seconds": 0},
        {"ca_bundle_pem": {"secret": "invalid"}},
        {"service_account_password": []},
    )
    for update in invalid_updates:
        assert_invalid(client.put(PATH, json={**CONFIG, **update}, headers=headers(client)))
        assert client.get(PATH).json == before
        assert active_ad.get("/api/v1/auth/me").status_code == 200
    with app.config["DB_SESSION_FACTORY"].session_factory() as db, app.app_context():
        config = db.get(DirectoryConfig, 1)
        assert (
            decrypt_secret(config.service_account_password_encrypted)
            == CONFIG["service_account_password"]
        )
        assert decrypt_secret(config.ca_bundle_pem_encrypted) == CONFIG["ca_bundle_pem"]


def test_ad_config_valid_optional_values_and_durations(app, client, admin_user_local):
    """Valid values persist with omitted and nullable write-only semantics intact."""
    assert client.put(PATH, json=CONFIG, headers=headers(client)).status_code == 200
    required = {
        key: CONFIG[key] for key in ("domain_name", "domain_controllers", "base_dn", "tls_mode")
    }
    payload = {
        **required,
        "netbios_name": None,
        "upn_suffixes": [],
        "service_account_username": None,
        "service_account_password": "",
        "ca_bundle_pem": None,
        "connection_timeout_seconds": 300,
        "read_timeout_seconds": 10,
        "revalidation_interval_minutes": 20,
        "grace_period_minutes": 0,
    }
    assert client.put(PATH, json=payload, headers=headers(client)).status_code == 200
    config = client.get(PATH).json
    assert config["netbios_name"] is None
    assert config["service_account_username"] is None
    assert config["upn_suffixes"] == []
    for field in (
        "connection_timeout_seconds",
        "read_timeout_seconds",
        "revalidation_interval_minutes",
        "grace_period_minutes",
    ):
        assert config[field] == payload[field]
    assert not config["enabled"] and config["directory_revision"] == 2
    assert "ca_bundle_pem" not in config and "service_account_password" not in config
    with app.config["DB_SESSION_FACTORY"].session_factory() as db, app.app_context():
        config_row = db.get(DirectoryConfig, 1)
        assert (
            decrypt_secret(config_row.service_account_password_encrypted)
            == CONFIG["service_account_password"]
        )
        assert config_row.ca_bundle_pem_encrypted is None
