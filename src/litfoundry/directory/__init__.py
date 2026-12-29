"""Active Directory integration module."""

from litfoundry.directory.client import (
    ALLOWED_ATTRIBUTES,
    DirectoryAmbiguousError,
    DirectoryBindError,
    DirectoryClient,
    DirectoryConnectionError,
    DirectoryEntryNotFoundError,
    DirectorySearchError,
)

__all__ = [
    "DirectoryClient",
    "DirectoryConnectionError",
    "DirectorySearchError",
    "DirectoryBindError",
    "DirectoryAmbiguousError",
    "DirectoryEntryNotFoundError",
    "ALLOWED_ATTRIBUTES",
]
