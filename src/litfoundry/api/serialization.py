"""JSON serialization and validation helpers."""

import json
import uuid
from datetime import datetime, timezone
from typing import Any

import dateutil.parser
from flask.json.provider import DefaultJSONProvider


class LitFoundryJSONEncoder(json.JSONEncoder):
    """JSON encoder for LitFoundry objects."""

    def default(self, o: Any) -> Any:
        """Encode UUIDs and datetimes."""
        if isinstance(o, uuid.UUID):
            return str(o)
        if isinstance(o, datetime):
            return serialize_datetime(o)
        return super().default(o)


class LitFoundryJSONProvider(DefaultJSONProvider):
    """Flask 3 JSON provider for the API serialization convention."""

    @staticmethod
    def default(o: Any) -> Any:
        """Encode UUIDs and datetimes, preserving Flask defaults otherwise."""
        if isinstance(o, uuid.UUID):
            return serialize_uuid(o)
        if isinstance(o, datetime):
            return serialize_datetime(o)
        return DefaultJSONProvider.default(o)


def serialize_uuid(u: uuid.UUID) -> str:
    """Serialize a UUID to string."""
    return str(u)


def serialize_datetime(dt: datetime) -> str:
    """Serialize a datetime to UTC ISO-8601 with Z suffix."""
    if dt.tzinfo is None:
        # Assume UTC if no tzinfo
        dt = dt.replace(tzinfo=timezone.utc)
    iso = dt.astimezone(timezone.utc).isoformat()
    # Convert +00:00 to Z
    return iso.replace("+00:00", "Z")


def parse_datetime(dt_str: str) -> datetime:
    """Parse an ISO-8601 datetime string (may have Z suffix)."""
    return dateutil.parser.isoparse(dt_str)
