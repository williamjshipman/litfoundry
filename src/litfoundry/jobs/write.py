"""Write coordination primitives for background jobs and interactive edits.

Implements:
- Global write barrier (draining, frozen, released)
- Write scopes (append, records, project)
- Per-project write leases
- Active writer registry
- Fenced system leases for maintenance operations
- Exempt operational writes (sign-in, tokens, audit, etc.)
"""

import logging
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from litfoundry.process_lock import ProcessLock

logger = logging.getLogger(__name__)

# Held for as long as each of this process's write registrations. Separate
# coordinators may register and unregister the same writer.
_writer_locks: Dict[str, ProcessLock] = {}

# Barrier and lease constants
BARRIER_DRAIN_TIMEOUT_SECONDS = 120  # Max time to wait for active writers to drain
BARRIER_WAIT_TIMEOUT_SECONDS = 2  # Max time interactive writes wait for barrier


class BarrierFrozen(Exception):  # noqa: N818 (preserve exception API)
    """Exception raised when barrier is frozen and write times out."""

    pass


class BarrierState:
    """States for the global write barrier."""

    RELEASED = "released"
    DRAINING = "draining"
    FROZEN = "frozen"


class WriteScope:
    """Write scope types for jobs."""

    APPEND = "append"  # New rows only
    RECORDS = "records"  # Listed set of work IDs
    PROJECT = "project"  # Whole project


# Exempt operational tables that bypass the barrier
EXEMPT_OPERATIONAL_TABLES = {
    "job_leases",  # Job lease, heartbeat, progress
    "job_progress",
    "refresh_tokens",  # Session token refresh
    "login_throttle",  # Login rate limiting
    "audit_events",  # Admin audit trail
    "last_sign_in",  # User login tracking
    "system_leases",  # Maintenance operation coordination
    "active_writers",  # Write barrier coordination
    "backup_run_records",  # Backup operation tracking
}


class WriteCoordinator:
    """Coordinates all writes to ensure consistency and prevent conflicts."""

    def __init__(self, catalog_engine: Engine):
        """Initialize write coordinator.

        Args:
            catalog_engine: SQLAlchemy engine for the catalogue database

        """
        self.catalog_engine = catalog_engine
        self._lock_dir = self._find_lock_dir(catalog_engine)

    @staticmethod
    def _find_lock_dir(engine: Engine) -> Optional[Path]:
        """Locate writer locks beside the catalogue; in-memory catalogues have none."""
        database = engine.url.database
        if not database or database == ":memory:":
            return None
        if database.startswith("file:"):
            database = url2pathname(urlparse(database).path)
        return Path(database).parent / ".writers"

    def _hold_writer_lock(self, writer_id: str) -> None:
        """Prove this process is alive for as long as its registration exists."""
        if self._lock_dir is None:
            return
        self._lock_dir.mkdir(exist_ok=True)
        lock = ProcessLock(self._lock_dir / f"{writer_id}.lock")
        if not lock.acquire():
            raise OSError("Could not lock the write registration")
        _writer_locks[writer_id] = lock

    @staticmethod
    def _release_writer_lock(writer_id: str) -> None:
        lock = _writer_locks.pop(writer_id, None)
        if lock is not None:
            lock.release()

    def reclaim_abandoned_writers(self) -> int:
        """Remove registrations whose process has provably died.

        An expired lease alone cannot prove that a paused process stopped
        writing. Its file lock can: the operating system releases it only when
        the process ends. Registrations without a lock file stay in place.

        Returns:
            Number of registrations removed

        """
        if self._lock_dir is None:
            return 0
        with self.catalog_engine.connect() as conn:
            writer_ids = conn.execute(text("SELECT id FROM active_writers")).scalars().all()
        reclaimed = 0
        for writer_id in writer_ids:
            lock = ProcessLock(self._lock_dir / f"{writer_id}.lock")
            if not lock.acquire(create=False):
                continue
            deleted = False
            try:
                with self.catalog_engine.begin() as conn:
                    conn.execute(text("DELETE FROM active_writers WHERE id=:id"), {"id": writer_id})
                deleted = True
            finally:
                # Keep the evidence if the registration could not be removed.
                lock.release(unlink=deleted)
            reclaimed += 1
            logger.warning("Removed the write registration of a process that died")
        return reclaimed

    def live_writers(self) -> int:
        """Count registrations whose process still holds its lock."""
        if self._lock_dir is None:
            return 0
        with self.catalog_engine.connect() as conn:
            writer_ids = conn.execute(text("SELECT id FROM active_writers")).scalars().all()
        live = 0
        for writer_id in writer_ids:
            lock = ProcessLock(self._lock_dir / f"{writer_id}.lock")
            if lock.acquire(create=False):
                lock.release(unlink=False)
            elif lock.path.exists():
                live += 1
        return live

    def _read_barrier_state(self, conn: Connection) -> Dict[str, Any]:
        """Read committed barrier state, ignoring expired maintenance leases."""
        row = conn.execute(
            text("""
                SELECT state, owner, fencing_token, expires_at,
                       julianday(expires_at) > julianday(:now)
                FROM system_leases WHERE lease_key = 'write-barrier'
            """),
            {"now": datetime.now(timezone.utc)},
        ).fetchone()
        if row and row[1] and row[4]:
            return {
                "state": row[0] or BarrierState.RELEASED,
                "owner": row[1],
                "fencing_token": row[2],
                "expires_at": row[3],
            }
        return {
            "state": BarrierState.RELEASED,
            "owner": None,
            "fencing_token": 0,
            "expires_at": None,
        }

    def _get_barrier_state(self) -> Dict[str, Any]:
        """Read barrier state without caching stale cross-process decisions."""
        with self.catalog_engine.connect() as conn:
            return self._read_barrier_state(conn)

    @contextmanager
    def write_unit(
        self,
        session: Optional[Session] = None,
        job_id: Optional[str] = None,
        project_id: Optional[str] = None,
        scope: Optional[str] = None,
        work_ids: Optional[List[str]] = None,
    ):
        """Register an application-data write atomically against the barrier.

        A catalogue-wide write has no project ID. Interactive writes wait
        briefly for maintenance to finish; jobs wait at their checkpoints.
        """
        writer_id = str(uuid4())
        deadline = time.monotonic() + BARRIER_WAIT_TIMEOUT_SECONDS
        reclaimed = False
        while True:
            try:
                self._register_active_writer(
                    writer_id,
                    job_id,
                    project_id,
                    scope,
                    work_ids,
                    require_ready=project_id is not None,
                )
                break
            except BarrierFrozen:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
            except RuntimeError as error:
                # The writer in the way may have died, with no worker running to notice.
                if reclaimed or str(error) not in ("PROJECT_BUSY", "RECORD_LOCKED"):
                    raise
                reclaimed = True
                if not self.reclaim_abandoned_writers():
                    raise
        try:
            yield
        finally:
            self._unregister_active_writer(writer_id)

    @contextmanager
    def operational_session(self, session: Session):
        """Context manager for exempt operational writes.

        Bypasses barrier checks for sign-in, tokens, audit, etc.

        Args:
            session: SQLAlchemy session

        """
        # No checks - just a logical marker
        yield

    def _register_active_writer(
        self,
        writer_id: str,
        job_id: Optional[str] = None,
        project_id: Optional[str] = None,
        scope: Optional[str] = None,
        work_ids: Optional[List[str]] = None,
        *,
        require_ready: bool = False,
        worker_id: Optional[str] = None,
    ) -> None:
        """Admit and register a writer under the same SQLite write lock.

        The coordinator and barrier owner serialize admission with the
        draining/frozen transition. A blocked writer never registers.
        """
        scope = scope or WriteScope.PROJECT
        if scope not in (WriteScope.APPEND, WriteScope.RECORDS, WriteScope.PROJECT):
            raise ValueError("Invalid write scope")
        # Take the lock first: a visible registration always has a provable owner.
        self._hold_writer_lock(writer_id)
        try:
            self._insert_active_writer(
                writer_id, job_id, project_id, scope, work_ids, require_ready, worker_id
            )
        except BaseException:
            self._release_writer_lock(writer_id)
            raise

    def _insert_active_writer(
        self,
        writer_id: str,
        job_id: Optional[str],
        project_id: Optional[str],
        scope: str,
        work_ids: Optional[List[str]],
        require_ready: bool,
        worker_id: Optional[str],
    ) -> None:
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=600)
        with self.catalog_engine.begin() as conn:
            conn.execute(text("BEGIN IMMEDIATE"))
            if self._read_barrier_state(conn)["state"] != BarrierState.RELEASED:
                raise BarrierFrozen()
            if project_id is not None and require_ready:
                ready = conn.execute(
                    text("SELECT 1 FROM project_directory WHERE id=:id AND state_code='ready'"),
                    {"id": project_id},
                ).scalar()
                if not ready:
                    raise RuntimeError("PROJECT_UNAVAILABLE")
            if job_id is not None and worker_id is not None:
                lease = conn.execute(
                    text("""
                        SELECT lease_expires_at FROM jobs WHERE id=:job_id
                        AND project_id=:project_id AND status='running'
                        AND lease_owner=:worker AND julianday(lease_expires_at)>julianday(:now)
                    """),
                    {"job_id": job_id, "project_id": project_id, "worker": worker_id, "now": now},
                ).scalar()
                if not lease:
                    raise RuntimeError("JOB_LEASE_LOST")
                expires_at = lease
            if project_id is not None and job_id is None:
                self._check_project_busy(project_id, conn)
                if scope == WriteScope.RECORDS and work_ids:
                    self._check_record_locks(project_id, work_ids, conn)
            conn.execute(
                text("""
                    INSERT INTO active_writers
                        (id, job_id, project_id, scope, registered_at, lease_expires_at)
                    VALUES (:id, :job_id, :project_id, :scope, :now, :expires_at)
                """),
                {
                    "id": writer_id,
                    "job_id": job_id,
                    "project_id": project_id,
                    "scope": scope,
                    "now": now,
                    "expires_at": expires_at,
                },
            )

    def _unregister_active_writer(self, writer_id: str) -> None:
        """Unregister an active writer.

        Args:
            writer_id: Writer registration ID

        """
        try:
            with self.catalog_engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM active_writers WHERE id = :id"),
                    {"id": writer_id},
                )
        except BaseException:
            # The write is over, so let another process reclaim the registration.
            lock = _writer_locks.pop(writer_id, None)
            if lock is not None:
                lock.release(unlink=False)
            raise
        self._release_writer_lock(writer_id)

    def _check_barrier_for_write(
        self, timeout_seconds: float = BARRIER_WAIT_TIMEOUT_SECONDS
    ) -> None:
        """Wait briefly for maintenance to release the barrier."""
        deadline = time.monotonic() + timeout_seconds
        while self._get_barrier_state()["state"] != BarrierState.RELEASED:
            if time.monotonic() >= deadline:
                raise BarrierFrozen()
            time.sleep(0.05)

    def _wait_for_barrier(self) -> None:
        """Wait for a maintenance barrier to release."""
        while self._get_barrier_state()["state"] != BarrierState.RELEASED:
            time.sleep(0.5)

    def _check_record_locks(
        self, project_id: str, work_ids: List[str], conn: Optional[Connection] = None
    ) -> None:
        """Refuse edits to records locked by a running or cancelling job."""
        if conn is None:
            with self.catalog_engine.connect() as connection:
                self._check_record_locks(project_id, work_ids, connection)
            return
        self._check_project_busy(project_id, conn)
        if not work_ids:
            return
        placeholders = ",".join([f":work_id_{i}" for i in range(len(work_ids))])
        params = {f"work_id_{i}": work_ids[i] for i in range(len(work_ids))}
        params["project_id"] = project_id
        result = conn.execute(
            text(f"""
                SELECT COUNT(*) FROM job_locked_works w JOIN jobs j ON w.job_id=j.id
                WHERE j.project_id=:project_id
                    AND (j.status IN ('running','cancelling') OR EXISTS (
                        SELECT 1 FROM active_writers aw WHERE aw.job_id=j.id
                    ))
                    AND w.work_id IN ({placeholders})
            """),
            params,
        )
        if int(result.scalar_one()) > 0:
            raise RuntimeError("RECORD_LOCKED")

    def _check_project_busy(self, project_id: str, conn: Optional[Connection] = None) -> None:
        """Refuse interactive writes while a project-scope job is running."""
        if conn is None:
            with self.catalog_engine.connect() as connection:
                self._check_project_busy(project_id, connection)
            return
        result = conn.execute(
            text("""
                SELECT COUNT(*) FROM jobs
                WHERE project_id=:project_id AND json_extract(scope_json, '$.scope')='project'
                    AND (status IN ('running','cancelling') OR EXISTS (
                        SELECT 1 FROM active_writers aw WHERE aw.job_id=jobs.id
                    ))
            """),
            {"project_id": project_id},
        )
        if int(result.scalar_one()) > 0:
            raise RuntimeError("PROJECT_BUSY")

    def acquire_system_lease(
        self,
        name: str,
        owner: str,
        duration_seconds: int = 300,
    ) -> int:
        """Acquire a named maintenance lease with a monotonically increasing token."""
        if duration_seconds <= 0:
            raise ValueError("Lease duration must be positive")
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=duration_seconds)
        with self.catalog_engine.begin() as conn:
            conn.execute(text("BEGIN IMMEDIATE"))
            row = conn.execute(
                text("""
                    SELECT COALESCE(owner, holder_id), fencing_token,
                           julianday(expires_at) > julianday(:now)
                    FROM system_leases WHERE lease_key=:name
                """),
                {"name": name, "now": now},
            ).fetchone()
            if row and row[0] and row[2]:
                raise RuntimeError(f"Lease {name} held by {row[0]}")
            token = int(row[1] or 0) + 1 if row else 1
            params = {
                "name": name,
                "owner": owner,
                "state": BarrierState.RELEASED,
                "token": token,
                "now": now,
                "expires_at": expires_at,
            }
            if row:
                conn.execute(
                    text("""
                        UPDATE system_leases SET name=:name, owner=:owner, holder_id=:owner,
                            state=:state, fencing_token=:token, acquired_at=:now,
                            expires_at=:expires_at WHERE lease_key=:name
                    """),
                    params,
                )
            else:
                conn.execute(
                    text("""
                        INSERT INTO system_leases
                            (lease_key, name, holder_id, owner, state, fencing_token,
                             acquired_at, expires_at)
                        VALUES (:name, :name, :owner, :owner, :state, :token, :now, :expires_at)
                    """),
                    params,
                )
            return token

    def release_system_lease(self, name: str, fencing_token: int) -> bool:
        """Release a lease without losing its fencing generation or required timestamps."""
        with self.catalog_engine.begin() as conn:
            result = conn.execute(
                text("""
                    UPDATE system_leases SET owner=NULL, holder_id=NULL,
                        expires_at=:now, state=:state
                    WHERE lease_key=:name AND fencing_token=:token AND owner IS NOT NULL
                """),
                {
                    "name": name,
                    "token": fencing_token,
                    "now": datetime.now(timezone.utc),
                    "state": BarrierState.RELEASED,
                },
            )
            return bool(result.rowcount)

    def _set_barrier_state(
        self, conn: Connection, owner: str, fencing_token: int, expected: str, target: str
    ) -> bool:
        result = conn.execute(
            text("""
                UPDATE system_leases SET state=:target
                WHERE lease_key='write-barrier' AND owner=:owner AND fencing_token=:token
                    AND state=:expected AND julianday(expires_at)>julianday(:now)
            """),
            {
                "owner": owner,
                "token": fencing_token,
                "expected": expected,
                "target": target,
                "now": datetime.now(timezone.utc),
            },
        )
        return bool(result.rowcount)

    def raise_barrier(self, owner: str, fencing_token: int) -> None:
        """Prevent admission of any new application-data writer."""
        with self.catalog_engine.begin() as conn:
            conn.execute(text("BEGIN IMMEDIATE"))
            if not self._set_barrier_state(
                conn, owner, fencing_token, BarrierState.RELEASED, BarrierState.DRAINING
            ):
                raise RuntimeError("Write-barrier lease not held")

    def freeze_barrier(
        self,
        owner: str,
        fencing_token: int,
        drain_timeout: float = BARRIER_DRAIN_TIMEOUT_SECONDS,
    ) -> bool:
        """Freeze only when registered writers have drained; release on timeout."""
        deadline = time.monotonic() + drain_timeout
        while True:
            self.reclaim_abandoned_writers()
            with self.catalog_engine.begin() as conn:
                conn.execute(text("BEGIN IMMEDIATE"))
                state = self._read_barrier_state(conn)
                if (
                    state["state"] != BarrierState.DRAINING
                    or state["owner"] != owner
                    or state["fencing_token"] != fencing_token
                ):
                    return False
                # A stale lease alone cannot prove the process stopped writing
                # (e.g. a long-paused host). Dead processes were reclaimed above, so
                # fail conservatively rather than freeze over any that remain. Only
                # `litfoundry recover --offline` clears one without a provable owner.
                active = conn.execute(text("SELECT COUNT(*) FROM active_writers")).scalar_one()
                if not active:
                    return self._set_barrier_state(
                        conn, owner, fencing_token, BarrierState.DRAINING, BarrierState.FROZEN
                    )
                if time.monotonic() >= deadline:
                    self._set_barrier_state(
                        conn, owner, fencing_token, BarrierState.DRAINING, BarrierState.RELEASED
                    )
                    return False
            time.sleep(0.05)

    def release_barrier(self, owner: str, fencing_token: int) -> None:
        """Release the barrier only for the current owner and fencing token."""
        with self.catalog_engine.begin() as conn:
            conn.execute(text("BEGIN IMMEDIATE"))
            for expected in (BarrierState.DRAINING, BarrierState.FROZEN):
                if self._set_barrier_state(
                    conn, owner, fencing_token, expected, BarrierState.RELEASED
                ):
                    return
