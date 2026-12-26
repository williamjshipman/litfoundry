"""Regression tests for review findings in maintenance/write coordination."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import text

from litfoundry.api import projects
from litfoundry.catalog import create_catalog_engine, run_alembic_upgrade
from litfoundry.jobs import JobQueue, JobStatus
from litfoundry.jobs.write import BarrierFrozen, BarrierState, WriteCoordinator, WriteScope


def _active_count(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM active_writers")).scalar_one()


def _csrf_headers(client, refresh=False):
    cookie = client.get_cookie("csrf_refresh_token" if refresh else "csrf_access_token")
    return {"Origin": "http://localhost", "X-CSRF-TOKEN": cookie.value}


def test_migrate_existing_catalogue_to_catalogue_writer_scope(tmp_path):
    """Upgrade an existing revision 007 catalogue without losing lease metadata."""
    path = tmp_path / "catalog.sqlite"
    run_alembic_upgrade(path, "007_add_barrier_schema")
    engine = create_catalog_engine(path)
    try:
        now = datetime.now(timezone.utc)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO system_leases (lease_key, holder_id, acquired_at, expires_at)"
                    " VALUES ('legacy','worker',:now,:expires)"
                ),
                {"now": now, "expires": now - timedelta(seconds=1)},
            )
        run_alembic_upgrade(path)
        coordinator = WriteCoordinator(engine)
        with coordinator.write_unit():
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT project_id, scope, lease_expires_at FROM active_writers")
                ).one()
                assert row[0] is None and row[1] == "project" and row[2]
        assert _active_count(engine) == 0
        assert coordinator.acquire_system_lease("legacy", "new") == 1
        assert coordinator.release_system_lease("legacy", 1)
    finally:
        engine.dispose()


def test_system_lease_fencing_and_expiry(app):
    """Acquire, reclaim and release real leases without accepting stale fencing tokens."""
    coordinator = app.config["write_coordinator"]
    engine = coordinator.catalog_engine
    other = WriteCoordinator(engine)
    assert coordinator.acquire_system_lease("maintenance", "a") == 1
    with pytest.raises(RuntimeError, match="held by a"):
        other.acquire_system_lease("maintenance", "b")
    assert coordinator.release_system_lease("maintenance", 1)
    assert other.acquire_system_lease("maintenance", "b") == 2
    assert not coordinator.release_system_lease("maintenance", 1)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE system_leases SET expires_at='2000-01-01' WHERE lease_key='maintenance'")
        )
    assert coordinator.acquire_system_lease("maintenance", "c") == 3
    assert not other.release_system_lease("maintenance", 2)
    assert coordinator.release_system_lease("maintenance", 3)
    with engine.connect() as conn:
        lease = conn.execute(
            text(
                "SELECT lease_key, acquired_at, expires_at, fencing_token FROM system_leases "
                "WHERE lease_key='maintenance'"
            )
        ).one()
        assert lease[0] == "maintenance" and lease[1] and lease[2] and lease[3] == 3


def test_barrier_drain_timeout_releases_and_no_rejected_writer_leaks(app, monkeypatch):
    """Verify draining and frozen barriers do not register rejected writers."""
    coordinator = app.config["write_coordinator"]
    engine = coordinator.catalog_engine
    other = WriteCoordinator(engine)
    monkeypatch.setattr("litfoundry.jobs.write.BARRIER_WAIT_TIMEOUT_SECONDS", 0.05)
    token = coordinator.acquire_system_lease("write-barrier", "maintainer")
    with coordinator.write_unit():
        assert _active_count(engine) == 1
        other.raise_barrier("maintainer", token)
        with pytest.raises(BarrierFrozen), other.write_unit():
            pytest.fail("A draining barrier must not admit a writer")
        assert _active_count(engine) == 1
        # A paused but still-live writer may have an expired lease. Maintenance
        # must fail safely rather than freeze while the context is still open.
        with engine.begin() as conn:
            conn.execute(text("UPDATE active_writers SET lease_expires_at='2000-01-01'"))
        assert not coordinator.freeze_barrier("maintainer", token, drain_timeout=0)
        assert coordinator._get_barrier_state()["state"] == BarrierState.RELEASED
        with other.write_unit():
            assert _active_count(engine) == 2
    assert _active_count(engine) == 0
    coordinator.raise_barrier("maintainer", token)
    assert coordinator.freeze_barrier("maintainer", token, drain_timeout=0)
    assert coordinator._get_barrier_state()["state"] == BarrierState.FROZEN
    with pytest.raises(BarrierFrozen), other.write_unit():
        pytest.fail("A frozen barrier must not admit a writer")
    assert _active_count(engine) == 0
    assert not coordinator.release_system_lease("write-barrier", token + 1)
    coordinator.release_barrier("maintainer", token)
    assert coordinator.release_system_lease("write-barrier", token)


def test_frozen_barrier_blocks_real_routes_but_not_refresh(
    app, client, admin_user_local, monkeypatch
):
    """Block catalogue and project mutations but allow operational token refresh."""
    monkeypatch.setattr("litfoundry.jobs.write.BARRIER_WAIT_TIMEOUT_SECONDS", 0.05)
    response = client.post(
        "/api/v1/projects", json={"title": "Before barrier"}, headers=_csrf_headers(client)
    )
    assert response.status_code == 201, response.get_json()
    project_id = response.json["id"]
    coordinator = app.config["write_coordinator"]
    token = coordinator.acquire_system_lease("write-barrier", "maintenance")
    coordinator.raise_barrier("maintenance", token)
    assert coordinator.freeze_barrier("maintenance", token, 0)
    unauthenticated = app.test_client().post(
        "/api/v1/projects",
        json={"title": "Unauthorized"},
        headers={"Origin": "http://localhost"},
    )
    assert unauthenticated.status_code == 401
    attempts = [
        ("POST", "/api/v1/projects", {"title": "Blocked"}),
        ("POST", f"/api/v1/projects/{project_id}/archive", {}),
        ("DELETE", f"/api/v1/projects/{project_id}", {"confirm": True}),
        ("PUT", f"/api/v1/projects/{project_id}/sharing", {"visibility": "viewer"}),
        ("PUT", "/api/v1/admin/auth-settings", {"access_token_minutes": 5}),
    ]
    for method, path, payload in attempts:
        response = client.open(path, method=method, json=payload, headers=_csrf_headers(client))
        assert response.status_code == 503, (path, response.get_json())
        assert response.json["code"] == "MAINTENANCE_IN_PROGRESS"
        assert response.json["request_id"] == response.headers["X-Request-ID"]
        assert response.headers["Retry-After"] == "2"
    assert _active_count(coordinator.catalog_engine) == 0
    response = client.post(
        "/api/v1/auth/refresh", json={}, headers=_csrf_headers(client, refresh=True)
    )
    assert response.status_code == 200, response.get_json()
    coordinator.release_barrier("maintenance", token)
    assert (
        client.post(
            f"/api/v1/projects/{project_id}/archive", json={}, headers=_csrf_headers(client)
        ).status_code
        == 200
    )


def test_route_registered_as_writer_and_released_on_failure(
    app, client, admin_user_local, monkeypatch
):
    """Register a writer before provisioning and release it even after a rollback."""
    coordinator = app.config["write_coordinator"]
    original = projects.create_project_database
    seen = []

    def observe_then_fail(staging):
        seen.append(_active_count(coordinator.catalog_engine))
        raise RuntimeError("Injected provisioning failure")

    monkeypatch.setattr(projects, "create_project_database", observe_then_fail)
    response = client.post(
        "/api/v1/projects", json={"title": "Fail"}, headers=_csrf_headers(client)
    )
    assert response.status_code == 500
    assert seen == [1]
    assert _active_count(coordinator.catalog_engine) == 0
    monkeypatch.setattr(projects, "create_project_database", original)
    response = client.post(
        "/api/v1/projects", json={"title": "Works"}, headers=_csrf_headers(client)
    )
    assert response.status_code == 201
    assert _active_count(coordinator.catalog_engine) == 0


def test_project_scope_leases_and_interactive_locks(app, client, admin_user_local):
    """Reserve records/project leases while allowing append jobs and unrelated edits."""
    response = client.post(
        "/api/v1/projects", json={"title": "Write scopes"}, headers=_csrf_headers(client)
    )
    assert response.status_code == 201, response.get_json()
    project_id = response.json["id"]
    coordinator = app.config["write_coordinator"]
    queue = JobQueue(coordinator.catalog_engine)
    work = str(uuid4())
    jobs = [
        queue.enqueue(
            "test",
            admin_user_local.id,
            project_id,
            priority=90,
            scope_json=json.dumps({"scope": "records", "work_ids": [work]}),
        ),
        queue.enqueue(
            "test",
            admin_user_local.id,
            project_id,
            priority=80,
            scope_json=json.dumps({"scope": "project"}),
        ),
        queue.enqueue(
            "test",
            admin_user_local.id,
            project_id,
            priority=70,
            scope_json=json.dumps({"scope": "append"}),
        ),
    ]
    assert queue.claim().id == jobs[0]
    assert queue.claim().id == jobs[2]
    assert queue.claim() is None
    assert queue.get_job(jobs[1]).status == JobStatus.QUEUED
    with (
        pytest.raises(RuntimeError, match="RECORD_LOCKED"),
        coordinator.write_unit(project_id=project_id, scope=WriteScope.RECORDS, work_ids=[work]),
    ):
        pytest.fail("Locked record was admitted")
    with coordinator.write_unit(
        project_id=project_id, scope=WriteScope.RECORDS, work_ids=[str(uuid4())]
    ):
        assert _active_count(coordinator.catalog_engine) == 1
    queue.mark_completed(jobs[0])
    assert queue.claim().id == jobs[1]
    with (
        pytest.raises(RuntimeError, match="PROJECT_BUSY"),
        coordinator.write_unit(project_id=project_id),
    ):
        pytest.fail("A project job must prevent interactive edits")
    queue.mark_completed(jobs[1])
    with coordinator.write_unit(project_id=project_id):
        pass


def test_job_write_unit_waits_for_barrier_then_registers(app, client, admin_user_local):
    """Pause a project writer at the barrier, then admit it once released."""
    response = client.post(
        "/api/v1/projects", json={"title": "Barrier jobs"}, headers=_csrf_headers(client)
    )
    project_id = response.json["id"]
    coordinator = app.config["write_coordinator"]
    queue = JobQueue(coordinator.catalog_engine)
    job_id = queue.enqueue(
        "test", admin_user_local.id, project_id, scope_json=json.dumps({"scope": "project"})
    )
    assert queue.claim().id == job_id
    token = coordinator.acquire_system_lease("write-barrier", "maintainer")
    coordinator.raise_barrier("maintainer", token)
    assert coordinator.freeze_barrier("maintainer", token, 0)
    started = Event()
    admitted = Event()
    release = Event()

    def writer():
        started.set()
        writer_id = queue._register_active_writer(job_id, project_id, "project")
        try:
            admitted.set()
            assert release.wait(5)
        finally:
            queue._unregister_active_writer(writer_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(writer)
        try:
            assert started.wait(3)
            assert not admitted.wait(0.2)
            assert _active_count(coordinator.catalog_engine) == 0
            coordinator.release_barrier("maintainer", token)
            assert admitted.wait(5)
            assert _active_count(coordinator.catalog_engine) == 1
        finally:
            release.set()
            coordinator.release_barrier("maintainer", token)
        future.result(timeout=5)
    assert _active_count(coordinator.catalog_engine) == 0


@pytest.mark.parametrize("scope", ["records", "project"])
def test_expired_job_registration_blocks_conflicting_writes(app, client, admin_user_local, scope):
    """A lease expiry cannot make a potentially live write safe to overlap."""
    response = client.post(
        "/api/v1/projects", json={"title": "Paused writer"}, headers=_csrf_headers(client)
    )
    assert response.status_code == 201
    project_id = response.json["id"]
    coordinator = app.config["write_coordinator"]
    engine = coordinator.catalog_engine
    queue = JobQueue(engine, worker_id="paused-worker")
    other = JobQueue(engine, worker_id="new-worker")
    work_id = str(uuid4())
    job = queue.enqueue(
        "test",
        admin_user_local.id,
        project_id,
        priority=90,
        scope_json=json.dumps({"scope": scope, "work_ids": [work_id]}),
    )
    second = queue.enqueue(
        "test",
        admin_user_local.id,
        project_id,
        priority=80,
        scope_json=json.dumps({"scope": "project"}),
    )
    assert queue.claim().id == job
    writer = queue._register_active_writer(job, project_id, scope)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE jobs SET lease_expires_at='2000-01-01' WHERE id=:id"), {"id": job}
            )
            conn.execute(
                text("UPDATE active_writers SET lease_expires_at='2000-01-01' WHERE id=:id"),
                {"id": writer},
            )
        assert other.claim() is None
        assert queue.get_job(job).status == JobStatus.QUEUED
        assert queue.get_job(second).status == JobStatus.QUEUED
        assert _active_count(engine) == 1
        with (
            pytest.raises(
                RuntimeError, match="PROJECT_BUSY" if scope == "project" else "RECORD_LOCKED"
            ),
            coordinator.write_unit(
                project_id=project_id, scope=WriteScope.RECORDS, work_ids=[work_id]
            ),
        ):
            pytest.fail("A potentially live writer must block conflicting interactive edits")
        lease = coordinator.acquire_system_lease("write-barrier", "maintenance")
        coordinator.raise_barrier("maintenance", lease)
        assert not coordinator.freeze_barrier("maintenance", lease, drain_timeout=0)
        coordinator.release_system_lease("write-barrier", lease)
    finally:
        queue._unregister_active_writer(writer)
    assert other.claim().id == job
