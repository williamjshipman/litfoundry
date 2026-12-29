"""Visibility, admission and validation rules of individual API routes."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

import litfoundry.auth
from litfoundry.api import projects
from litfoundry.catalog.models import AuditEvent, ProjectACL, User
from litfoundry.jobs.queue import JobQueue
from litfoundry.jobs.types import JobStatus
from tests.test_ad_directory_api import headers
from tests.test_project_admin_sharing import _create
from tests.test_project_review_regressions import _signed_in
from tests.test_project_review_regressions import accounts as accounts


@pytest.fixture
def engine(app):
    """Return the catalogue engine of the running app."""
    return app.config["DB_SESSION_FACTORY"].session_factory.kw["bind"]


@pytest.fixture
def frozen(app):
    """Hold the write barrier, as a backup does."""
    coordinator = app.config["write_coordinator"]
    owner = str(uuid4())
    token = coordinator.acquire_system_lease("write-barrier", owner, duration_seconds=60)
    coordinator.raise_barrier(owner, token)
    assert coordinator.freeze_barrier(owner, token, 1)
    yield
    coordinator.release_barrier(owner, token)


@pytest.fixture
def job(app, engine, accounts):
    """Queue a project-wide job for the owner's project."""
    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    queue = JobQueue(engine, "test-worker")
    job_id = queue.enqueue(
        user_id=accounts["owner"],
        project_id=project_id,
        job_type="test_job",
        scope_json='{"scope": "project"}',
    )
    return owner, owner_headers, queue, project_id, job_id


# --- Job cancellation -----------------------------------------------------------------


def test_cancel_hides_jobs_the_caller_cannot_see(app, job):
    """The answer must match GET, or it reveals which jobs exist."""
    reader, reader_headers = _signed_in(app, "reader")
    url = f"/api/v1/jobs/{job[4]}"
    assert reader.get(url).status_code == 404
    response = reader.post(url + "/cancel", headers=reader_headers)
    missing = reader.post(f"/api/v1/jobs/{uuid4()}/cancel", headers=reader_headers)
    assert (response.status_code, response.json["message"]) == (404, missing.json["message"])


def test_cancel_is_forbidden_to_a_viewer_who_can_see_the_job(app, job, accounts, db_session):
    """Seeing a project's jobs does not allow cancelling them."""
    _owner, _headers, queue, project_id, job_id = job
    now = db_session.query(User).first().created_at
    db_session.add(
        ProjectACL(
            id=str(uuid4()),
            project_id=project_id,
            user_id=accounts["reader"],
            role="viewer",
            granted_at=now,
            updated_at=now,
        )
    )
    db_session.commit()
    reader, reader_headers = _signed_in(app, "reader")
    assert reader.get(f"/api/v1/jobs/{job_id}").status_code == 200
    response = reader.post(f"/api/v1/jobs/{job_id}/cancel", headers=reader_headers)
    assert response.status_code == 403
    assert queue.get_job(job_id).status == JobStatus.QUEUED


def test_cancel_works_on_a_running_project_wide_job(job):
    """The job being cancelled must not make its own project too busy to cancel it."""
    owner, owner_headers, queue, _project, job_id = job
    assert queue.claim().id == job_id
    for _ in range(2):
        response = owner.post(f"/api/v1/jobs/{job_id}/cancel", headers=owner_headers)
        assert (response.status_code, response.json["status"]) == (202, "cancelling")


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_cancel_of_a_finished_job_is_refused(job, engine, outcome):
    """A finished job cannot be reported as accepted for cancellation."""
    owner, owner_headers, queue, _project, job_id = job
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE jobs SET status = ? WHERE id = ?", (outcome, job_id))
    response = owner.post(f"/api/v1/jobs/{job_id}/cancel", headers=owner_headers)
    assert (response.status_code, response.json["code"]) == (409, "CONFLICT")
    assert response.json["details"] == {"detail": "JOB_FINISHED", "status": outcome}
    assert queue.get_job(job_id).status.value == outcome


def test_cancel_waits_for_maintenance(job, frozen):
    """Cancelling writes to the catalogue, which must not change under a backup."""
    owner, owner_headers, queue, _project, job_id = job
    response = owner.post(f"/api/v1/jobs/{job_id}/cancel", headers=owner_headers)
    assert (response.status_code, response.json["code"]) == (503, "MAINTENANCE_IN_PROGRESS")
    assert queue.get_job(job_id).status == JobStatus.QUEUED


# --- User lookup ----------------------------------------------------------------------


@pytest.mark.parametrize("term", ["%%", "__", "%25_"])
def test_lookup_treats_wildcards_as_text(app, accounts, term):
    """Wildcards would list every account despite the minimum length."""
    reader, _ = _signed_in(app, "reader")
    response = reader.get("/api/v1/users/lookup", query_string={"q": term})
    assert (response.status_code, response.json["items"]) == (200, [])


def test_lookup_still_finds_partial_names_in_any_case(app, accounts):
    """Escaping must not break the ordinary search."""
    reader, _ = _signed_in(app, "reader")
    response = reader.get("/api/v1/users/lookup", query_string={"q": "WNE"})
    assert [item["id"] for item in response.json["items"]] == [accounts["owner"]]


def test_lookup_limit_is_exact_under_concurrency_and_refills(monkeypatch):
    """The first request counts too, and threads share one allowance."""
    now = 1000.0
    monkeypatch.setattr(projects, "monotonic", lambda: now)
    user = str(uuid4())
    with ThreadPoolExecutor(8) as pool:
        allowed = list(pool.map(lambda _: projects._check_rate_limit(user), range(200)))
    assert allowed.count(True) == 30
    now += 2
    assert [projects._check_rate_limit(user) for _ in range(2)] == [True, False]


def test_lookup_limit_forgets_idle_users(monkeypatch):
    """Memory must not grow with every account that ever searched."""
    now = 1000.0
    monkeypatch.setattr(projects, "monotonic", lambda: now)
    monkeypatch.setattr(projects, "_rate_limit_buckets", {})
    for _ in range(50):
        projects._check_rate_limit(str(uuid4()))
    now += 61
    projects._check_rate_limit("current")
    assert list(projects._rate_limit_buckets) == ["current"]


# --- Administrator routes -------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "projects/{id}/quarantine",
        "projects/{id}/release",
        "projects/{id}/transfer-to",
        "projects/transfer-all",
        "users/{id}/transfer-projects",
    ],
)
def test_admin_routes_check_the_role_before_registering_a_write(app, accounts, frozen, path):
    """Others must be turned away without waiting for or joining the write registry."""
    reader, reader_headers = _signed_in(app, "reader")
    url = "/api/v1/admin/" + path.format(id=uuid4())
    response = reader.post(url, json={}, headers=reader_headers)
    assert (response.status_code, response.json["code"]) == (403, "FORBIDDEN")


def test_opening_an_unavailable_project_is_not_audited(app, client, accounts, db_session):
    """Only a project that really opened may be recorded as opened."""
    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    events = db_session.query(AuditEvent).filter_by(action="project_opened")
    admin_headers = headers(client)
    quarantine = f"/api/v1/admin/projects/{project_id}/quarantine"
    assert client.post(quarantine, headers=admin_headers).status_code == 200
    assert client.get(f"/api/v1/projects/{project_id}").status_code == 409
    assert events.count() == 0
    release = f"/api/v1/admin/projects/{project_id}/release"
    assert client.post(release, headers=admin_headers).status_code == 200
    assert client.get(f"/api/v1/projects/{project_id}").status_code == 200
    db_session.expire_all()
    assert events.count() == 1


@pytest.mark.parametrize("field", ["access_token_minutes", "refresh_token_hours"])
@pytest.mark.parametrize("value", [True, "15", 15.9, None, 0])
def test_session_lifetimes_must_be_integers(client, admin_user_local, field, value):
    """Rounding or converting a value would store something nobody asked for."""
    before = client.get("/api/v1/admin/auth-settings").json
    response = client.put(
        "/api/v1/admin/auth-settings", json={field: value}, headers=headers(client)
    )
    assert (response.status_code, response.json["code"]) == (400, "VALIDATION_ERROR")
    assert client.get("/api/v1/admin/auth-settings").json == before


def test_password_change_hashes_without_blocking_other_writes(
    app, client, admin_user_local, monkeypatch
):
    """Hashing is slow on purpose, so it must not hold the catalogue's write lock."""
    catalogue = Path(app.config["DATA_ROOT"]) / "catalog.sqlite"
    real = litfoundry.auth._password_hasher
    calls = []

    class Probe:
        def __getattr__(self, name):
            method = getattr(real, name)

            def call(*args):
                if name in ("hash", "verify"):
                    with closing(sqlite3.connect(catalogue, timeout=0)) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                    calls.append(name)
                return method(*args)

            return call

    monkeypatch.setattr(litfoundry.auth, "_password_hasher", Probe())
    response = client.put(
        "/api/v1/auth/password",
        json={"current_password": "AdminPass123", "new_password": "AnotherPass456"},
        headers=headers(client),
    )
    assert response.status_code == 200, response.json
    assert sorted(calls) == ["hash", "verify"]
    monkeypatch.undo()
    login = {"username": "admin", "password": "AnotherPass456"}
    assert app.test_client().post("/api/v1/auth/login", json=login).status_code == 200
