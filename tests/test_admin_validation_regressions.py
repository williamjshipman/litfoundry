"""Regression tests for malformed administrator request bodies and fields."""

import json

import pytest


@pytest.fixture
def admin_context(client, admin_user_local):
    """Authenticate through the real route and create two account types."""
    client.environ_base["HTTP_X_CSRF_TOKEN"] = client.get_cookie("csrf_access_token").value
    client.environ_base["HTTP_ORIGIN"] = "http://localhost"
    local = client.post(
        "/api/v1/admin/users", json={"username": "local", "password": "SecurePass123"}
    )
    ad = client.post(
        "/api/v1/admin/users",
        json={
            "account_type": "active_directory",
            "sid": "S-1-5-21-100",
            "upn": "jsmith@example.com",
        },
    )
    assert local.status_code == 201
    assert ad.status_code == 201
    return client, local.json["id"], ad.json["id"]


def _assert_validation(response):
    assert response.status_code == 400, response.get_json()
    body = response.get_json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["request_id"] == response.headers["X-Request-ID"]


@pytest.mark.parametrize("body", [123, None, [], ["identifier"], "string"])
def test_admin_requires_json_objects(admin_context, body):
    """Non-object request bodies fail before mutations."""
    client, local_id, ad_id = admin_context
    endpoints = [
        ("POST", "/api/v1/admin/users"),
        ("PATCH", f"/api/v1/admin/users/{ad_id}"),
        ("POST", f"/api/v1/admin/users/{local_id}/reset-password"),
        ("PUT", "/api/v1/admin/auth-settings"),
        ("POST", "/api/v1/admin/ad-directory/resolve-user"),
    ]
    for method, endpoint in endpoints:
        response = client.open(
            endpoint, method=method, data=json.dumps(body), content_type="application/json"
        )
        _assert_validation(response)


@pytest.mark.parametrize("value", [123, None, ["x"]])
def test_invalid_admin_identity_fields(admin_context, value):
    """Non-string identity inputs fail before persistence."""
    client, local_id, ad_id = admin_context
    url = "/api/v1/admin/users"
    for field in ("username", "password", "role", "account_type"):
        body = {"username": "candidate", "password": "SecurePass123"}
        body[field] = value
        _assert_validation(client.post(url, json=body))
    for field in ("sid", "upn", "samaccountname", "guid"):
        body = {"account_type": "active_directory", "sid": "S-1-5-21-101"}
        body[field] = value
        _assert_validation(client.post(url, json=body))
    for field in ("sid", "upn", "samaccountname"):
        rebind = {"sid": "S-1-5-21-102"}
        rebind[field] = value
        _assert_validation(client.patch(f"{url}/{ad_id}", json={"rebind": rebind}))
    _assert_validation(client.patch(f"{url}/{ad_id}", json={"rebind": value}))
    _assert_validation(client.patch(f"{url}/{ad_id}", json={"role": value}))
    _assert_validation(client.post(f"{url}/{local_id}/reset-password", json={"password": value}))
    _assert_validation(
        client.post("/api/v1/admin/ad-directory/resolve-user", json={"identifier": value})
    )
    assert len(client.get(url).json) == 3


@pytest.mark.parametrize("attempts", [None, True, 0, -1, 1.5, "3", []])
def test_invalid_ad_throttle_setting(admin_context, attempts):
    """Invalid limits leave persisted settings unchanged."""
    client, _, _ = admin_context
    endpoint = "/api/v1/admin/auth-settings"
    before = client.get(endpoint).json
    _assert_validation(
        client.put(endpoint, json={"throttle_policy": {"ad_per_identifier_max_attempts": attempts}})
    )
    assert client.get(endpoint).json == before


def test_admin_invalid_json_and_valid_throttle_setting(admin_context):
    """Malformed JSON fails while a valid configured limit persists."""
    client, _, _ = admin_context
    _assert_validation(
        client.post("/api/v1/admin/users", data="{", content_type="application/json")
    )
    endpoint = "/api/v1/admin/auth-settings"
    response = client.put(endpoint, json={"throttle_policy": {"ad_per_identifier_max_attempts": 2}})
    assert response.status_code == 200
    assert response.json["throttle_policy"]["ad_per_identifier_max_attempts"] == 2
