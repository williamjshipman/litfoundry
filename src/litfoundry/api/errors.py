"""API error handling and standard error codes."""

import logging
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Optional

from flask import Response, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

logger = logging.getLogger(__name__)


# Error code registry with fixed HTTP statuses
ERROR_CODES = {
    "VALIDATION_ERROR": 400,
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "AUTH_PROVIDER_DISABLED": 403,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "NOT_ACCEPTABLE": 406,
    "REQUEST_TIMEOUT": 408,
    "CONFLICT": 409,
    "DUPLICATE_SID": 409,
    "AD_IDENTITY_AMBIGUOUS": 409,
    "RECORD_LOCKED": 409,
    "PROJECT_BUSY": 409,
    "QUOTA_EXCEEDED": 409,
    "AUTH_THROTTLED": 429,
    "RATE_LIMITED": 429,
    "GONE": 410,
    "LENGTH_REQUIRED": 411,
    "PRECONDITION_FAILED": 412,
    "URI_TOO_LONG": 414,
    "UNSUPPORTED_MEDIA_TYPE": 415,
    "REQUESTED_RANGE_NOT_SATISFIABLE": 416,
    "EXPECTATION_FAILED": 417,
    "IM_A_TEAPOT": 418,
    "MISDIRECTED_REQUEST": 421,
    "UNPROCESSABLE_ENTITY": 422,
    "LOCKED": 423,
    "FAILED_DEPENDENCY": 424,
    "PRECONDITION_REQUIRED": 428,
    "REQUEST_HEADER_FIELDS_TOO_LARGE": 431,
    "UNAVAILABLE_FOR_LEGAL_REASONS": 451,
    "PAYLOAD_TOO_LARGE": 413,
    "MAINTENANCE_IN_PROGRESS": 503,
    "DIRECTORY_UNAVAILABLE": 503,
    "INTERNAL_ERROR": 500,
    "NOT_IMPLEMENTED": 501,
    "BAD_GATEWAY": 502,
    "GATEWAY_TIMEOUT": 504,
    "HTTP_VERSION_NOT_SUPPORTED": 505,
}


@dataclass
class ApiError(Exception):
    """Structured API error with code, status, message and optional details."""

    code: str
    status: int
    message: str
    details: dict[str, Any]

    def __init__(
        self,
        code: str,
        status: int,
        message: str,
        details: Optional[dict[str, Any]] = None,
    ):
        """Initialize an API error with its code, status, message and optional details."""
        self.code = code
        self.status = status
        self.message = message
        self.details = details or {}
        super().__init__(message)

    def to_dict(self, request_id: str) -> dict[str, Any]:
        """Convert to JSON-serializable dict with request_id."""
        result: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "request_id": request_id,
        }
        if self.details:
            result["details"] = self.details
        return result


def catalogue_unavailable_error() -> ApiError:
    """Return the standard error when the catalogue has not been initialized."""
    return ApiError(
        code="MAINTENANCE_IN_PROGRESS",
        status=503,
        message="Catalogue database is not initialized. Run 'litfoundry init' first.",
    )


def get_or_create_request_id() -> str:
    """Get or create a unique request ID for this request."""
    request_id = getattr(request, "request_id", None)
    if not isinstance(request_id, str):
        request_id = str(uuid.uuid4())
        setattr(request, "request_id", request_id)
    return request_id


def handle_api_error(error: ApiError) -> Response:
    """Handle an ApiError and return JSON response."""
    request_id = get_or_create_request_id()
    response = jsonify(error.to_dict(request_id))
    response.status_code = error.status
    response.headers["X-Request-ID"] = request_id

    # Add Retry-After header for throttled responses
    if error.code == "AUTH_THROTTLED" and error.details.get("retry_after_seconds"):
        response.headers["Retry-After"] = str(error.details["retry_after_seconds"])

    return response


def handle_unexpected_exception(error: Exception) -> Response:
    """Handle unexpected exceptions as INTERNAL_ERROR."""
    request_id = get_or_create_request_id()

    # Log the full exception for debugging
    logger.exception("Unexpected exception: %s", str(error), extra={"request_id": request_id})

    # Return generic error to client (no stack trace, no details)
    api_error = ApiError(
        code="INTERNAL_ERROR",
        status=500,
        message="An internal error occurred. Please contact the administrator.",
    )
    response = jsonify(api_error.to_dict(request_id))
    response.status_code = 500
    response.headers["X-Request-ID"] = request_id
    return response


def handle_http_exception(error: HTTPException) -> Response:
    """Produce an API envelope without discarding HTTP protocol headers."""
    response = current_app.make_response(error.get_response(request.environ))
    status = response.status_code
    # A custom response or route redirect may not be an error at all.
    if status < 400:
        return response
    preferred_codes = {
        400: "VALIDATION_ERROR",
        401: "UNAUTHENTICATED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        413: "PAYLOAD_TOO_LARGE",
        429: "RATE_LIMITED",
        500: "INTERNAL_ERROR",
        503: "MAINTENANCE_IN_PROGRESS",
    }
    code = preferred_codes.get(status)
    if code is None:
        code = next(
            (
                name
                for name, registered_status in ERROR_CODES.items()
                if status == registered_status
            ),
            f"HTTP_{status}",
        )
    # Descriptions may contain exception details supplied by the application.
    # Return a safe, stable message rather than arbitrary text, even on 4xx.
    messages = {
        400: "Invalid request",
        401: "Authentication required",
        403: "Access forbidden",
        404: "Resource not found",
        413: "Request body exceeds maximum allowed size",
        500: "An internal error occurred. Please contact the administrator.",
    }
    try:
        standard_message = HTTPStatus(status).phrase
    except ValueError:
        standard_message = "HTTP request failed"
    api_error = ApiError(code, status, messages.get(status, standard_message))
    request_id = get_or_create_request_id()
    # Keep Allow, WWW-Authenticate, Retry-After and other original headers.
    response.set_data(jsonify(api_error.to_dict(request_id)).get_data())
    response.content_type = "application/json"
    response.headers["X-Request-ID"] = request_id
    return response


def _is_api_request() -> bool:
    return request.path == "/api/v1" or request.path.startswith("/api/v1/")


def setup_error_handlers(app):
    """Register error handlers with the Flask app."""

    @app.before_request
    def before_request():
        """Assign request_id before processing."""
        get_or_create_request_id()

    @app.after_request
    def after_request(response: Response) -> Response:
        """Add X-Request-ID header to every response."""
        request_id = get_or_create_request_id()
        response.headers["X-Request-ID"] = request_id
        return response

    @app.errorhandler(ApiError)
    def handle_api_error_handler(error: ApiError) -> Response:
        """Handle ApiError exceptions."""
        return handle_api_error(error)

    @app.errorhandler(400)
    def handle_400(error):
        """Handle 400 Bad Request (validation)."""
        if _is_api_request() and isinstance(error, HTTPException):
            return handle_http_exception(error)
        _request_id = get_or_create_request_id()
        api_error = ApiError(
            code="VALIDATION_ERROR",
            status=400,
            message=str(error.description) if hasattr(error, "description") else "Invalid request",
        )
        return handle_api_error(api_error)

    @app.errorhandler(404)
    def handle_404(error):
        """Handle 404 Not Found."""
        if _is_api_request() and isinstance(error, HTTPException):
            return handle_http_exception(error)
        _request_id = get_or_create_request_id()
        api_error = ApiError(
            code="NOT_FOUND",
            status=404,
            message="Resource not found",
        )
        return handle_api_error(api_error)

    @app.errorhandler(413)
    def handle_413(error):
        """Handle 413 Payload Too Large."""
        if _is_api_request() and isinstance(error, HTTPException):
            return handle_http_exception(error)
        _request_id = get_or_create_request_id()
        api_error = ApiError(
            code="PAYLOAD_TOO_LARGE",
            status=413,
            message="Request body exceeds maximum allowed size",
        )
        return handle_api_error(api_error)

    @app.errorhandler(Exception)
    def handle_exception(error: Exception) -> Response | HTTPException:
        """Handle unexpected exceptions."""
        if isinstance(error, HTTPException):
            return handle_http_exception(error) if _is_api_request() else error
        return handle_unexpected_exception(error)
