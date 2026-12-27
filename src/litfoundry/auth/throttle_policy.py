"""Validation of writable and previously persisted authentication throttle policies."""

import json
import logging
from typing import TypedDict, cast

logger = logging.getLogger(__name__)


class EffectiveThrottlePolicy(TypedDict):
    """Complete, validated throttle policy with runtime defaults applied."""

    per_ip_max_attempts: int
    per_identifier_max_attempts: int
    ad_per_identifier_max_attempts: int
    window_minutes: int
    backoff_base_seconds: float
    backoff_max_seconds: float


_DEFAULTS: dict[str, int | float] = {
    "per_ip_max_attempts": 10,
    "per_identifier_max_attempts": 5,
    "ad_per_identifier_max_attempts": 3,
    "window_minutes": 15,
    "backoff_base_seconds": 1.0,
    "backoff_max_seconds": 900,
}
_INTEGER_KEYS = frozenset(
    {
        "per_ip_max_attempts",
        "per_identifier_max_attempts",
        "ad_per_identifier_max_attempts",
        "window_minutes",
    }
)
# Bound counts, datetime offsets, and Retry-After seconds to a safe integer range.
_MAX_VALUE = 2**31 - 1
_MAX_WINDOW_MINUTES = 24 * 60


def _validate_field(key: str, value: object) -> int | float:
    if key not in _DEFAULTS:
        raise ValueError(f"Unknown throttle policy key: {key}")
    if key in _INTEGER_KEYS:
        maximum = _MAX_WINDOW_MINUTES if key == "window_minutes" else _MAX_VALUE
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"{key} must be an integer between 1 and {maximum}")
        return value
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 < value <= _MAX_VALUE
    ):
        raise ValueError(f"{key} must be a finite positive number up to {_MAX_VALUE}")
    return value


def validate_throttle_policy(value: object) -> EffectiveThrottlePolicy:
    """Require valid known fields and check cross-field constraints with defaults."""
    if not isinstance(value, dict):
        raise ValueError("throttle_policy must be a JSON object")
    effective = dict(_DEFAULTS)
    for key, item in value.items():
        effective[key] = _validate_field(key, item)
    if effective["backoff_max_seconds"] < effective["backoff_base_seconds"]:
        raise ValueError("backoff_max_seconds must not be below backoff_base_seconds")
    return cast(EffectiveThrottlePolicy, effective)


def load_throttle_policy(raw: str) -> EffectiveThrottlePolicy:
    """Recover invalid historic fields with safe defaults without disabling throttling.

    This permits an administrator to repair settings stored before validation was
    introduced. Unknown keys are ignored; valid settings remain effective.
    """
    effective = dict(_DEFAULTS)
    malformed = False
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        value = None
    if isinstance(value, dict):
        for key, item in value.items():
            try:
                effective[key] = _validate_field(key, item)
            except ValueError:
                malformed = True
    else:
        malformed = True
    if effective["backoff_max_seconds"] < effective["backoff_base_seconds"]:
        effective["backoff_base_seconds"] = _DEFAULTS["backoff_base_seconds"]
        effective["backoff_max_seconds"] = _DEFAULTS["backoff_max_seconds"]
        malformed = True
    if malformed:
        logger.warning(
            "Invalid persisted throttle policy; using validated settings and defaults. "
            "Administrator must save a valid policy."
        )
    return cast(EffectiveThrottlePolicy, effective)
