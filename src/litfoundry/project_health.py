"""Detection of damaged project databases."""

import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from litfoundry.catalog.models import AuditEvent, ProjectDirectory
from litfoundry.filesystem import validate_contained_path
from litfoundry.jobs.write import WriteCoordinator

logger = logging.getLogger(__name__)

_DAMAGE_CODES = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
_BUSY_CODES = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def _primary_code(error: BaseException) -> int | None:
    """Return SQLite's result code without the extended detail."""
    code = getattr(error, "sqlite_errorcode", None)
    return None if code is None else code & 0xFF


def is_damage(error: BaseException) -> bool:
    """Tell damaged data apart from locks, missing files and other failures."""
    return _primary_code(error) in _DAMAGE_CODES


def is_busy(error: BaseException) -> bool:
    """Tell whether another connection held the database for too long."""
    return _primary_code(error) in _BUSY_CODES


def find_damage(database: Path) -> str | None:
    """Run SQLite's integrity check without changing the database.

    Args:
        database: Path to an existing project database

    Returns:
        The first problem found, or None if the database is intact

    Raises:
        sqlite3.Error: If the check could not run, which says nothing about the data

    """
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            result = str(conn.execute("PRAGMA integrity_check(1)").fetchone()[0])
    except sqlite3.DatabaseError as error:
        if is_damage(error):
            return str(error)
        raise
    return None if result == "ok" else result


def flag_if_damaged(coordinator: WriteCoordinator, root: Path, project_id: str) -> bool:
    """Check one project and take it out of use if its database is damaged.

    Args:
        coordinator: Write coordinator of the catalogue
        root: Data root
        project_id: Project to check

    Returns:
        Whether damage was found

    Raises:
        OSError: If the project's files cannot be reached
        ValueError: If the project's path leaves the data root
        sqlite3.Error: If the check could not run
        BarrierFrozen: If maintenance prevents recording the result

    """
    with Session(coordinator.catalog_engine) as session:
        project = session.get(ProjectDirectory, project_id)
        if project is None or project.state_code not in ("ready", "archived"):
            return False
        relative_path = Path(project.relative_path)
    problem = find_damage(validate_contained_path(root, relative_path / "project.sqlite"))
    if problem is None:
        return False

    now = datetime.now(timezone.utc)
    with coordinator.write_unit(), Session(coordinator.catalog_engine) as session:
        session.execute(text("BEGIN IMMEDIATE"))
        project = session.get(ProjectDirectory, project_id)
        if project is None or project.state_code not in ("ready", "archived"):
            return True
        old_state = project.state_code
        project.state_code = "error"
        project.updated_at = now
        session.add(
            AuditEvent(
                id=str(uuid4()),
                actor_user_id=None,
                action="project_damaged",
                resource_type="project",
                resource_id=project_id,
                status="failure",
                details=json.dumps({"problem": problem[:500], "previous_state": old_state}),
                created_at=now,
            )
        )
        session.commit()
    logger.error("Project %s is damaged and was taken out of use: %s", project_id, problem[:500])
    return True


def check_projects(
    coordinator: WriteCoordinator, root: Path, should_stop: Callable[[], bool] = lambda: False
) -> int:
    """Check every project in use and return how many were found damaged."""
    with Session(coordinator.catalog_engine) as session:
        ids = session.scalars(
            select(ProjectDirectory.id).where(
                ProjectDirectory.state_code.in_(("ready", "archived"))
            )
        ).all()
    damaged = 0
    for project_id in ids:
        if should_stop():
            break
        try:
            damaged += flag_if_damaged(coordinator, root, project_id)
        except (OSError, ValueError, sqlite3.Error) as error:
            logger.warning("Could not check project %s: %s", project_id, error)
    return damaged
