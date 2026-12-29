"""Editing project details and detecting damaged project databases."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from litfoundry.auth.authorization import AccessLevel, AccessRule, AuthorizationDecision
from litfoundry.catalog.models import AuditEvent, ProjectDirectory
from litfoundry.jobs.housekeeping import Housekeeper
from litfoundry.jobs.queue import JobQueue
from litfoundry.project_health import check_projects
from litfoundry.status import check_status
from tests.test_ad_directory_api import headers
from tests.test_project_review_regressions import _signed_in
from tests.test_project_review_regressions import accounts as accounts

DETAILS = {
    "title": "Original",
    "description": "First",
    "objectives": "Find",
    "research_questions": "Why?",
}


class Project:
    """An owner's project, addressed through the real API."""

    def __init__(self, app):
        """Sign the owner in and create the project."""
        self.app = app
        self.root = Path(app.config["DATA_ROOT"])
        self.owner, self.headers = _signed_in(app, "owner")
        created = self.owner.post("/api/v1/projects", json=DETAILS, headers=self.headers)
        assert created.status_code == 201, created.json
        self.id = created.json["id"]
        self.url = f"/api/v1/projects/{self.id}"
        self.database = self.root / "projects" / self.id / "project.sqlite"

    def get(self):
        """Read the project as its owner."""
        return self.owner.get(self.url)

    def patch(self, body, revision=1, client=None, extra=None):
        """Edit the project, as its owner unless told otherwise."""
        sent = dict(extra or self.headers)
        if revision is not None:
            sent["If-Match"] = f'W/"{revision}"'
        return (client or self.owner).patch(self.url, json=body, headers=sent)

    def damage(self):
        """Overwrite the start of the database file, as a failing disk might."""
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with open(self.database, "r+b") as file:
            file.write(b"\x00" * 4096)


@pytest.fixture
def project(app, accounts):
    """Create the owner's project."""
    return Project(app)


def events(db_session, action):
    """Return the audit events of one kind."""
    db_session.expire_all()
    return db_session.query(AuditEvent).filter_by(action=action).all()


def state(db_session, project):
    """Return the project's catalogue state."""
    db_session.expire_all()
    return db_session.get(ProjectDirectory, project.id).state_code


# --- Editing --------------------------------------------------------------------------


def test_edit_updates_both_databases_and_the_revision(project, accounts, db_session):
    """The new details appear in the project, the list and the audit log."""
    changes = {"title": "  Renamed ", "description": None, "objectives": "Prove"}
    response = project.patch(changes)
    assert response.status_code == 200, response.json
    assert response.headers["ETag"] == 'W/"2"'
    expected = {**DETAILS, "title": "Renamed", "description": None, "objectives": "Prove"}
    for body in (response.json, project.get().json):
        assert {key: body[key] for key in expected} == expected
        assert body["revision"] == 2
    (listed,) = project.owner.get("/api/v1/projects").json["items"]
    assert listed["title"] == "Renamed"
    with closing(sqlite3.connect(project.database)) as conn:
        assert conn.execute("SELECT title FROM project_info").fetchone() == ("Renamed",)
    (event,) = events(db_session, "project_updated")
    assert (event.actor_user_id, event.resource_id) == (accounts["owner"], project.id)
    assert json.loads(event.details) == {
        "fields": ["description", "objectives", "title"],
        "revision": 2,
    }


@pytest.mark.parametrize("revision", [None, 1, 3])
def test_edit_requires_the_current_revision(project, db_session, revision):
    """A missing or outdated revision changes nothing and reports the current one."""
    assert project.patch({"title": "Second"}).status_code == 200
    response = project.patch({"title": "Lost update"}, revision)
    assert (response.status_code, response.json["code"]) == (409, "CONFLICT")
    assert response.json["details"] == {"current_etag": 'W/"2"', "revision": 2}
    assert project.get().json["title"] == "Second"
    assert len(events(db_session, "project_updated")) == 1


def test_edit_without_a_change_keeps_the_revision(project, db_session):
    """Saving an untouched form must not disturb other editors."""
    response = project.patch(DETAILS)
    assert (response.status_code, response.json["revision"]) == (200, 1)
    assert events(db_session, "project_updated") == []


@pytest.mark.parametrize(
    "body",
    [{}, [], {"owner_user_id": "x"}, {"title": " "}, {"title": None}, {"title": "x" * 513}]
    + [{field: 5} for field in DETAILS],
)
def test_edit_rejects_invalid_input(project, body):
    """Invalid details are refused as a whole."""
    response = project.patch(body)
    assert (response.status_code, response.json["code"]) == (400, "VALIDATION_ERROR")
    assert project.get().json["revision"] == 1


@pytest.mark.parametrize("role, status", [(None, 404), ("viewer", 403), ("editor", 200)])
def test_edit_needs_edit_rights(app, project, accounts, role, status):
    """Editors may change details; viewers may not and strangers learn nothing."""
    if role:
        acl = {"acl": [{"user_id": accounts["reader"], "role": role}]}
        shared = project.owner.put(project.url + "/sharing", json=acl, headers=project.headers)
        assert shared.status_code == 200
    reader, reader_headers = _signed_in(app, "reader")
    response = project.patch({"title": "New"}, client=reader, extra=reader_headers)
    assert response.status_code == status


def test_edit_of_an_archived_project_is_refused(project):
    """Archived projects are read-only."""
    assert project.owner.post(project.url + "/archive", headers=project.headers).status_code == 200
    response = project.patch({"title": "New"})
    assert (response.status_code, response.json["code"]) == (409, "CONFLICT")
    assert response.json["details"] == {"detail": "PROJECT_ARCHIVED"}
    assert project.get().json["title"] == "Original"


def test_edit_of_an_unmigrated_project_is_refused(project, db_session):
    """A project whose migration failed stays ready, but its database is outdated."""
    entry = db_session.get(ProjectDirectory, project.id)
    entry.project_schema_version -= 1
    db_session.commit()
    response = project.patch({"title": "New"})
    assert (response.status_code, response.json["code"]) == (409, "CONFLICT")
    assert response.json["details"] == {"detail": "PROJECT_UNAVAILABLE"}
    with closing(sqlite3.connect(project.database)) as conn:
        assert conn.execute("SELECT title, revision FROM project_info").fetchone() == (
            "Original",
            1,
        )


def test_edit_reports_the_access_level_it_was_saved_with(project, monkeypatch):
    """Access can change between admission and the check made under the lock."""
    editor = AuthorizationDecision(AccessLevel.EDITOR, AccessRule.EXPLICIT_GRANT)
    monkeypatch.setattr("litfoundry.api.projects.authorize", lambda *_args: editor)
    response = project.patch({"title": "New"})
    assert (response.status_code, response.json["access_level"]) == (200, "editor")


@pytest.mark.parametrize("scope, status", [("project", 409), ("records", 200)])
def test_edit_while_a_job_writes(app, project, accounts, scope, status):
    """Only a project-wide job has the project to itself; project details are no record."""
    engine = app.config["DB_SESSION_FACTORY"].session_factory.kw["bind"]
    queue = JobQueue(engine, "test-worker")
    queue.enqueue(
        user_id=accounts["owner"],
        project_id=project.id,
        job_type="test_job",
        scope_json=json.dumps({"scope": scope, "work_ids": ["w"]}),
    )
    assert queue.claim() is not None
    response = project.patch({"title": "New"})
    assert response.status_code == status
    if status == 409:
        assert response.json["code"] == "PROJECT_BUSY"
        assert project.get().json["revision"] == 1


def test_failed_catalogue_write_undoes_the_edit(project, db_session):
    """Both databases keep the old details if either cannot be saved."""
    db_session.execute(
        text("""
        CREATE TRIGGER reject_edit BEFORE INSERT ON audit_events
        WHEN NEW.action = 'project_updated'
        BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END
    """)
    )
    db_session.commit()
    assert project.patch({"title": "New", "description": "New"}).status_code == 500
    body = project.get().json
    assert {key: body[key] for key in DETAILS} == DETAILS


def test_failed_catalogue_commit_undoes_the_edit(app, project, monkeypatch):
    """The project database is committed first, so its change must be reversed."""
    real = Session.commit

    def fail(session):
        if any(isinstance(item, ProjectDirectory) for item in session.identity_map.values()):
            session.rollback()
            raise OperationalError("COMMIT", {}, sqlite3.OperationalError("disk is full"))
        real(session)

    monkeypatch.setattr(Session, "commit", fail)
    assert project.patch({"title": "New", "description": "New"}).status_code == 500
    monkeypatch.undo()
    body = project.get().json
    assert {key: body[key] for key in DETAILS} == DETAILS
    assert body["revision"] == 3  # Not 1 or 2, which someone may already have read
    assert project.patch({"title": "Next"}, body["revision"]).status_code == 200


@pytest.mark.parametrize(
    "meanwhile, title",
    [
        ("UPDATE project_info SET title = 'Theirs', revision = 3", "Theirs"),
        ("ALTER TABLE project_info RENAME TO moved", "New"),
    ],
)
def test_undoing_an_edit_spares_later_changes_and_reports_the_cause(
    project, monkeypatch, meanwhile, title
):
    """The project database is unlocked while the catalogue is being saved."""
    real = Session.commit

    def fail(session):
        if any(isinstance(item, ProjectDirectory) for item in session.identity_map.values()):
            with closing(sqlite3.connect(project.database)) as conn, conn:
                conn.execute(meanwhile)
            raise OperationalError("COMMIT", {}, sqlite3.OperationalError("disk is full"))
        real(session)

    monkeypatch.setattr(Session, "commit", fail)
    assert project.patch({"title": "New"}).status_code == 500
    monkeypatch.undo()
    with closing(sqlite3.connect(project.database)) as conn:
        table = "moved" if "moved" in meanwhile else "project_info"
        assert conn.execute(f"SELECT title FROM {table}").fetchone() == (title,)


# --- Damage ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["get", "patch", "audit"])
def test_damaged_project_is_flagged_when_used(app, client, project, db_session, method):
    """Using a damaged database marks the project and tells the administrator."""
    project.damage()
    if method == "patch":
        response = project.patch({"title": "New"})
    else:
        response = project.owner.get(project.url + ("/audit-events" if method == "audit" else ""))
    assert response.status_code == 409
    assert response.json["details"] == {"detail": "PROJECT_UNAVAILABLE"}
    assert state(db_session, project) == "error"
    assert project.get().status_code == 409
    (event,) = events(db_session, "project_damaged")
    assert (event.resource_id, event.actor_user_id) == (project.id, None)
    check = check_status(project.root)["checks"]["projects"]
    assert check["status"] == "warning"
    assert project.id in check["reason"]


def test_busy_database_is_not_damage(project, db_session):
    """A lock is temporary and says nothing about the data."""
    with closing(sqlite3.connect(project.database, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        response = project.patch({"title": "New"})
    assert (response.status_code, response.json["code"]) == (409, "PROJECT_BUSY")
    assert state(db_session, project) == "ready"
    assert project.patch({"title": "New"}).status_code == 200


def test_missing_database_is_not_reported_as_damage(project, db_session):
    """A disconnected disk must not condemn every project on it."""
    project.database.rename(project.database.with_suffix(".away"))
    assert project.get().status_code == 409
    assert state(db_session, project) == "ready"


def test_housekeeping_checks_projects_daily(app, project, db_session):
    """Damage is found even in projects that nobody opens."""
    engine = app.config["DB_SESSION_FACTORY"].session_factory.kw["bind"]
    healthy = Project(app)
    housekeeper = Housekeeper(engine, project.root)
    now = datetime.now(timezone.utc)
    housekeeper.run_due(now)
    assert state(db_session, project) == "ready"
    project.damage()
    housekeeper.run_due(now + timedelta(hours=23))
    assert state(db_session, project) == "ready"
    housekeeper.run_due(now + timedelta(hours=25))
    assert state(db_session, project) == "error"
    assert state(db_session, healthy) == "ready"
    housekeeper.run_due(now + timedelta(hours=50))
    assert len(events(db_session, "project_damaged")) == 1


def test_housekeeping_interrupted_by_maintenance_runs_again(app, project, db_session, monkeypatch):
    """Maintenance must postpone the daily check, not skip it for a day."""
    monkeypatch.setattr("litfoundry.jobs.write.BARRIER_WAIT_TIMEOUT_SECONDS", 0.1)
    coordinator = app.config["write_coordinator"]
    housekeeper = Housekeeper(coordinator.catalog_engine, project.root)
    leases = []

    def maintenance_starts(*args):
        if not leases:
            leases.append(coordinator.acquire_system_lease("write-barrier", "migration"))
            coordinator.raise_barrier("migration", leases[0])
            assert coordinator.freeze_barrier("migration", leases[0])
        return check_projects(*args)

    monkeypatch.setattr("litfoundry.jobs.housekeeping.check_projects", maintenance_starts)
    project.damage()
    now = datetime.now(timezone.utc)
    for seconds in (0, 30):
        housekeeper.run_due(now + timedelta(seconds=seconds))
        assert state(db_session, project) == "ready"
    coordinator.release_system_lease("write-barrier", leases[0])
    housekeeper.run_due(now + timedelta(seconds=60))
    assert state(db_session, project) == "error"


def test_a_failing_task_does_not_stop_the_others(app, project, db_session, monkeypatch):
    """An unreachable directory must not hide damaged projects."""
    engine = app.config["write_coordinator"].catalog_engine
    monkeypatch.setattr(Housekeeper, "_revalidation_interval", lambda _self: timedelta(minutes=1))
    monkeypatch.setattr(
        "litfoundry.jobs.housekeeping.run_ad_revalidation", Mock(side_effect=OSError("synthetic"))
    )
    project.damage()
    Housekeeper(engine, project.root).run_due(datetime.now(timezone.utc))
    assert state(db_session, project) == "error"


def test_repaired_project_returns_through_quarantine(app, client, project, db_session):
    """The administrator quarantines, repairs and then releases the project."""
    copy = project.database.read_bytes()
    project.damage()
    assert project.get().status_code == 409
    admin = f"/api/v1/admin/projects/{project.id}"
    assert client.post(admin + "/quarantine", headers=headers(client)).status_code == 200
    project.database.write_bytes(copy)
    assert client.post(admin + "/release", headers=headers(client)).status_code == 200
    assert project.get().status_code == 200
    assert "projects" not in check_status(project.root)["checks"]
