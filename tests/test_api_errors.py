"""Tests for API error handling."""

from litfoundry.api.errors import ERROR_CODES, ApiError


def test_api_error_to_dict(app_client):
    """Test ApiError.to_dict() includes request_id."""
    error = ApiError(
        code="NOT_FOUND",
        status=404,
        message="Resource not found",
    )
    request_id = "test-id-123"
    result = error.to_dict(request_id)

    assert result["code"] == "NOT_FOUND"
    assert result["message"] == "Resource not found"
    assert result["request_id"] == "test-id-123"


def test_api_error_with_details(app_client):
    """Test ApiError includes details when provided."""
    error = ApiError(
        code="VALIDATION_ERROR",
        status=400,
        message="Invalid input",
        details={"field": "email", "reason": "invalid format"},
    )
    result = error.to_dict("test-id")

    assert result["details"]["field"] == "email"


def test_error_code_registry():
    """Test all error codes map to valid HTTP statuses."""
    assert ERROR_CODES["VALIDATION_ERROR"] == 400
    assert ERROR_CODES["UNAUTHENTICATED"] == 401
    assert ERROR_CODES["FORBIDDEN"] == 403
    assert ERROR_CODES["NOT_FOUND"] == 404
    assert ERROR_CODES["CONFLICT"] == 409
    assert ERROR_CODES["PAYLOAD_TOO_LARGE"] == 413
    assert ERROR_CODES["INTERNAL_ERROR"] == 500


def test_each_code_maps_to_single_status():
    """Test that each error code maps to exactly one HTTP status."""
    code_to_status = {}
    for code, status in ERROR_CODES.items():
        if code in code_to_status:
            assert code_to_status[code] == status, f"Code {code} maps to multiple statuses"
        else:
            code_to_status[code] = status

    # Verify all codes are accounted for
    assert len(code_to_status) == len(ERROR_CODES)


def test_unexpected_exception_returns_500(client):
    """Test that unexpected exceptions return 500 INTERNAL_ERROR with request_id."""

    @client.application.route("/test-exception")
    def test_exception():
        raise ValueError("Something went wrong")

    response = client.get("/test-exception")

    assert response.status_code == 500
    data = response.get_json()
    assert data["code"] == "INTERNAL_ERROR"
    assert "request_id" in data
    assert data["request_id"] != ""
    # Stack trace should NOT be included
    assert "ValueError" not in data.get("message", "")


def test_x_request_id_header_on_all_responses(client):
    """Test that X-Request-ID header is set on all responses."""

    @client.application.route("/test-ok")
    def test_ok():
        return {"status": "ok"}

    response = client.get("/test-ok")

    assert "X-Request-ID" in response.headers
    assert response.headers["X-Request-ID"] != ""


def test_x_request_id_on_error_response(client):
    """Test that X-Request-ID header is set on error responses."""
    response = client.get("/api/v1/nonexistent")

    assert response.status_code == 404
    assert "X-Request-ID" in response.headers
    assert response.headers["X-Request-ID"] != ""
    data = response.get_json()
    assert data["request_id"] == response.headers["X-Request-ID"]


def test_api_error_handler(client):
    """Test that ApiError is caught and formatted correctly."""

    @client.application.route("/test-api-error")
    def test_api_error():
        raise ApiError(
            code="FORBIDDEN",
            status=403,
            message="Access denied",
        )

    response = client.get("/test-api-error")

    assert response.status_code == 403
    data = response.get_json()
    assert data["code"] == "FORBIDDEN"
    assert data["message"] == "Access denied"
    assert "request_id" in data


def test_request_id_persistence(client):
    """Test that request_id is consistent within a request."""
    response = client.get("/")
    # Get the request_id from the response header
    request_id_1 = response.headers["X-Request-ID"]

    # Make another request and verify it gets a different ID
    response2 = client.get("/")
    request_id_2 = response2.headers["X-Request-ID"]

    # Each request should have its own unique ID
    assert request_id_1 != request_id_2


def test_method_not_allowed_preserves_allow_header(client):
    """A real API route with a wrong method retains its JSON 405 and Allow."""
    response = client.post("/api/v1/health/live", headers={"Origin": "http://localhost"})
    assert response.status_code == 405
    assert response.is_json
    assert response.json["code"] == "METHOD_NOT_ALLOWED"
    assert response.json["request_id"] == response.headers["X-Request-ID"]
    assert "GET" in response.headers["Allow"].split(", ")

    # The SPA catch-all must not turn a wrong method on a POST-only API
    # route into a fake 404 or add GET to its allowed methods.
    response = client.get("/api/v1/auth/login")
    assert response.status_code == 405
    assert response.json["code"] == "METHOD_NOT_ALLOWED"
    assert response.json["request_id"] == response.headers["X-Request-ID"]
    assert "POST" in response.headers["Allow"].split(", ")
    assert "GET" not in response.headers["Allow"].split(", ")
    for method in ("GET", "POST", "PUT"):
        response = client.open(
            "/api/v1/nonexistent", method=method, headers={"Origin": "http://localhost"}
        )
        assert response.status_code == 404
        assert response.json["code"] == "NOT_FOUND"
        assert response.json["request_id"] == response.headers["X-Request-ID"]


def test_http_exceptions_preserve_headers_and_sanitize_description(client):
    """Framework exceptions retain their status, protocol headers and no secrets."""
    from flask import request
    from werkzeug.datastructures import WWWAuthenticate
    from werkzeug.exceptions import TooManyRequests, Unauthorized

    @client.application.route("/api/v1/test-auth-challenge")
    def auth_challenge():
        raise Unauthorized(
            "sensitive /private/file",
            www_authenticate=WWWAuthenticate("Basic", {"realm": "test"}),
        )

    @client.application.route("/api/v1/test-throttle")
    def throttle():
        raise TooManyRequests("sensitive SQL", retry_after=7)

    @client.application.route("/api/v1/test-json-type", methods=["POST"])
    def json_type():
        return request.get_json()

    for path, status, code, headers in (
        (
            "/api/v1/test-auth-challenge",
            401,
            "UNAUTHENTICATED",
            {"WWW-Authenticate": WWWAuthenticate("Basic", {"realm": "test"}).to_header()},
        ),
        ("/api/v1/test-throttle", 429, "RATE_LIMITED", {"Retry-After": "7"}),
    ):
        response = client.get(path)
        assert response.status_code == status
        assert response.is_json and response.json["code"] == code
        assert response.json["request_id"] == response.headers["X-Request-ID"]
        assert "sensitive" not in response.json["message"]
        for key, value in headers.items():
            assert response.headers[key] == value

    response = client.post(
        "/api/v1/test-json-type",
        data="text",
        content_type="text/plain",
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 415
    assert response.json["code"] == "UNSUPPORTED_MEDIA_TYPE"
    assert response.json["request_id"] == response.headers["X-Request-ID"]


def test_non_api_method_not_allowed_retains_html(client):
    """Only the API gains generic JSON exception handling."""
    response = client.post("/", headers={"Origin": "http://localhost"})
    assert response.status_code == 405
    assert response.mimetype == "text/html"
    assert "GET" in response.headers["Allow"].split(", ")


def test_queue_health_denial_is_structured_after_real_login(app, client, db_session):
    """An active ordinary user is denied with the common JSON error envelope."""
    from uuid import uuid4

    from litfoundry.auth import create_user_with_password

    db_session.add(create_user_with_password(str(uuid4()), "operator", "RegularPass123"))
    db_session.commit()
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "operator", "password": "RegularPass123"},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 200, response.json
    response = client.get("/api/v1/jobs/queue/health")
    assert response.status_code == 403
    assert response.json["code"] == "FORBIDDEN"
    assert response.json["message"] == "Admin access required"
    assert response.json["request_id"] == response.headers["X-Request-ID"]
    assert "running_count" not in response.json
