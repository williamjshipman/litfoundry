"""Real catalogue migration and write-barrier regression tests."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from litfoundry.catalog import create_catalog_engine, run_alembic_upgrade
from litfoundry.cli import main
from litfoundry.jobs.write import BarrierFrozen, BarrierState, WriteCoordinator
from litfoundry.status import get_catalogue_schema_version, get_expected_catalogue_schema_version


def run_migrate(root, *args):
    """Invoke the actual Click entry point."""
    return CliRunner().invoke(main, ["migrate", "--data-root", str(root), *args])


def test_cli_migrates_007_and_blocks_writers(tmp_path, monkeypatch):
    """Exercise actual upgrade and assert the same barrier used by application writers."""
    path = tmp_path / "catalog.sqlite"
    run_alembic_upgrade(path, "007_add_barrier_schema")
    engine = create_catalog_engine(path)
    coordinator = WriteCoordinator(engine)
    monkeypatch.setattr("litfoundry.jobs.write.BARRIER_WAIT_TIMEOUT_SECONDS", 0.05)

    from litfoundry.project_migrations import backup_database

    def checked_backup(path, backup_dir, backup_name):
        assert coordinator._get_barrier_state()["state"] == BarrierState.FROZEN
        with pytest.raises(BarrierFrozen), coordinator.write_unit():
            pytest.fail("Migration admitted an application writer")
        with pytest.raises(RuntimeError, match="held by"):
            coordinator.acquire_system_lease("maintenance", "another")
        return backup_database(path, backup_dir, backup_name)

    monkeypatch.setattr("litfoundry.project_migrations.backup_database", checked_backup)
    result = run_migrate(tmp_path)
    assert result.exit_code == 0, result.output
    assert get_catalogue_schema_version(path) == get_expected_catalogue_schema_version()
    backup = next(tmp_path.glob("backup_staging/*/catalog_backup.sqlite"))
    assert get_catalogue_schema_version(backup) == 7
    assert coordinator._get_barrier_state()["state"] == BarrierState.RELEASED
    with coordinator.write_unit():
        pass
    assert not (tmp_path / ".migration-lock").exists()


def test_cli_refuses_undrained_writer(app, monkeypatch):
    """No backup or DDL may occur until active writers leave."""
    root = Path(app.config["DATA_ROOT"])
    coordinator = app.config["write_coordinator"]
    original = WriteCoordinator.freeze_barrier

    def short_drain(self, owner, token):
        return original(self, owner, token, drain_timeout=0)

    monkeypatch.setattr(WriteCoordinator, "freeze_barrier", short_drain)
    with coordinator.write_unit():
        result = run_migrate(root)
        assert result.exit_code != 0
        assert "Could not drain active writers" in result.output
        assert not list(root.glob("backup_staging/*/catalog_backup.sqlite"))
    assert coordinator._get_barrier_state()["state"] == BarrierState.RELEASED


def test_cli_rolls_back_catalogue_after_migration_failure(tmp_path, monkeypatch):
    """Roll back DDL without discarding exempt audit writes committed after backup."""
    path = tmp_path / "catalog.sqlite"
    run_alembic_upgrade(path, "007_add_barrier_schema")
    engine = create_catalog_engine(path)
    coordinator = WriteCoordinator(engine)

    from litfoundry.project_migrations import backup_database

    def backup_then_operational_write(path, backup_dir, backup_name):
        backup = backup_database(path, backup_dir, backup_name)
        with engine.begin() as conn:
            conn.execute(
                text("""
                INSERT INTO audit_events (id, action, resource_type, status, created_at)
                VALUES ('after-backup', 'login', 'user', 'success', CURRENT_TIMESTAMP)
            """)
            )
        return backup

    def failing_upgrade(path, target, *, connection):
        run_alembic_upgrade(path, target, connection=connection)
        connection.execute(text("CREATE TABLE erroneous_change (id INTEGER)"))
        raise RuntimeError("Injected migration failure")

    monkeypatch.setattr(
        "litfoundry.project_migrations.backup_database", backup_then_operational_write
    )
    monkeypatch.setattr("litfoundry.catalog.run_alembic_upgrade", failing_upgrade)
    # Keep a separate open catalogue connection across the rollback (Windows).
    with engine.connect() as reader:
        assert reader.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one() == 0
        result = run_migrate(tmp_path)
        assert result.exit_code != 0, result.output
        assert "transaction rolled back" in result.output
        assert reader.execute(text("SELECT id FROM audit_events")).scalar_one() == "after-backup"

    assert get_catalogue_schema_version(path) == 7
    with closing(sqlite3.connect(path)) as conn:
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='erroneous_change'").fetchone()
            is None
        )
    assert coordinator._get_barrier_state()["state"] == BarrierState.RELEASED


def test_cli_pre_barrier_schema_requires_offline(tmp_path):
    """Require explicit confirmation that older non-cooperating processes are stopped."""
    path = tmp_path / "catalog.sqlite"
    run_alembic_upgrade(path, "006_background_jobs_schema")
    rejected = run_migrate(tmp_path)
    assert rejected.exit_code != 0
    assert "--offline" in rejected.output
    assert get_catalogue_schema_version(path) == 6
    permitted = run_migrate(tmp_path, "--offline")
    assert permitted.exit_code == 0, permitted.output
    assert get_catalogue_schema_version(path) == get_expected_catalogue_schema_version()


def test_cli_project_failure_restores_and_other_projects_upgrade(
    app, client, admin_user_local, monkeypatch
):
    """A failing project restores its consistent copy; another project still upgrades."""
    from litfoundry.project_migrations import (
        get_project_schema_version,
        run_alembic_upgrade_project,
    )
    from tests.conftest import create_test_project

    root = Path(app.config["DATA_ROOT"])
    coordinator = app.config["write_coordinator"]
    engine = coordinator.catalog_engine
    ids = [create_test_project(engine, admin_user_local.id) for _ in range(2)]
    for project_id in ids:
        path = root / "projects" / project_id
        path.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path / "project.sqlite")) as conn:
            conn.execute("CREATE TABLE original_data (value INTEGER)")
            conn.execute("INSERT INTO original_data VALUES (123)")
            conn.commit()
    with engine.begin() as conn:
        conn.execute(text("UPDATE project_directory SET project_schema_version=0"))

    def checked_upgrade(path, target):
        assert coordinator._get_barrier_state()["state"] == BarrierState.FROZEN
        response = client.post(
            "/api/v1/projects",
            json={"title": "Disallowed during migration"},
            headers={
                "Origin": "http://localhost",
                "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
            },
        )
        assert response.status_code == 503
        run_alembic_upgrade_project(path, target)
        if path.name == ids[0]:
            raise RuntimeError("Injected project migration failure")

    monkeypatch.setattr(
        "litfoundry.project_migrations.run_alembic_upgrade_project", checked_upgrade
    )
    monkeypatch.setattr("litfoundry.jobs.write.BARRIER_WAIT_TIMEOUT_SECONDS", 0.05)
    result = run_migrate(root)
    assert result.exit_code != 0
    assert "restored from backup" in result.output
    assert get_project_schema_version(root / "projects" / ids[0]) == 0
    assert get_project_schema_version(root / "projects" / ids[1]) == 1
    with closing(sqlite3.connect(root / "projects" / ids[0] / "project.sqlite")) as conn:
        assert conn.execute("SELECT value FROM original_data").fetchone() == (123,)
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='project_info'").fetchone()
            is None
        )
    with engine.connect() as conn:
        versions = dict(
            conn.execute(text("SELECT id, project_schema_version FROM project_directory")).all()
        )
        assert versions[ids[0]] == 0 and versions[ids[1]] == 1
    readiness = client.get("/api/v1/health/ready")
    assert readiness.status_code == 200
    migrations = readiness.json["migrations"]
    assert migrations["project_versions"] == {"0": 1, "1": 1}
    assert migrations["last_run"]["status"] == "project_failed"
    assert migrations["last_run"]["failed_projects"] == [ids[0]]

    assert coordinator._get_barrier_state()["state"] == BarrierState.RELEASED


def test_programmatic_migrations_preserve_logging_configuration(tmp_path):
    """Provisioning or upgrading databases must not replace application log handlers."""
    import logging

    from litfoundry.project_migrations import run_alembic_upgrade_project

    logger = logging.getLogger("litfoundry.migration-regression")
    handler = logging.NullHandler()
    logger.addHandler(handler)
    root_handlers = list(logging.getLogger().handlers)
    try:
        run_alembic_upgrade(tmp_path / "catalog.sqlite", "head")
        run_alembic_upgrade_project(tmp_path / "project", "head")
        assert not logger.disabled
        assert handler in logger.handlers
        assert logging.getLogger().handlers == root_handlers
    finally:
        logger.removeHandler(handler)
