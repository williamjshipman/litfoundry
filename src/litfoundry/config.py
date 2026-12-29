"""Configuration loader for LitFoundry."""

import os
import re
import sys
from datetime import timedelta
from pathlib import Path
from typing import ClassVar


class Config:
    """LitFoundry configuration with platform defaults."""

    LITFOUNDRY_DATA_ROOT: str | None = None
    LITFOUNDRY_RUN_MODE: str | None = None  # server | workstation (must be explicit)
    LITFOUNDRY_PORT: int = 5080
    LITFOUNDRY_TRUSTED_PROXIES: str = ""
    LITFOUNDRY_ALLOWED_HOSTS: str = "localhost,127.0.0.1"
    LITFOUNDRY_CORS_ORIGINS: str = ""
    LITFOUNDRY_CATALOG_PATH: str | None = None
    LITFOUNDRY_TRASH_RETENTION_DAYS: str | None = None  # unset keeps trash forever

    # Process names
    LITFOUNDRY_SERVER_PROCESS_NAME: ClassVar[str] = "litfoundry-server"
    LITFOUNDRY_WORKER_PROCESS_NAME: ClassVar[str] = "litfoundry-worker"

    @classmethod
    def load_from_env(cls) -> "Config":
        """Load configuration from environment variables."""
        config = cls()

        # Load LITFOUNDRY_* prefixed variables
        for key in dir(config):
            if key.startswith("LITFOUNDRY_") and not key.endswith(("_PROCESS_NAME",)):
                env_value = os.getenv(key)
                if env_value is not None:
                    # Type conversion for known types
                    if key == "LITFOUNDRY_PORT":
                        try:
                            setattr(config, key, int(env_value))
                        except ValueError:
                            pass  # Keep default if conversion fails
                    else:
                        setattr(config, key, env_value)

        return config

    @classmethod
    def trash_retention(cls) -> timedelta | None:
        """Return how long trashed projects are kept, or None to keep them.

        Raises:
            ValueError: If the setting is not a positive whole number of days

        """
        value = cls.load_from_env().LITFOUNDRY_TRASH_RETENTION_DAYS
        if value is None or not value.strip():
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,4}", value.strip()):
            raise ValueError("LITFOUNDRY_TRASH_RETENTION_DAYS must be a whole number of days")
        return timedelta(days=int(value))

    @staticmethod
    def get_default_data_root() -> Path:
        """Get the default data root for the current platform."""
        if sys.platform == "win32":
            # Windows: %PROGRAMDATA%\LitFoundry
            programdata = os.getenv("PROGRAMDATA")
            if not programdata:
                programdata = "C:\\ProgramData"
            return Path(programdata) / "LitFoundry"
        elif sys.platform == "darwin":
            # macOS: Check for system-wide or user-scoped location
            # System-wide (preferred for service mode): /Library/Application Support/LitFoundry
            # User-scoped (for development): ~/Library/Application Support/LitFoundry
            # Use system-wide by default; applications can override via LITFOUNDRY_DATA_ROOT
            system_root = Path("/Library/Application Support/LitFoundry")
            if system_root.exists():
                # Use system-wide if it exists
                return system_root

            # Check if running as root (system-wide installation)
            try:
                if os.geteuid() == 0:
                    return system_root
            except AttributeError:
                # os.geteuid not available (shouldn't happen on macOS, but be safe)
                pass

            # Fall back to user-scoped for non-root development
            return Path.home() / "Library" / "Application Support" / "LitFoundry"
        else:
            # Linux and others: /var/lib/litfoundry
            return Path("/var/lib/litfoundry")

    @staticmethod
    def validate_data_root(root: Path) -> None:
        """Validate that the data root is safe to use."""
        from litfoundry.filesystem import check_network_filesystem, check_path_safety

        check_path_safety(root)
        check_network_filesystem(root)

    def to_dict(self) -> dict:
        """Convert configuration to dictionary."""
        result = {}
        for key in dir(self):
            if key.startswith("LITFOUNDRY_") and not key.endswith(("_PROCESS_NAME",)):
                result[key] = getattr(self, key)
        return result
