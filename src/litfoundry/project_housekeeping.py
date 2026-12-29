"""Repair of interrupted project operations and permanent removal of trashed projects."""

import json
import logging
import shutil
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from litfoundry.catalog.models import AuditEvent, ProjectDirectory
from litfoundry.filesystem import validate_contained_path
from litfoundry.jobs.write import WriteCoordinator
from litfoundry.project_manifest import ProjectManifest

logger = logging.getLogger(__name__)

DRAIN_TIMEOUT_SECONDS = 30  # How long reconciliation waits for running writes
_STAGING_PREFIX = ".staging-"
_PURGING_PREFIX = ".purging-"


def _is_project_id(name: str) -> bool:
    """Only canonical UUIDs name project folders."""
    try:
        return str(UUID(name)) == name
    except ValueError:
        return False


def _folder(root: Path, parent: str, name: str) -> Path:
    """Return a folder directly inside the data root, refusing links and escapes."""
    relative = Path(parent) / name
    if (root / relative).is_symlink():
        raise ValueError(f"{relative.as_posix()} is a symbolic link")
    return validate_contained_path(root, relative)


def reconcile_projects(
    coordinator: WriteCoordinator, root: Path, report: Callable[[str], None]
) -> int:
    """Repair what crashed project operations left behind.

    Holds the write barrier throughout, because an operation in progress looks the
    same as an interrupted one.

    Args:
        coordinator: Write coordinator of the catalogue
        root: Data root
        report: Receives one line for each action or problem

    Returns:
        The number of repairs made

    Raises:
        RuntimeError: If running writes did not finish in time

    """
    owner = str(uuid4())
    with ExitStack() as stack:
        lease = coordinator.acquire_system_lease("maintenance", owner, duration_seconds=3600)
        stack.callback(coordinator.release_system_lease, "maintenance", lease)
        barrier = coordinator.acquire_system_lease("write-barrier", owner, duration_seconds=3600)
        stack.callback(coordinator.release_system_lease, "write-barrier", barrier)
        coordinator.raise_barrier(owner, barrier)
        if not coordinator.freeze_barrier(owner, barrier, DRAIN_TIMEOUT_SECONDS):
            raise RuntimeError("LitFoundry is still writing; nothing was changed. Try again later.")
        with Session(coordinator.catalog_engine) as session:
            session.execute(text("BEGIN IMMEDIATE"))
            repairs = _remove_unfinished_projects(session, root, report)
            repairs += _trash_orphan_folders(session, root, report)
            repairs += _finish_deletions(session, root, report)
            session.commit()
    return repairs


def _remove_unfinished_projects(session: Session, root: Path, report: Callable[[str], None]) -> int:
    repairs = 0
    for project in session.query(ProjectDirectory).filter_by(state_code="provisioning"):
        if not (root / "projects" / project.id).exists():
            report(f"Removing orphan provisioning row: {project.id}")
            session.delete(project)
            repairs += 1
    # No creation is running, so every staging folder belongs to a crashed one.
    for path in sorted((root / "projects").glob(f"{_STAGING_PREFIX}*")):
        if path.is_symlink() or not path.is_dir():
            continue
        try:
            shutil.rmtree(path)
            report(f"Removed unfinished project folder: {path.name}")
            repairs += 1
        except OSError as exc:
            report(f"Warning: could not remove {path.name}: {exc}")
    return repairs


def _trash_orphan_folders(session: Session, root: Path, report: Callable[[str], None]) -> int:
    repairs = 0
    if not (root / "projects").is_dir():
        report("Warning: the projects folder is missing")
        return 0
    for path in sorted((root / "projects").iterdir()):
        if path.is_symlink() or not path.is_dir() or not _is_project_id(path.name):
            continue
        if session.get(ProjectDirectory, path.name) is not None:
            continue
        if _move_to_trash(root, path.name, report):
            report(f"Moved orphan project folder to trash: {path.name}")
            repairs += 1
    return repairs


def _finish_deletions(session: Session, root: Path, report: Callable[[str], None]) -> int:
    repairs = 0
    # 'deleted' was written by earlier versions and is not a real project state.
    interrupted = ProjectDirectory.state_code.in_(("deleting", "deleted"))
    for project in session.query(ProjectDirectory).filter(interrupted):
        target = f"trash/{project.id}"
        if (project.state_code, project.relative_path) == ("deleting", target):
            continue
        running = session.execute(
            text(
                "SELECT COUNT(*) FROM jobs WHERE project_id = :id "
                "AND status IN ('running', 'cancelling')"
            ),
            {"id": project.id},
        ).scalar_one()
        if running:
            report(f"Warning: {project.id} still has a running job; run reconcile again later")
            continue
        if (root / "projects" / project.id).exists():
            if not _move_to_trash(root, project.id, report):
                continue
        elif not (root / target).is_dir():
            report(f"Warning: the folder of deleted project {project.id} is missing")
            continue
        project.state_code = "deleting"
        project.public_access = "none"
        project.relative_path = target
        project.updated_at = datetime.now(timezone.utc)
        report(f"Finished interrupted deletion: {project.id}")
        repairs += 1
    return repairs


def _move_to_trash(root: Path, project_id: str, report: Callable[[str], None]) -> bool:
    try:
        source = _folder(root, "projects", project_id)
        target = _folder(root, "trash", project_id)
        if target.exists():
            raise ValueError("trash already holds a folder with that name")
        target.parent.mkdir(exist_ok=True)
        source.rename(target)
        return True
    except (OSError, ValueError) as exc:
        report(f"Warning: could not move {project_id} to trash: {exc}")
        return False


def purge_trash(
    coordinator: WriteCoordinator, root: Path, retention: timedelta, now: datetime
) -> int:
    """Permanently delete projects that have been in trash longer than the retention.

    Args:
        coordinator: Write coordinator of the catalogue
        root: Data root
        retention: How long trashed projects are kept
        now: Current time

    Returns:
        The number of projects removed

    """
    with Session(coordinator.catalog_engine) as session:
        expired = [
            project_id
            for (project_id,) in session.query(ProjectDirectory.id).filter(
                ProjectDirectory.state_code == "deleting",
                ProjectDirectory.relative_path.like("trash/%"),
                ProjectDirectory.updated_at <= now - retention,
            )
        ]
    purged = 0
    for project_id in expired:
        try:
            with coordinator.write_unit():
                purged += _purge_project(coordinator, root, project_id)
        except (OSError, ValueError) as exc:
            # Left in trash and retried on the next run.
            logger.error(f"Could not purge trashed project {project_id}: {exc}")
    return purged


def _purge_project(coordinator: WriteCoordinator, root: Path, project_id: str) -> bool:
    """Remove one project, and return whether this call was the one that did."""
    with Session(coordinator.catalog_engine) as session:
        project = session.get(ProjectDirectory, project_id)
        if project is None or project.state_code != "deleting":
            raise ValueError("the project is no longer deleted")
        if not _is_project_id(project_id) or project.relative_path != f"trash/{project_id}":
            raise ValueError("unexpected folder name")
        folder = _folder(root, "trash", project_id)
        # The name records that the contents were verified, so that a purge
        # interrupted after removing the manifest can still be finished.
        purging = _folder(root, "trash", f"{_PURGING_PREFIX}{project_id}")
        if folder.exists():
            if purging.exists():
                raise ValueError("a partly purged copy already exists")
            ProjectManifest.validate_manifest(ProjectManifest.read_manifest(folder), project_id)
            folder.rename(purging)
        if purging.exists():
            shutil.rmtree(purging)
        # Removing files can take long, so the catalogue is locked only now. Another
        # worker may have finished the same purge meanwhile.
        session.rollback()
        session.execute(text("BEGIN IMMEDIATE"))
        project = session.get(ProjectDirectory, project_id)
        if project is None:
            return False
        session.add(
            AuditEvent(
                id=str(uuid4()),
                action="project_purged",
                resource_type="project",
                resource_id=project_id,
                details=json.dumps(
                    {
                        "title": project.title,
                        "owner_user_id": project.owner_user_id,
                        "trashed_at": project.updated_at.isoformat(),
                    }
                ),
                status="success",
                created_at=datetime.now(timezone.utc),
            )
        )
        session.delete(project)
        session.commit()
    logger.info(f"Purged trashed project {project_id}")
    return True
