"""Shared validation for administrator-configured local password policy."""

import json

from litfoundry.api.errors import ApiError


def minimum_password_length(policy: object) -> int:
    """Return a validated minimum without permitting weaker than baseline policy."""
    if not isinstance(policy, dict):
        raise ApiError("VALIDATION_ERROR", 400, "password_policy must be an object")
    minimum = policy.get("min_length", 8)
    if type(minimum) is not int or minimum < 8:
        raise ApiError("VALIDATION_ERROR", 400, "min_length must be an integer of at least 8")
    return minimum


def validate_password(password: object, policy_json: str) -> str:
    """Validate a new password exactly as submitted, never trimming credentials."""
    minimum = minimum_password_length(json.loads(policy_json))
    if not isinstance(password, str) or not password:
        raise ApiError("VALIDATION_ERROR", 400, "Password required")
    if len(password) < minimum:
        raise ApiError("VALIDATION_ERROR", 400, f"Password must be at least {minimum} characters")
    return password
