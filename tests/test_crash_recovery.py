"""Recovery after a process dies while it holds a write registration."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from litfoundry.cli import main
from litfoundry.jobs import JobQueue, JobStatus
from litfoundry.jobs.write import WriteCoordinator
from litfoundry.process_lock import ProcessLock
from tests.conftest import create_test_project

# Registers a writer in a real process, then dies without any cleanup.
CRASH = """
import os, sys
from pathlib import Path
from litfoundry.catalog import create_catalog_engine
from litfoundry.jobs.queue import JobQueue
from litfoundry.jobs.write import WriteCoordinator
engine = create_catalog_engine(Path(sys.argv[1]) / "catalog.sqlite", require_existing=True)
if len(sys.argv) > 2:
    queue = JobQueue(engine, "crashed-worker")
    job = queue.claim()
    queue._register_active_writer(job.id, sys.argv[2], "project")
else:
    WriteCoordinator(engine)._register_active_writer("crashed-request")
os._exit(9)
"""


def _crash(app, *args):
    result = subprocess.run(
        [sys.executable, "-c", CRASH, str(app.config["DATA_ROOT"]), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 9, result.stderr


def _engine(app):
    return app.config["write_coordinator"].catalog_engine


def _writers(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT COUNT(*) FROM active_writers")).scalar_one()


def _csrf(client):
    return {
        "Origin": "http://localhost",
        "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
    }


def test_job_killed_mid_write_is_resumed_by_another_worker(app, admin_user_local):
    """A crashed worker's registration must not strand its job or project."""
    engine = _engine(app)
    project_id = create_test_project(engine, admin_user_local.id)
    queue = JobQueue(engine, "second-worker")
    job_id = queue.enqueue(
        "test", admin_user_local.id, project_id, scope_json=json.dumps({"scope": "project"})
    )
    _crash(app, project_id)
    assert _writers(engine) == 1

    # The lease has not expired yet, so the job still belongs to the crashed worker.
    assert queue.claim() is None

    with engine.begin() as conn:
        conn.execute(
            text("UPDATE jobs SET lease_expires_at=:past"),
            {"past": datetime.now(timezone.utc) - timedelta(seconds=1)},
        )
    queue.claim()  # reclaims the lease; the retry may be delayed by backoff
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE jobs SET not_before=:past WHERE status='queued'"),
            {"past": datetime.now(timezone.utc) - timedelta(seconds=1)},
        )
    job = queue.get_job(job_id)
    if job.status == JobStatus.QUEUED:
        job = queue.claim()
    assert job is not None and job.id == job_id and job.lease_owner == "second-worker"
    assert _writers(engine) == 0


@pytest.mark.parametrize("action", ["archive", "delete"])
def test_crashed_request_does_not_block_project_lifecycle(app, client, admin_user_local, action):
    """An abandoned registration on a project must not leave it permanently busy."""
    response = client.post("/api/v1/projects", json={"title": "Crash"}, headers=_csrf(client))
    project_id = response.json["id"]
    _crash(app)
    with _engine(app).begin() as conn:
        conn.execute(text("UPDATE active_writers SET project_id=:id"), {"id": project_id})
    if action == "archive":
        response = client.post(f"/api/v1/projects/{project_id}/archive", headers=_csrf(client))
    else:
        response = client.delete(
            f"/api/v1/projects/{project_id}?confirm=true", headers=_csrf(client)
        )
    assert response.status_code == 200, response.get_json()


def test_migrate_succeeds_after_a_crashed_write(app):
    """Migration must drain a dead process without manual database edits."""
    _crash(app)
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(app.config["DATA_ROOT"])])
    assert result.exit_code == 0, result.output


def test_live_writer_with_expired_lease_is_never_reclaimed(app):
    """Only a dead process may be reclaimed; an expired lease proves nothing."""
    coordinator = app.config["write_coordinator"]
    with coordinator.write_unit():
        with coordinator.catalog_engine.begin() as conn:
            conn.execute(text("UPDATE active_writers SET lease_expires_at='2000-01-01'"))
        assert WriteCoordinator(coordinator.catalog_engine).reclaim_abandoned_writers() == 0
        assert _writers(coordinator.catalog_engine) == 1
    lock_dir = app.config["DATA_ROOT"] / ".writers"
    assert list(lock_dir.iterdir()) == []


def _insert_unowned_writer(engine):
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO active_writers (id, scope, registered_at, lease_expires_at) "
                "VALUES ('legacy', 'project', :now, :now)"
            ),
            {"now": now},
        )


def test_recover_requires_offline_confirmation_and_clears_unowned_state(app):
    """Registrations without an owner lock need the operator's explicit confirmation."""
    root = app.config["DATA_ROOT"]
    engine = _engine(app)
    _insert_unowned_writer(engine)
    owner = "crashed-migration"
    (root / ".migration-lock").write_text(owner, encoding="utf-8")
    coordinator = WriteCoordinator(engine)
    for name in ("maintenance", "write-barrier"):
        token = coordinator.acquire_system_lease(name, owner, 86400)
    coordinator.raise_barrier(owner, token)

    result = CliRunner().invoke(main, ["recover", "--data-root", str(root)])
    assert result.exit_code == 1
    assert "--offline" in result.output
    assert _writers(engine) == 1

    result = CliRunner().invoke(main, ["recover", "--offline", "--data-root", str(root)])
    assert result.exit_code == 0, result.output
    assert _writers(engine) == 0
    assert not (root / ".migration-lock").exists()
    with coordinator.write_unit():
        pass
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(root)])
    assert result.exit_code == 0, result.output


def test_recover_releases_the_leases_of_any_crashed_maintenance(app):
    """A crashed reconcile leaves no migration marker, only its leases."""
    coordinator = WriteCoordinator(_engine(app))
    lease = coordinator.acquire_system_lease("maintenance", "crashed-reconcile", 3600)
    barrier = coordinator.acquire_system_lease("write-barrier", "crashed-reconcile", 3600)
    coordinator.raise_barrier("crashed-reconcile", barrier)
    assert coordinator.freeze_barrier("crashed-reconcile", barrier)
    root = str(app.config["DATA_ROOT"])
    result = CliRunner().invoke(main, ["recover", "--offline", "--data-root", root])
    assert result.exit_code == 0, result.output
    with coordinator.write_unit():
        pass
    assert coordinator.acquire_system_lease("maintenance", "next") > lease


def test_dead_writer_of_a_requeued_job_does_not_block_edits(app, admin_user_local):
    """An edit must not wait for a worker to clean up after a crash."""
    engine = _engine(app)
    project_id = create_test_project(engine, admin_user_local.id)
    JobQueue(engine).enqueue(
        "test", admin_user_local.id, project_id, scope_json=json.dumps({"scope": "project"})
    )
    _crash(app, project_id)
    with engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET status='queued', lease_owner=NULL"))
    with WriteCoordinator(engine).write_unit(project_id=project_id):
        pass
    assert _writers(engine) == 0


def test_migrate_stops_if_its_marker_is_locked(app, monkeypatch):
    """Without the lock, recovery would take a running migration for a crashed one."""
    root = app.config["DATA_ROOT"]
    monkeypatch.setattr("litfoundry.cli.ProcessLock.acquire", lambda _self, **_kwargs: False)
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(root)])
    assert result.exit_code == 1
    assert "Migrating" not in result.output
    assert not (root / ".migration-lock").exists()


def test_migrate_succeeds_if_recovery_already_removed_the_marker(app, monkeypatch):
    """Recovery may take the marker as soon as the migration unlocks it."""
    root = app.config["DATA_ROOT"]
    release = ProcessLock.release

    def recovered(lock, **kwargs):
        release(lock, **kwargs)
        if lock.path.name == ".migration-lock":
            lock.path.unlink()

    monkeypatch.setattr(ProcessLock, "release", recovered)
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(root)])
    assert result.exit_code == 0, result.output


def test_recover_refuses_while_a_writer_is_alive(app):
    """An operator's mistaken confirmation must not remove a live registration."""
    coordinator = app.config["write_coordinator"]
    root = str(app.config["DATA_ROOT"])
    with coordinator.write_unit():
        result = CliRunner().invoke(main, ["recover", "--offline", "--data-root", root])
        assert result.exit_code == 1
        assert "still running" in result.output
        assert _writers(coordinator.catalog_engine) == 1


def test_blocked_migration_names_the_recovery_command(app, monkeypatch):
    """The operator must be told which command resolves a blocked migration."""
    root = app.config["DATA_ROOT"]
    _insert_unowned_writer(_engine(app))
    freeze = WriteCoordinator.freeze_barrier
    monkeypatch.setattr(
        WriteCoordinator, "freeze_barrier", lambda self, owner, token: freeze(self, owner, token, 0)
    )
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(root)])
    assert result.exit_code == 1
    assert "litfoundry recover --offline" in result.output
    (root / ".migration-lock").write_text("other", encoding="utf-8")
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(root)])
    assert "litfoundry recover --offline" in result.output
