"""Throttle settings are validated atomically before persisting any admin change."""

import json

import pytest

from litfoundry.auth.throttle_policy import load_throttle_policy
from litfoundry.catalog import AuthSettings

PATH = "/api/v1/admin/auth-settings"
INTEGER_KEYS = (
    "per_ip_max_attempts",
    "per_identifier_max_attempts",
    "ad_per_identifier_max_attempts",
    "window_minutes",
)
NUMBER_KEYS = ("backoff_base_seconds", "backoff_max_seconds")


@pytest.fixture
def authorized_client(client, admin_user_local):
    """Use the actual authenticated admin cookie and CSRF token."""
    client.environ_base["HTTP_X_CSRF_TOKEN"] = client.get_cookie("csrf_access_token").value
    return client


def _assert_rejected(client, policy):
    before = client.get(PATH).json
    response = client.put(PATH, json={"throttle_policy": policy})
    assert response.status_code == 400, response.get_json()
    assert response.json["code"] == "VALIDATION_ERROR"
    assert response.json["request_id"] == response.headers["X-Request-ID"]
    accepted = client.get(PATH)
    assert accepted.status_code == 200, "Invalid settings must not invalidate the admin session"
    assert accepted.json == before


@pytest.mark.parametrize("key", INTEGER_KEYS)
def test_invalid_integer_policy_values(authorized_client, key):
    """Every integer setting rejects non-integers, nonpositive and oversized values."""
    for value in ("5", 0, -1, None, True, 1.5, [], 2**63):
        _assert_rejected(authorized_client, {key: value})


@pytest.mark.parametrize("key", NUMBER_KEYS)
def test_invalid_backoff_values(authorized_client, key):
    """Backoff cannot be disabled, non-finite, malformed or overflow Retry-After."""
    for value in ("5", 0, -1, None, True, [], 2**63, float("nan"), float("inf")):
        _assert_rejected(authorized_client, {key: value})


def test_unknown_and_incoherent_policy(authorized_client):
    """Check constraints against effective defaults, even on partial updates."""
    for policy in (
        {"unknown": 3},
        {"window_minutes": 1441},
        {"backoff_base_seconds": 3, "backoff_max_seconds": 2},
        {"backoff_base_seconds": 901},
        {"backoff_max_seconds": 0.5},
    ):
        _assert_rejected(authorized_client, policy)


def test_valid_throttle_policy_round_trip(authorized_client, db_session):
    """Valid policy includes fractional backoff, and is saved without coercion."""
    before = authorized_client.get(PATH).json
    policy = {
        "per_ip_max_attempts": 9,
        "per_identifier_max_attempts": 4,
        "ad_per_identifier_max_attempts": 2,
        "window_minutes": 12,
        "backoff_base_seconds": 0.25,
        "backoff_max_seconds": 1.5,
    }
    response = authorized_client.put(PATH, json={"throttle_policy": policy})
    assert response.status_code == 200, response.get_json()
    assert response.json["throttle_policy"] == policy
    assert response.json["revision"] == before["revision"] + 1
    db_session.expire_all()
    settings = db_session.get(AuthSettings, 1)
    assert json.loads(settings.throttle_policy_json) == policy


@pytest.mark.parametrize("raw", [None, "not-json", "[]", "null"])
def test_invalid_legacy_document_uses_defaults(raw):
    """Historic malformed JSON cannot disable throttling or crash sign-ins."""
    assert load_throttle_policy(raw) == load_throttle_policy("{}")


def test_legacy_bad_fields_recover_without_losing_valid_limits():
    """Never replace a valid stricter per-identifier limit because another key is bad."""
    effective = load_throttle_policy(
        json.dumps(
            {
                "per_ip_max_attempts": "5",
                "ad_per_identifier_max_attempts": 1,
                "unknown": "invalid",
                "backoff_base_seconds": 10,
                "backoff_max_seconds": 1,
            }
        )
    )
    assert effective["per_ip_max_attempts"] == 10
    assert effective["ad_per_identifier_max_attempts"] == 1
    assert effective["backoff_base_seconds"] == 1
    assert effective["backoff_max_seconds"] == 900
    assert "unknown" not in effective


def test_admin_can_repair_existing_corrupt_limits(app, authorized_client, db_session):
    """Admin recovers an old malformed configuration despite existing failed attempts."""
    assert (
        app.test_client()
        .post("/api/v1/auth/login", json={"username": "admin", "password": "WrongPassword"})
        .status_code
        == 401
    )
    settings = db_session.get(AuthSettings, 1)
    settings.throttle_policy_json = json.dumps({"per_ip_max_attempts": "5"})
    db_session.commit()

    replacement = app.test_client()
    assert (
        replacement.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "AdminPass123"}
        ).status_code
        == 200
    )
    replacement.environ_base["HTTP_X_CSRF_TOKEN"] = replacement.get_cookie(
        "csrf_access_token"
    ).value
    current = replacement.get(PATH)
    assert current.status_code == 200
    assert current.json["throttle_policy"]["per_ip_max_attempts"] == 10
    response = replacement.put(PATH, json={"throttle_policy": {"per_ip_max_attempts": 5}})
    assert response.status_code == 200
    assert response.json["throttle_policy"]["per_ip_max_attempts"] == 5
