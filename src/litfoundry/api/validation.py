"""Shared JSON object and string-field input validation."""

from typing import Any

from flask import request
from werkzeug.exceptions import BadRequest, UnsupportedMediaType

from litfoundry.api.errors import ApiError


def require_object(value: Any, field: str) -> dict[str, Any]:
    """Reject arrays, null, numbers and other non-object values."""
    if not isinstance(value, dict):
        raise ApiError("VALIDATION_ERROR", 400, f"{field} must be a JSON object")
    return value


def json_object() -> dict[str, Any]:
    """Parse an object-shaped JSON request, returning structured input errors."""
    try:
        value = request.get_json()
    except (BadRequest, UnsupportedMediaType) as exc:
        raise ApiError("VALIDATION_ERROR", 400, "Request body must be a JSON object") from exc
    return require_object(value, "Request body")


def string_field(data: dict[str, Any], field: str, default: str = "") -> str:
    """Require a present value to be a string, preserving it exactly."""
    value = data.get(field, default)
    if not isinstance(value, str):
        raise ApiError("VALIDATION_ERROR", 400, f"{field} must be a string")
    return value
