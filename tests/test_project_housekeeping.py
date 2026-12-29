"""Reconciliation after crashes and permanent removal of trashed projects."""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from litfoundry.catalog.models import AuditEvent, ProjectDirectory
from litfoundry.cli import main
from litfoundry.config import Config
from litfoundry.jobs.housekeeping import Housekeeper
from litfoundry.project_housekeeping import purge_trash
from tests.test_ad_directory_api import headers


@pytest.fixture
def root(app):
    """Return the data root of the running test app."""
    return Path(app.config["DATA_ROOT"])


@pytest.fixture
def project(client, admin_user_local):
    """Create a real project through the API and return its ID."""

    def create(title="Review"):
        response = client.post("/api/v1/projects", json={"title": title}, headers=headers(client))
        assert response.status_code == 201, response.json
        return response.json["id"]

    return create


@pytest.fixture
def trashed(client, project):
    """Create and delete a project."""

    def create(title="Review"):
        project_id = project(title)
        response = client.delete(
            f"/api/v1/projects/{project_id}?confirm=true", headers=headers(client)
        )
        assert response.status_code == 200, response.json
        return project_id

    return create


def reconcile(root):
    """Run the real command."""
    result = CliRunner().invoke(main, ["reconcile", "--data-root", str(root)])
    assert result.exit_code == 0, result.output
    return result.output


def row(db_session, project_id):
    """Return a project's current state and path."""
    db_session.expire_all()
    found = db_session.get(ProjectDirectory, project_id)
    return found and (found.state_code, found.relative_path)


def set_row(db_session, project_id, **values):
    """Put a project's catalogue entry in a given condition."""
    db_session.query(ProjectDirectory).filter_by(id=project_id).update(values)
    db_session.commit()


# --- Reconciliation -----------------------------------------------------------------


def test_interrupted_deletion_ends_in_the_same_state_as_a_normal_one(
    client, root, project, db_session
):
    """A reconciled project must stay deletable, hidden and purgeable."""
    project_id = project()
    set_row(db_session, project_id, state_code="deleting")
    assert project_id in reconcile(root)
    assert row(db_session, project_id) == ("deleting", f"trash/{project_id}")
    assert (root / "trash" / project_id / "manifest.json").is_file()
    assert "No issues found" in reconcile(root)
    listed = client.get("/api/v1/projects").json["items"]
    assert project_id not in [item["id"] for item in listed]


def test_rows_left_by_the_old_command_are_repaired(root, trashed, db_session):
    """Earlier versions wrote an unknown state and kept the old path."""
    project_id = trashed()
    set_row(db_session, project_id, state_code="deleted", relative_path=f"projects/{project_id}")
    reconcile(root)
    assert row(db_session, project_id) == ("deleting", f"trash/{project_id}")


def test_staging_folders_of_crashed_creations_are_removed(root, project, db_session):
    """Nothing else ever cleans these up."""
    healthy = project()
    staging = root / "projects" / ".staging-0b8f1f0e-1111-4222-8333-444455556666"
    staging.mkdir()
    (staging / "project.sqlite").write_bytes(b"partial")
    assert staging.name in reconcile(root)
    assert not staging.exists()
    assert row(db_session, healthy) == ("ready", f"projects/{healthy}")


def test_orphan_folder_never_overwrites_or_nests_in_trash(root):
    """A name already in trash belongs to something else."""
    name = "0b8f1f0e-1111-4222-8333-444455556666"
    for parent, content in (("projects", "new"), ("trash", "old")):
        (root / parent / name).mkdir()
        (root / parent / name / "note.txt").write_text(content)
    reconcile(root)
    assert (root / "projects" / name / "note.txt").read_text() == "new"
    assert [path.name for path in (root / "trash" / name).iterdir()] == ["note.txt"]


def test_reconcile_reports_a_missing_projects_folder(root):
    """A restored copy may lack empty folders, and a disk may be disconnected."""
    (root / "projects").rmdir()
    output = reconcile(root)
    assert "projects folder is missing" in output
    assert "No issues found" not in output


def test_reconcile_waits_for_running_writes(app, root, project, monkeypatch):
    """A creation in progress looks exactly like a crashed one."""
    monkeypatch.setattr("litfoundry.project_housekeeping.DRAIN_TIMEOUT_SECONDS", 0.2)
    staging = root / "projects" / ".staging-0b8f1f0e-1111-4222-8333-444455556666"
    staging.mkdir()
    coordinator = app.config["write_coordinator"]
    with coordinator.write_unit():
        result = CliRunner().invoke(main, ["reconcile", "--data-root", str(root)])
    assert result.exit_code == 1
    assert staging.exists()
    with coordinator.write_unit():  # the barrier was released again
        pass


# --- Purge --------------------------------------------------------------------------


def later(days):
    """Return a time that many days from now."""
    return datetime.now(timezone.utc) + timedelta(days=days)


def test_purge_removes_only_expired_projects(app, root, project, trashed, db_session):
    """The retention period runs from the move to trash."""
    kept, expired, recent = project("Kept"), trashed("Expired"), trashed("Recent")
    set_row(db_session, kept, updated_at=later(-90))
    set_row(db_session, recent, updated_at=later(25))
    assert purge_trash(app.config["write_coordinator"], root, timedelta(days=30), later(31)) == 1
    assert row(db_session, expired) is None
    assert not (root / "trash" / expired).exists()
    assert (root / "trash" / recent).is_dir()
    assert (root / "projects" / kept).is_dir()
    events = db_session.query(AuditEvent).filter_by(action="project_purged").all()
    assert [(event.resource_id, event.status) for event in events] == [(expired, "success")]
    assert json.loads(events[0].details)["title"] == "Expired"


def test_purge_finishes_after_a_crash(app, root, trashed, db_session, monkeypatch):
    """A half-deleted folder has no manifest left to check."""
    project_id = trashed()
    real = shutil.rmtree

    def crash(path, *args, **kwargs):
        (Path(path) / "manifest.json").unlink()
        raise OSError("disk error")

    coordinator = app.config["write_coordinator"]
    monkeypatch.setattr("litfoundry.project_housekeeping.shutil.rmtree", crash)
    assert purge_trash(coordinator, root, timedelta(days=30), later(31)) == 0
    assert row(db_session, project_id) == ("deleting", f"trash/{project_id}")
    monkeypatch.setattr("litfoundry.project_housekeeping.shutil.rmtree", real)
    assert purge_trash(coordinator, root, timedelta(days=30), later(31)) == 1
    assert list((root / "trash").iterdir()) == []
    assert db_session.query(AuditEvent).filter_by(action="project_purged").count() == 1


def test_overlapping_purges_record_one_removal(app, root, trashed, db_session, monkeypatch):
    """Two workers can purge at once if the clock is corrected."""
    trashed()
    coordinator = app.config["write_coordinator"]
    purge = (coordinator, root, timedelta(days=30), later(31))
    real, counts = shutil.rmtree, []

    def overlap(path, *args, **kwargs):
        real(path, *args, **kwargs)
        monkeypatch.setattr("litfoundry.project_housekeeping.shutil.rmtree", real)
        counts.append(purge_trash(*purge))

    monkeypatch.setattr("litfoundry.project_housekeeping.shutil.rmtree", overlap)
    counts.append(purge_trash(*purge))
    assert counts == [1, 0]
    assert db_session.query(AuditEvent).filter_by(action="project_purged").count() == 1


@pytest.mark.parametrize("damage", ["path", "manifest"])
def test_purge_refuses_folders_it_cannot_identify(app, root, trashed, db_session, damage):
    """Permanent deletion needs proof of what is being deleted."""
    project_id = trashed()
    if damage == "path":
        with app.config["write_coordinator"].catalog_engine.begin() as conn:
            conn.execute(text("UPDATE project_directory SET relative_path='trash/../logs'"))
    else:
        manifest = root / "trash" / project_id / "manifest.json"
        manifest.write_text(manifest.read_text().replace(project_id, "someone-else"))
    assert purge_trash(app.config["write_coordinator"], root, timedelta(days=30), later(31)) == 0
    assert (root / "trash" / project_id).is_dir()
    assert (root / "logs").is_dir()
    assert row(db_session, project_id) is not None


@pytest.mark.parametrize("value", ["0", "-1", "soon", "1.5", "inf"])
def test_invalid_retention_stops_the_worker(root, monkeypatch, value):
    """A typo must never be read as 'delete now' or silently ignored."""
    monkeypatch.setenv("LITFOUNDRY_TRASH_RETENTION_DAYS", value)
    for command in ("worker", "supervise"):
        result = CliRunner().invoke(main, [command, "--data-root", str(root)])
        assert result.exit_code == 1
        assert "LITFOUNDRY_TRASH_RETENTION_DAYS" in result.output


def test_schedule_purges_only_when_retention_is_configured(
    app, root, trashed, db_session, monkeypatch
):
    """Without the setting, trash is kept forever."""
    project_id = trashed()
    engine = app.config["write_coordinator"].catalog_engine
    monkeypatch.delenv("LITFOUNDRY_TRASH_RETENTION_DAYS", raising=False)
    assert Config.trash_retention() is None
    Housekeeper(engine, root).run_due(later(10_000))
    assert row(db_session, project_id) is not None
    monkeypatch.setenv("LITFOUNDRY_TRASH_RETENTION_DAYS", "30")
    Housekeeper(engine, root).run_due(later(29))
    assert row(db_session, project_id) is not None
    Housekeeper(engine, root).run_due(later(31))
    assert row(db_session, project_id) is None
