"""Tests for serialization and request size limits."""

import uuid
from datetime import datetime

from litfoundry.api.serialization import (
    LitFoundryJSONEncoder,
    parse_datetime,
    serialize_datetime,
    serialize_uuid,
)


def test_serialize_uuid():
    """Test UUID serialization."""
    u = uuid.UUID("12345678-1234-5678-1234-567812345678")
    result = serialize_uuid(u)
    assert result == "12345678-1234-5678-1234-567812345678"


def test_serialize_datetime_utc():
    """Test datetime serialization with UTC."""
    # Create a UTC datetime
    dt = datetime(2024, 1, 15, 10, 30, 45)
    result = serialize_datetime(dt)
    # Should end with Z
    assert result.endswith("Z")
    assert "2024-01-15" in result
    assert "10:30:45" in result


def test_parse_datetime_iso():
    """Test parsing ISO-8601 datetime."""
    dt_str = "2024-01-15T10:30:45Z"
    result = parse_datetime(dt_str)
    assert result.year == 2024
    assert result.month == 1
    assert result.day == 15
    assert result.hour == 10
    assert result.minute == 30
    assert result.second == 45


def test_json_encoder_uuid(app):
    """Test JSON encoder with UUID."""
    encoder = LitFoundryJSONEncoder()
    u = uuid.UUID("12345678-1234-5678-1234-567812345678")
    result = encoder.encode({"id": u})
    assert "12345678-1234-5678-1234-567812345678" in result


def test_json_encoder_datetime(app):
    """Test JSON encoder with datetime."""
    encoder = LitFoundryJSONEncoder()
    dt = datetime(2024, 1, 15, 10, 30, 45)
    result = encoder.encode({"created": dt})
    assert "Z" in result


def test_payload_too_large_handler_invoked(app, client):
    """An oversized request returns the standard API 413 error envelope."""
    from flask import request

    app.config["MAX_CONTENT_LENGTH"] = 64

    @app.post("/api/v1/test-request-size")
    def test_request_size_endpoint():
        return {"length": len(request.get_data())}

    headers = {"Origin": "http://localhost"}
    normal_response = client.post("/api/v1/test-request-size", data=b"x" * 32, headers=headers)
    assert normal_response.status_code == 200
    assert normal_response.get_json() == {"length": 32}

    oversized_response = client.post("/api/v1/test-request-size", data=b"x" * 65, headers=headers)
    assert oversized_response.status_code == 413
    data = oversized_response.get_json()
    assert data["code"] == "PAYLOAD_TOO_LARGE"
    assert isinstance(data["message"], str) and data["message"].strip()
    assert data["request_id"] == oversized_response.headers["X-Request-ID"]
    uuid.UUID(data["request_id"])


def test_uuid_in_response(client):
    """Test that UUIDs are serialized in responses."""
    test_uuid = str(uuid.uuid4())

    @client.application.route("/test-uuid")
    def test_uuid_endpoint():
        return {"id": uuid.UUID(test_uuid)}

    response = client.get("/test-uuid")
    data = response.get_json()
    assert data["id"] == test_uuid


def test_datetime_in_response(client):
    """Test that datetimes are serialized with Z suffix."""
    import json as stdlib_json

    from litfoundry.api.serialization import LitFoundryJSONEncoder

    @client.application.route("/test-datetime")
    def test_datetime_endpoint():
        dt = datetime(2024, 1, 15, 10, 30, 45)
        # Use the custom encoder directly
        data = {"created": dt}
        return stdlib_json.loads(stdlib_json.dumps(data, cls=LitFoundryJSONEncoder))

    response = client.get("/test-datetime")
    data = response.get_json()
    # Should end with Z
    assert data["created"].endswith("Z")


def test_unknown_api_path_returns_json_404(client):
    """Test that unknown /api/v1 paths return JSON 404."""
    response = client.get("/api/v1/nonexistent")

    assert response.status_code == 404
    data = response.get_json()
    assert data["code"] == "NOT_FOUND"
    assert "request_id" in data


def test_json_request_limit_before_auth_handler(app, client):
    """Declared oversized JSON cannot reach login/bootstrap or create state."""
    app.config["JSON_PAYLOAD_MAX_SIZE"] = 64
    app.config["MAX_CONTENT_LENGTH"] = 1024
    for mime in ("application/json", "application/vnd.litfoundry+json"):
        response = client.post(
            "/api/v1/setup/admin",
            data=b'{"password":"' + b"x" * 100 + b'"}',
            content_type=mime,
            headers={"Origin": "http://localhost"},
        )
        assert response.status_code == 413
        assert response.json["code"] == "PAYLOAD_TOO_LARGE"
        assert response.json["request_id"] == response.headers["X-Request-ID"]
    assert client.get("/api/v1/setup/status").json["setup_required"]


def test_json_stream_limit_accepts_boundary_and_rejects_truncated_prefix(app, client):
    """A lengthless terminated stream cannot hide bytes after valid JSON."""
    import io

    from flask import request

    payload = b'{"value":1}'
    app.config["JSON_PAYLOAD_MAX_SIZE"] = len(payload)
    app.config["MAX_CONTENT_LENGTH"] = 1024

    @app.post("/api/v1/test-json-stream")
    def stream_endpoint():
        return request.get_json()

    for suffix, expected in ((b"", 200), (b" ", 413), (b"not-json", 413)):
        response = client.post(
            "/api/v1/test-json-stream",
            input_stream=io.BytesIO(payload + suffix),
            content_type="application/json",
            headers={"Origin": "http://localhost"},
            environ_overrides={"CONTENT_LENGTH": None, "wsgi.input_terminated": True},
        )
        assert response.status_code == expected, response.json
        if expected == 200:
            assert response.json == {"value": 1}
        else:
            assert response.json["code"] == "PAYLOAD_TOO_LARGE"
            assert response.json["request_id"] == response.headers["X-Request-ID"]


def test_multipart_keeps_separate_upload_limit(app, client):
    """Multipart bodies can exceed JSON limit but not overall upload cap."""
    import io

    from flask import request

    assert app.config["MAX_CONTENT_LENGTH"] == 512 * 1024 * 1024
    app.config["JSON_PAYLOAD_MAX_SIZE"] = 16
    app.config["MAX_CONTENT_LENGTH"] = 1024

    @app.post("/api/v1/test-upload-limit")
    def upload_endpoint():
        return {"length": len(request.files["file"].read())}

    for length, expected in ((64, 200), (1024, 413)):
        response = client.post(
            "/api/v1/test-upload-limit",
            data={"file": (io.BytesIO(b"x" * length), "test.bin")},
            headers={"Origin": "http://localhost"},
        )
        assert response.status_code == expected
        if expected == 200:
            assert response.json == {"length": length}
        else:
            assert response.json["code"] == "PAYLOAD_TOO_LARGE"
