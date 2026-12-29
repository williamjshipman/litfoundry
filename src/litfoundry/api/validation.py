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


def string_list_field(data: dict[str, Any], field: str, *, allow_empty: bool = True) -> list[str]:
    """Require a JSON array of non-blank strings, preserving each value."""
    value = data.get(field)
    if (
        not isinstance(value, list)
        or (not allow_empty and not value)
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        description = "an array of non-blank strings"
        if not allow_empty:
            description = "a non-empty array of non-blank strings"
        raise ApiError("VALIDATION_ERROR", 400, f"{field} must be {description}")
    return value


def integer_field(data: dict[str, Any], field: str, *, minimum: int, maximum: int) -> int:
    """Require a JSON integer in a bounded range, excluding booleans."""
    value = data.get(field)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ApiError(
            "VALIDATION_ERROR",
            400,
            f"{field} must be an integer between {minimum} and {maximum}",
        )
    return value
