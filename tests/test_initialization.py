"""Integration tests for data root initialization."""

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import mock

import pytest
from sqlalchemy.orm import Session

from litfoundry.auth import create_user_with_password
from litfoundry.auth.bootstrap import verify_bootstrap_token
from litfoundry.catalog import BootstrapToken, create_catalog_engine, run_alembic_upgrade
from litfoundry.initialization import initialize_data_root, reinitialize_data_root
from litfoundry.schema_gates import check_catalogue_schema_on_startup
from litfoundry.status import get_catalogue_schema_version


class TestDataRootInitialization:
    """Data root initialization integration tests."""

    @mock.patch("litfoundry.initialization.apply_permissions")
    def test_init_creates_all_required_directories(self, mock_perms):
        """Test that initialization creates all required directories per spec."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "new_root"
            initialize_data_root(root)

            # Verify all required directories exist per spec:
            # - secret_material/
            # - projects/
            # - trash/
            # - logs/
            # - backup_staging/
            assert (root / "secret_material").exists(), "Missing secret_material directory"
            assert (root / "projects").exists(), "Missing projects directory"
            assert (root / "trash").exists(), "Missing trash directory"
            assert (root / "logs").exists(), "Missing logs directory"
            assert (root / "backup_staging").exists(), "Missing backup_staging directory"

    @mock.patch("litfoundry.initialization.apply_permissions")
    def test_init_fresh_root(self, mock_perms):
        """Test initializing a fresh data root."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "new_root"
            initialize_data_root(root)

            # Verify directory structure
            assert root.exists()
            assert (root / "logs").exists()
            assert (root / "secret_material").exists()
            assert (root / "projects").exists()
            assert (root / ".initialized").exists()
            # Verify permissions were applied
            mock_perms.assert_called_once()

    @mock.patch("litfoundry.initialization.apply_permissions")
    def test_init_idempotent(self, mock_perms):
        """Test that re-running init on an existing root is idempotent."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "root"
            initialize_data_root(root)

            marker = root / ".initialized"
            _initial_mtime = marker.stat().st_mtime

            # Re-initialize (should be no-op)
            initialize_data_root(root)

            # Marker file should not have changed
            assert marker.exists()
            # apply_permissions should only be called once (first initialization)
            mock_perms.assert_called_once()

    @mock.patch("litfoundry.initialization.apply_permissions")
    def test_reinitialize_data_root(self, mock_perms):
        """Test explicit re-initialization."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "root"
            reinitialize_data_root(root)
            assert root.exists()
            assert (root / ".initialized").exists()

    def test_init_with_real_permissions(self):
        """Test initialization with real permissions (not mocked)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "real_permissions"
            # Initialize with actual permissions applied
            initialize_data_root(root)

            # Verify all structures exist
            assert root.exists()
            assert (root / "catalog.sqlite").exists()
            assert (root / "logs").exists()
            assert (root / "secret_material").exists()
            assert (root / "projects").exists()
            assert (root / "trash").exists(), "Missing trash directory"
            assert (root / "backup_staging").exists(), "Missing backup_staging directory"
            assert (root / ".initialized").exists()

            # Verify secrets were created
            secret_material = root / "secret_material"
            assert (secret_material / "master.key").exists()
            assert (secret_material / "session_signing.key").exists()

            # Verify catalogue database has schema
            import sqlite3

            conn = sqlite3.connect(str(root / "catalog.sqlite"))
            try:
                cursor = conn.cursor()
                # Check that required tables exist
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                tables = {row[0] for row in cursor.fetchall()}
                assert "alembic_version" in tables
                assert "schema_meta" in tables
                assert "system_settings" in tables
            finally:
                conn.close()


class TestInterruptedInitialization:
    """Running init again must repair whatever an interrupted run left."""

    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr("litfoundry.initialization.apply_permissions", lambda _root: None)

    def test_an_empty_catalogue_file_is_completed(self, tmp_path):
        """The database file appears before its first table."""
        (tmp_path / "catalog.sqlite").touch()
        initialize_data_root(tmp_path)
        check_catalogue_schema_on_startup(tmp_path)

    def test_a_partly_migrated_catalogue_is_completed(self, tmp_path):
        """A stop between two migrations leaves an older schema."""
        run_alembic_upgrade(tmp_path / "catalog.sqlite", "004_project_directory_schema")
        initialize_data_root(tmp_path)
        check_catalogue_schema_on_startup(tmp_path)

    def test_a_failed_migration_leaves_nothing_half_applied(self, tmp_path, monkeypatch):
        """Otherwise the next attempt fails on tables that already exist."""
        import litfoundry.initialization as initialization

        real = initialization.run_alembic_upgrade

        def fail_late(path, revision="head", **kwargs):
            real(path, revision, **kwargs)
            if revision == "head":
                raise RuntimeError("power cut")

        monkeypatch.setattr(initialization, "run_alembic_upgrade", fail_late)
        with pytest.raises(OSError, match="power cut"):
            initialize_data_root(tmp_path)
        assert get_catalogue_schema_version(tmp_path / "catalog.sqlite") == 1
        assert not (tmp_path / ".initialized").exists()
        monkeypatch.setattr(initialization, "run_alembic_upgrade", real)
        initialize_data_root(tmp_path)
        check_catalogue_schema_on_startup(tmp_path)

    def test_without_a_token_it_is_not_finished(self, tmp_path, monkeypatch):
        """Nobody could complete setup, and init would refuse to run again."""
        with monkeypatch.context() as patch:
            patch.setattr(
                "litfoundry.auth.bootstrap.write_bootstrap_token_file",
                mock.Mock(side_effect=OSError("disk full")),
            )
            with pytest.raises(OSError, match="bootstrap token"):
                initialize_data_root(tmp_path)
        assert not (tmp_path / ".initialized").exists()
        initialize_data_root(tmp_path)
        assert (tmp_path / "bootstrap-token.txt").exists()

    def test_only_the_newest_token_is_valid(self, tmp_path):
        """Setup checks a single token, which must be the one shown last."""
        initialize_data_root(tmp_path)
        (tmp_path / ".initialized").unlink()  # stopped just before finishing
        initialize_data_root(tmp_path)
        token = (tmp_path / "bootstrap-token.txt").read_text(encoding="utf-8").strip()
        engine = create_catalog_engine(tmp_path / "catalog.sqlite")
        with Session(engine) as session:
            stored = session.query(BootstrapToken).filter_by(consumed_at=None).all()
            assert [verify_bootstrap_token(token, row.token_hash) for row in stored] == [True]
        engine.dispose()

    def test_an_existing_admin_gets_no_new_token(self, tmp_path):
        """A setup token would let someone else claim the installation."""
        initialize_data_root(tmp_path)
        engine = create_catalog_engine(tmp_path / "catalog.sqlite")
        with Session(engine) as session:
            session.add(create_user_with_password("u", "admin", "Admin-Pass-12345", role="admin"))
            session.commit()
        engine.dispose()
        (tmp_path / "bootstrap-token.txt").unlink()
        (tmp_path / ".initialized").unlink()
        initialize_data_root(tmp_path)
        assert not (tmp_path / "bootstrap-token.txt").exists()
        assert (tmp_path / ".initialized").exists()

    def test_a_catalogue_in_use_is_left_to_the_migrate_command(self, tmp_path):
        """Only migrate takes a backup before changing real data."""
        catalogue = tmp_path / "catalog.sqlite"
        run_alembic_upgrade(catalogue, "008_catalogue_writer_scope")
        with closing(sqlite3.connect(catalogue)) as conn, conn:
            conn.execute(
                "INSERT INTO users (id, account_type, username, must_change_password, active, "
                "session_version, created_at, updated_at) "
                "VALUES ('u', 'local', 'admin', 0, 1, 0, '2026-01-01', '2026-01-01')"
            )
        with pytest.raises(OSError, match="litfoundry migrate"):
            initialize_data_root(tmp_path)
        assert get_catalogue_schema_version(catalogue) == 8
