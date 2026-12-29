"""Unsafe methods enforce the actual trusted request origin, including its port."""

import pytest
from flask.testing import FlaskClient

from litfoundry.app import create_app


def _raw(app):
    return FlaskClient(app)


def _forbidden(response):
    assert response.status_code == 403
    data = response.get_json()
    assert data["code"] == "FORBIDDEN"
    assert data["request_id"] == response.headers["X-Request-ID"]
    assert "origin" in data["message"].lower()


def test_origin_required_for_bootstrap_and_login(app):
    """A cross-site setup attempt cannot consume the valid bootstrap token."""
    from pathlib import Path

    token = (Path(app.config["DATA_ROOT"]) / "bootstrap-token.txt").read_text().strip()
    raw = _raw(app)
    payload = {"token": token, "password": "AdminPass123"}
    for headers in ({}, {"Origin": "https://evil.example"}):
        _forbidden(raw.post("/api/v1/setup/admin", json=payload, headers=headers))
    assert raw.get("/api/v1/setup/status").json["setup_required"]
    assert (
        raw.post(
            "/api/v1/setup/admin", json=payload, headers={"Origin": "http://localhost"}
        ).status_code
        == 200
    )
    payload = {"username": "admin", "password": "AdminPass123"}
    for headers in ({}, {"Origin": "https://evil.example"}):
        _forbidden(raw.post("/api/v1/auth/login", json=payload, headers=headers))
        assert raw.get_cookie("access_token_cookie") is None
    assert (
        raw.post(
            "/api/v1/auth/login", json=payload, headers={"Referer": "http://localhost/sign-in"}
        ).status_code
        == 200
    )


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_workstation_actual_host_and_port(app, admin_user_local, host):
    """Both allowlisted loopback hosts work, but a different port does not."""
    server = create_app({**app.config, "LITFOUNDRY_ALLOWED_HOSTS": "localhost,127.0.0.1"})
    raw = _raw(server)
    base_url = f"http://{host}:5080"
    data = {"username": "admin", "password": "AdminPass123"}
    for origin in (f"http://{host}", f"http://{host}:5081", f"https://{host}:5080"):
        _forbidden(
            raw.post("/api/v1/auth/login", base_url=base_url, headers={"Origin": origin}, json=data)
        )
    # Untrusted direct forwarded protocol never changes the effective scheme.
    _forbidden(
        raw.post(
            "/api/v1/auth/login",
            base_url=base_url,
            headers={"Origin": f"https://{host}:5080", "X-Forwarded-Proto": "https"},
            json=data,
        )
    )
    assert (
        raw.post(
            "/api/v1/auth/login", base_url=base_url, headers={"Origin": base_url}, json=data
        ).status_code
        == 200
    )
    csrf = raw.get_cookie("csrf_access_token", domain=host).value
    response = raw.post(
        "/api/v1/projects",
        base_url=base_url,
        headers={"Origin": base_url, "X-CSRF-TOKEN": csrf},
        json={"title": "Workstation project"},
    )
    assert response.status_code == 201


def test_trusted_proxy_effective_origin_and_host_validation(app, admin_user_local):
    """Only the validated reverse proxy contributes the external URL."""
    server = create_app(
        {
            **app.config,
            "LITFOUNDRY_TRUSTED_PROXIES": "127.0.0.1",
            "LITFOUNDRY_ALLOWED_HOSTS": "localhost,litfoundry.example.internal",
        }
    )
    raw = _raw(server)
    base = {"X-Forwarded-Host": "litfoundry.example.internal:8443", "X-Forwarded-Proto": "https"}
    data = {"username": "admin", "password": "AdminPass123"}
    _forbidden(
        raw.post(
            "/api/v1/auth/login",
            headers={**base, "Origin": "https://litfoundry.example.internal"},
            json=data,
        )
    )
    assert (
        raw.post(
            "/api/v1/auth/login",
            headers={**base, "Origin": "https://litfoundry.example.internal:8443"},
            json=data,
        ).status_code
        == 200
    )
    assert (
        raw.post(
            "/api/v1/auth/login",
            headers={**base, "X-Forwarded-Host": "evil.example", "Origin": "https://evil.example"},
            json=data,
        ).status_code
        == 400
    )


def test_admin_origin_and_allowlisted_csrf_preflight(app, admin_user_local):
    """Allowlisted dev origins may send CSRF headers; other origins cannot mutate."""
    server = create_app({**app.config, "LITFOUNDRY_CORS_ORIGINS": "http://localhost:3000"})
    raw = _raw(server)
    assert (
        raw.post(
            "/api/v1/auth/login",
            headers={"Origin": "http://localhost"},
            json={"username": "admin", "password": "AdminPass123"},
        ).status_code
        == 200
    )
    csrf = raw.get_cookie("csrf_access_token").value
    path = "/api/v1/admin/users"
    data = {"username": "origin-test", "password": "Pass123456"}
    for headers in (
        {"X-CSRF-TOKEN": csrf},
        {"Origin": "https://evil.example", "X-CSRF-TOKEN": csrf},
    ):
        _forbidden(raw.post(path, headers=headers, json=data))
    response = raw.options(
        path,
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-csrf-token",
        },
    )
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
    assert response.headers["Access-Control-Allow-Credentials"] == "true"
    assert "x-csrf-token" in response.headers["Access-Control-Allow-Headers"].lower()
    assert (
        raw.post(
            path, headers={"Origin": "http://localhost:3000", "X-CSRF-TOKEN": csrf}, json=data
        ).status_code
        == 201
    )
