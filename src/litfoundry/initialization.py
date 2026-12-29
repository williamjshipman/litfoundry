"""Data root initialization."""

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from litfoundry.auth import bootstrap
from litfoundry.catalog import BootstrapToken, User, create_catalog_engine, run_alembic_upgrade
from litfoundry.config import Config
from litfoundry.filesystem import apply_permissions
from litfoundry.secrets import SecretManager
from litfoundry.status import (
    get_catalogue_schema_version,
    get_expected_catalogue_schema_version,
)


def initialize_data_root(root: Path, recreate: bool = False) -> None:
    """Initialize a new LitFoundry data root.

    Args:
        root: Path to the data root
        recreate: If True, skip initialization if the root already exists

    Raises:
        ValueError: If the path is unsafe or on a network filesystem
        OSError: If initialization fails

    """
    # Validate the root path
    Config.validate_data_root(root)

    # Check if already initialized (look for marker file)
    initialized_marker = root / ".initialized"
    if initialized_marker.exists():
        if not recreate:
            # Already initialized, idempotent
            return
        # Recreate: continue with initialization

    # Create directory structure
    root.mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(exist_ok=True)
    (root / "secret_material").mkdir(exist_ok=True)
    (root / "projects").mkdir(exist_ok=True)
    (root / "trash").mkdir(exist_ok=True)
    (root / "backup_staging").mkdir(exist_ok=True)

    # Apply restrictive permissions to data root and subdirectories
    apply_permissions(root)

    # Create and initialize secrets (master key and session signing key)
    secret_manager = SecretManager(root / "secret_material")
    secret_manager.ensure_keys_exist()

    catalog_path = root / "catalog.sqlite"
    _complete_catalogue(catalog_path)
    _issue_bootstrap_token(root, catalog_path)

    # Mark initialization complete only now: init does nothing once this exists
    initialized_marker.touch()


def _complete_catalogue(catalog_path: Path) -> None:
    """Create the catalogue, or finish one that an interrupted run left behind."""
    expected = get_expected_catalogue_schema_version()
    current = get_catalogue_schema_version(catalog_path) if catalog_path.exists() else 0
    if current == expected:
        return
    if current and _has_users(catalog_path):
        raise OSError(
            f"The catalogue is in use at schema v{current}, but v{expected} is needed. "
            "Run litfoundry migrate, which makes a backup first."
        )
    try:
        run_alembic_upgrade(catalog_path, "001_baseline")
        engine = create_catalog_engine(catalog_path)
        try:
            # One transaction: a crash must not leave half of a migration applied.
            with engine.begin() as connection:
                connection.execute(text("BEGIN IMMEDIATE"))
                run_alembic_upgrade(catalog_path, "head", connection=connection)
        finally:
            engine.dispose()
    except Exception as e:
        raise OSError(f"Failed to initialize catalogue: {e}") from e


def _has_users(catalog_path: Path) -> bool:
    engine = create_catalog_engine(catalog_path)
    try:
        with engine.connect() as connection:
            return "users" in inspect(connection).get_table_names() and bool(
                connection.execute(text("SELECT EXISTS(SELECT 1 FROM users)")).scalar()
            )
    finally:
        engine.dispose()


def _issue_bootstrap_token(root: Path, catalog_path: Path) -> None:
    """Create the first-run setup token, unless setup was already completed."""
    engine = create_catalog_engine(catalog_path)
    try:
        with Session(engine) as session:
            if session.query(User).filter_by(role="admin").first() is not None:
                return
            # Setup accepts one token, so an interrupted run's must not remain.
            session.query(BootstrapToken).filter_by(consumed_at=None).delete()
            token = bootstrap.generate_bootstrap_token()
            session.add(
                BootstrapToken(
                    token_hash=bootstrap.hash_bootstrap_token(token),
                    expires_at=bootstrap.get_bootstrap_token_expiry_time(
                        datetime.now(timezone.utc)
                    ),
                    consumed_at=None,
                )
            )
            bootstrap.write_bootstrap_token_file(root, token)
            session.commit()
    except Exception as e:
        raise OSError(f"Could not create the bootstrap token: {e}") from e
    finally:
        engine.dispose()

    print(f"\n{'=' * 60}")
    print("Bootstrap Token (valid for 30 minutes):")
    print(f"{token}")
    print(f"{'=' * 60}\n")
    print(f"Token saved to: {root / 'bootstrap-token.txt'}")
    print("Use this token to complete setup at: /setup")


def reinitialize_data_root(root: Path) -> None:
    """Re-initialize an existing data root (idempotent)."""
    initialize_data_root(root, recreate=False)
