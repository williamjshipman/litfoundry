"""Background job queue implementation."""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from litfoundry.auth.authorization import AccessLevel, authorize
from litfoundry.catalog.models import User
from litfoundry.jobs.types import (
    Job,
    JobProgress,
    JobResult,
    JobStatus,
    NonRetryableError,
    RetryableError,
)
from litfoundry.logging import redact

logger = logging.getLogger(__name__)

# Lease constants
LEASE_DURATION_SECONDS = 60  # Leases last 60 seconds
HEARTBEAT_INTERVAL_SECONDS = 10  # Heartbeat every 10 seconds
DRAIN_TIMEOUT_SECONDS = 120  # Wait max 120 seconds for active writers to drain
RETRY_BASE_SECONDS = 5  # Delay before the first retry; doubles for each later one
RETRY_MAX_SECONDS = 15 * 60

# Default concurrency limits (overridable through deployment settings)
MAX_RUNNING_JOBS_GLOBAL = 20  # Maximum jobs running across all users
MAX_RUNNING_JOBS_PER_USER = 5  # Maximum jobs running per user


def _configured_limit(name: str, default: int) -> int:
    """Read a positive, SQLite-compatible job capacity from the environment."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if not 0 < value <= 2**63 - 1:
        raise ValueError(f"{name} must be a positive integer no greater than {2**63 - 1}")
    return value


def _validate_scope(scope_json: Optional[str]) -> None:
    """Refuse a write scope that workers could not interpret."""
    if scope_json is None:
        return
    try:
        scope = json.loads(scope_json)
    except ValueError as exc:
        raise ValueError("scope_json must be valid JSON") from exc
    if not isinstance(scope, dict) or scope.get("scope") not in ("append", "records", "project"):
        raise ValueError("scope_json must name an append, records or project scope")
    work_ids = scope.get("work_ids")
    if scope["scope"] == "records" and not (
        isinstance(work_ids, list) and work_ids and all(isinstance(w, str) for w in work_ids)
    ):
        raise ValueError("A records scope must list its work_ids")


class JobCancelled(Exception):  # noqa: N818 (preserve exception API)
    """Exception raised when a job is cancelled."""

    pass


class BarrierFrozen(Exception):  # noqa: N818 (preserve exception API)
    """Exception raised when the barrier is raised during a write."""

    pass


class JobContext:
    """Context for a running job."""

    def __init__(
        self,
        job: Job,
        session: Session,
        temp_dir: Path,
        queue: "JobQueue",
        worker_id: str,
    ):
        """Initialize job context.

        Args:
            job: The job being executed
            session: SQLAlchemy session for the catalogue database
            temp_dir: Temporary directory for the job
            queue: The job queue
            worker_id: ID of the worker running this job

        """
        self.job = job
        self.session = session
        self.temp_dir = temp_dir
        self.queue = queue
        self.worker_id = worker_id
        self._last_checkpoint = time.time()
        self._last_heartbeat = time.time()
        self.progress_data: Optional[JobProgress] = None

    def checkpoint(self) -> None:
        """Checkpoint the job.

        This method:
        - Checks if the job was cancelled
        - Blocks if the barrier is raised
        - Renews the lease if needed

        Raises:
            JobCancelled: If the job was cancelled
            BarrierFrozen: If the barrier is raised and write times out

        """
        now = time.time()

        # Check if we need to renew the lease
        if now - self._last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
            self.queue._renew_lease(self.job.id, self.worker_id)
            self._last_heartbeat = now

        # Check if the job was cancelled
        self.queue._check_cancelled(self.job.id)

        # Wait for barrier if it's raised
        self.queue._wait_for_barrier(self.job.id, self.worker_id)

        self._last_checkpoint = now

    def progress(self, data: JobProgress) -> None:
        """Update job progress.

        Args:
            data: Progress data

        """
        self.progress_data = data
        self.queue._update_progress(self.job.id, data)

    def authorize(self, required_role: str = "editor") -> bool:
        """Check if the requester is still authorized.

        Must be called before job starts and before persisting results.

        Args:
            required_role: Required role (editor, viewer, etc.)

        Returns:
            True if authorized, False otherwise

        """
        return self.queue._check_authorization(self.job.user_id, self.job.project_id, required_role)

    def write_unit(
        self,
        operation: str,
        project_id: str,
    ) -> "WriteUnit":
        """Start a write unit.

        Args:
            operation: Type of write (append, records, project)
            project_id: Project being written to

        Returns:
            Context manager for the write unit

        """
        return WriteUnit(
            self.queue,
            self.job.id,
            project_id,
            operation,
            self.job.scope_json,
        )


class WriteUnit:
    """Context manager for a write operation."""

    def __init__(
        self,
        queue: "JobQueue",
        job_id: str,
        project_id: str,
        operation: str,
        scope_json: Optional[str],
    ):
        """Initialize write unit.

        Args:
            queue: The job queue
            job_id: ID of the job performing the write
            project_id: Project being written to
            operation: Type of write (append, records, project)
            scope_json: Scope data (for records scope, contains work_ids)

        """
        self.queue = queue
        self.job_id = job_id
        self.project_id = project_id
        self.operation = operation
        self.scope_json = scope_json
        self.writer_id: Optional[str] = None

    def __enter__(self) -> "WriteUnit":
        """Enter the write unit."""
        # Admission and writer registration are atomic with respect to maintenance.
        # The running job owns its project/record lease; do not test it against itself.
        self.writer_id = self.queue._register_active_writer(
            self.job_id,
            self.project_id,
            self.operation,
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit the write unit."""
        if self.writer_id:
            self.queue._unregister_active_writer(self.writer_id)
        return False


class JobQueue:
    """Background job queue."""

    def __init__(self, catalog_engine: Engine, worker_id: Optional[str] = None):
        """Initialize the job queue.

        Args:
            catalog_engine: SQLAlchemy engine for the catalogue database
            worker_id: ID of the worker (auto-generated if not provided)

        """
        self.catalog_engine = catalog_engine
        self.worker_id = worker_id or str(uuid4())
        self.max_running_jobs_global = _configured_limit(
            "LITFOUNDRY_MAX_RUNNING_JOBS_GLOBAL", MAX_RUNNING_JOBS_GLOBAL
        )
        self.max_running_jobs_per_user = _configured_limit(
            "LITFOUNDRY_MAX_RUNNING_JOBS_PER_USER", MAX_RUNNING_JOBS_PER_USER
        )
        self._job_handlers: Dict[str, Callable] = {}
        self._job_required_roles: Dict[str, AccessLevel] = {}
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._running = False
        self._barrier_check_cache: Dict[str, Any] = {}
        self._barrier_cache_time = 0
        self._barrier_cache_ttl = 0.25  # 250ms cache

    def register_handler(
        self,
        job_type: str,
        handler: Callable[[JobContext], JobResult],
        *,
        required_role: AccessLevel | str = AccessLevel.EDITOR,
    ) -> None:
        """Register a job handler.

        Args:
            job_type: Type of job (e.g., "import", "merge")
            handler: Callable that executes the job
            required_role: Minimum project access (editor for writes, viewer for reads).

        """
        level = AccessLevel(required_role)
        if level not in (AccessLevel.VIEWER, AccessLevel.EDITOR):
            raise ValueError("Job handlers must require viewer or editor access")
        self._job_handlers[job_type] = handler
        self._job_required_roles[job_type] = level

    def enqueue(
        self,
        job_type: str,
        user_id: str,
        project_id: Optional[str] = None,
        priority: int = 50,
        scope_json: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        correlation_id: Optional[str] = None,
        max_attempts: int = 3,
    ) -> str:
        """Enqueue a job.

        Args:
            job_type: Type of job
            user_id: User who requested the job
            project_id: Project (None for system jobs)
            priority: Priority (0-100, higher is first)
            scope_json: Write scope as JSON
            idempotency_key: Client-supplied idempotency key
            correlation_id: Trace correlation ID
            max_attempts: Maximum retry attempts

        Returns:
            Job ID

        Raises:
            ValueError: If the write scope is malformed

        """
        _validate_scope(scope_json)
        with self.catalog_engine.begin() as conn:
            # Checking the key and inserting must be one step for concurrent submissions.
            conn.execute(text("BEGIN IMMEDIATE"))
            job_id = str(uuid4())
            now = datetime.now(timezone.utc)

            # If idempotency_key is provided, check if we already have this job
            if idempotency_key:
                result = conn.execute(
                    text("SELECT id FROM jobs WHERE user_id = :user_id AND idempotency_key = :key"),
                    {"user_id": user_id, "key": idempotency_key},
                )
                existing = result.scalar()
                if existing:
                    return str(existing)

            # Insert new job
            inserted = conn.execute(
                text("""
                    INSERT INTO jobs (
                        id, project_id, user_id, type, status, scope_json, priority,
                        not_before, attempt, max_attempts, correlation_id, idempotency_key,
                        created_at, updated_at
                    ) SELECT
                        :id, :project_id, :user_id, :type, :status, :scope_json, :priority,
                        :not_before, :attempt, :max_attempts, :correlation_id, :idempotency_key,
                        :created_at, :updated_at
                    WHERE :project_id IS NULL OR EXISTS (SELECT 1 FROM project_directory
                        WHERE id = :project_id AND state_code = 'ready')
                    """),
                {
                    "id": job_id,
                    "project_id": project_id,
                    "user_id": user_id,
                    "type": job_type,
                    "status": JobStatus.QUEUED.value,
                    "scope_json": scope_json,
                    "priority": priority,
                    "not_before": now,
                    "attempt": 1,
                    "max_attempts": max_attempts,
                    "correlation_id": correlation_id,
                    "idempotency_key": idempotency_key,
                    "created_at": now,
                    "updated_at": now,
                },
            )

            if not inserted.rowcount:
                raise NonRetryableError("Project is not ready", "PROJECT_UNAVAILABLE")

        return job_id

    def claim(self) -> Optional[Job]:
        """Claim the next available job.

        Reclaims leases and selects the highest-priority eligible job while
        holding SQLite's database-level write lock.
        Respects global and per-user concurrency limits.

        Returns:
            Job if one was claimed, None if queue is empty or limits exceeded

        """
        from litfoundry.jobs.write import WriteCoordinator

        WriteCoordinator(self.catalog_engine).reclaim_abandoned_writers()
        now = datetime.now(timezone.utc)

        with self.catalog_engine.begin() as conn:
            # First, reclaim expired leases. These UPDATEs acquire SQLite's
            # write lock, serializing the capacity checks and claim below.
            self._reclaim_expired_leases(conn, now)
            self._fail_malformed_scopes(conn, now)

            # Check global concurrency limit before attempting claim
            result = conn.execute(
                text("SELECT COUNT(*) FROM jobs WHERE status IN ('running','cancelling')"),
            )
            if int(result.scalar_one()) >= self.max_running_jobs_global:
                return None

            # Only rank jobs whose requesters have capacity. Saturated users
            # keep their jobs queued without blocking other requesters.
            result = conn.execute(
                text("""
                    SELECT id FROM jobs
                    WHERE status = :queued_status
                        AND not_before <= :now
                        AND (
                            SELECT COUNT(*) FROM jobs AS active
                            WHERE active.user_id = jobs.user_id
                                AND active.status IN ('running','cancelling')
                        ) < :per_user_limit
                        AND (project_id IS NULL OR EXISTS (SELECT 1 FROM project_directory
                            WHERE id = jobs.project_id AND state_code = 'ready'))
                        AND NOT EXISTS (
                            SELECT 1 FROM active_writers aw WHERE aw.job_id=jobs.id
                        )
                        AND (
                            COALESCE(json_extract(scope_json, '$.scope'), '')
                                NOT IN ('records','project')
                            OR (
                                NOT EXISTS (
                                    SELECT 1 FROM jobs held WHERE held.project_id=jobs.project_id
                                      AND held.status IN ('running','cancelling')
                                      AND json_extract(held.scope_json, '$.scope')
                                            IN ('records','project')
                                )
                                AND NOT EXISTS (
                                    SELECT 1 FROM active_writers aw
                                    WHERE aw.project_id=jobs.project_id
                                      AND (aw.job_id IS NULL OR aw.scope IN ('records','project'))
                                )
                            )
                        )
                    ORDER BY priority DESC, created_at ASC
                    LIMIT 1
                    """),
                {
                    "queued_status": JobStatus.QUEUED.value,
                    "now": now,
                    "per_user_limit": self.max_running_jobs_per_user,
                },
            )
            next_job_row = result.fetchone()
            if not next_job_row:
                return None

            job_id = next_job_row[0]

            # Atomic claim: update the job with our lease
            result = conn.execute(
                text("""
                    UPDATE jobs SET
                        lease_owner = :lease_owner,
                        lease_expires_at = :lease_expires_at,
                        status = :status,
                        started_at = COALESCE(started_at, :updated_at),
                        updated_at = :updated_at
                    WHERE id = :id
                        AND lease_owner IS NULL
                        AND status = 'queued'
                        AND (project_id IS NULL OR EXISTS (SELECT 1 FROM project_directory
                            WHERE id = jobs.project_id AND state_code = 'ready'))
                    """),
                {
                    "id": job_id,
                    "lease_owner": self.worker_id,
                    "lease_expires_at": now + timedelta(seconds=LEASE_DURATION_SECONDS),
                    "status": JobStatus.RUNNING.value,
                    "updated_at": now,
                },
            )

            # If nothing was claimed, someone beat us to it
            if result.rowcount == 0:
                return None

            # Get the job we just claimed
            result = conn.execute(
                text("SELECT * FROM jobs WHERE id = :id"),
                {"id": job_id},
            )
            row = result.fetchone()
            if not row:
                return None

            job = self._row_to_job(row)
            # Index locked works for running records jobs. Terminal/reclaimed
            # jobs are excluded from conflict checks and their rows cleaned up.
            if job.scope_json:
                scope_data = json.loads(job.scope_json)
                if scope_data.get("scope") == "records":
                    for work_id in set(scope_data.get("work_ids", [])):
                        conn.execute(
                            text(
                                "INSERT OR IGNORE INTO job_locked_works (job_id,work_id) "
                                "VALUES (:id,:work_id)"
                            ),
                            {"id": job.id, "work_id": work_id},
                        )
            return job

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a job.

        Args:
            job_id: Job ID

        Returns:
            True if the job was cancelled, False if already complete

        """
        now = datetime.now(timezone.utc)

        with self.catalog_engine.begin() as conn:
            # Update directly from the current state, so a concurrent worker
            # cannot have a completed job overwritten by a stale cancellation.
            result = conn.execute(
                text("""
                    UPDATE jobs
                    SET status = CASE
                        WHEN status = :queued THEN :cancelled
                        ELSE :cancelling
                    END,
                    completed_at = CASE
                        WHEN status = :queued THEN :updated_at ELSE completed_at
                    END,
                    updated_at = :updated_at
                    WHERE id = :id AND status IN (:queued, :running)
                    """),
                {
                    "id": job_id,
                    "queued": JobStatus.QUEUED.value,
                    "running": JobStatus.RUNNING.value,
                    "cancelled": JobStatus.CANCELLED.value,
                    "cancelling": JobStatus.CANCELLING.value,
                    "updated_at": now,
                },
            )
            return result.rowcount > 0

    def mark_completed(
        self,
        job_id: str,
        progress: Optional[JobProgress] = None,
    ) -> None:
        """Mark a job as completed.

        Args:
            job_id: Job ID
            progress: Final progress data

        """
        self._finish_with_progress(job_id, JobStatus.COMPLETED, progress)

    def _finish_with_progress(
        self, job_id: str, status: JobStatus, progress: Optional[JobProgress]
    ) -> None:
        """Apply the worker's final outcome atomically, respecting pending cancellation."""
        now = datetime.now(timezone.utc)
        progress_json = json.dumps(progress.to_dict()) if progress else None
        with self.catalog_engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE jobs SET
                        status = CASE WHEN status = 'cancelling' THEN 'cancelled' ELSE :status END,
                        progress_json = COALESCE(:progress_json, progress_json),
                        completed_at = :now,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = :now
                    WHERE id = :id AND lease_owner = :worker
                        AND status IN ('running', 'cancelling')
                    """),
                {
                    "status": status.value,
                    "progress_json": progress_json,
                    "now": now,
                    "id": job_id,
                    "worker": self.worker_id,
                },
            )
            self._cleanup_finished_writes(conn)

    def mark_failed(
        self,
        job_id: str,
        error_code: str,
        error_message: str,
        error_cause: Optional[str] = None,
        is_retryable: bool = False,
    ) -> None:
        """Mark a job as failed.

        Args:
            job_id: Job ID
            error_code: Error code (will be JOB_FAILED for non-retryable)
            error_message: Error message (will be redacted)
            error_cause: Typed error cause (e.g., FORBIDDEN, SOURCE_ACCESS_DENIED)
            is_retryable: Whether the error is retryable

        """
        now = datetime.now(timezone.utc)
        error_message = redact(error_message)
        with self.catalog_engine.begin() as conn:
            attempt = conn.execute(
                text("SELECT attempt FROM jobs WHERE id = :id"), {"id": job_id}
            ).scalar()
            # Bind a datetime: not_before is compared as text in this exact format.
            delay = min(RETRY_BASE_SECONDS * 2 ** min((attempt or 1) - 1, 20), RETRY_MAX_SECONDS)
            conn.execute(
                text("""
                    UPDATE jobs SET
                        not_before = CASE
                            WHEN status = 'running' AND :retryable AND attempt < max_attempts
                            THEN :retry_at ELSE not_before
                        END,
                        status = CASE
                            WHEN status = 'cancelling' THEN 'cancelled'
                            WHEN :retryable AND attempt < max_attempts THEN 'queued'
                            ELSE 'failed'
                        END,
                        attempt = CASE
                            WHEN status = 'running' AND :retryable AND attempt < max_attempts
                            THEN attempt + 1 ELSE attempt
                        END,
                        error_code = CASE
                            WHEN status = 'cancelling' THEN error_code
                            WHEN :retryable AND attempt < max_attempts THEN :error_code
                            ELSE 'JOB_FAILED'
                        END,
                        error_message = CASE
                            WHEN status = 'cancelling' THEN error_message ELSE :error_message
                        END,
                        error_cause = CASE
                            WHEN status = 'cancelling' THEN error_cause ELSE :error_cause
                        END,
                        completed_at = CASE
                            WHEN status = 'running' AND :retryable AND attempt < max_attempts
                            THEN NULL ELSE :now
                        END,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = :now
                    WHERE id = :id AND lease_owner = :worker
                        AND status IN ('running', 'cancelling')
                    """),
                {
                    "retryable": is_retryable,
                    "retry_at": now + timedelta(seconds=delay),
                    "error_code": error_code,
                    "error_message": error_message,
                    "error_cause": error_cause,
                    "now": now,
                    "id": job_id,
                    "worker": self.worker_id,
                },
            )
            self._cleanup_finished_writes(conn)

    def execute_job(
        self,
        job: Job,
        temp_dir: Path,
    ) -> None:
        """Execute a job.

        Args:
            job: Job to execute
            temp_dir: Temporary directory for the job

        """
        if job.type not in self._job_handlers:
            logger.error(f"No handler for job type: {job.type}")
            self.mark_failed(
                job.id,
                "JOB_FAILED",
                f"No handler registered for job type '{job.type}'",
                "HANDLER_NOT_FOUND",
            )
            return

        handler = self._job_handlers[job.type]

        try:
            self._check_cancelled(job.id)
            # Recheck persisted authorization for the registered operation immediately
            # before invoking the handler; the live account is authoritative.
            if not self._check_authorization(
                job.user_id, job.project_id, self._job_required_roles[job.type].value
            ):
                self.mark_failed(job.id, "JOB_FAILED", "Permission denied", "FORBIDDEN")
                return

            # Create job context and execute
            with Session(self.catalog_engine) as session:
                ctx = JobContext(
                    job=job,
                    session=session,
                    temp_dir=temp_dir,
                    queue=self,
                    worker_id=self.worker_id,
                )

                result = handler(ctx)
                if result.status == JobStatus.COMPLETED:
                    self.mark_completed(job.id, result.progress)
                elif result.status == JobStatus.PARTIAL:
                    self.mark_partial(job.id, result.progress)
                elif result.status == JobStatus.CANCELLED:
                    self.mark_cancelled(job.id)
                elif result.status == JobStatus.FAILED:
                    self.mark_failed(
                        job.id,
                        result.error_code or "JOB_FAILED",
                        result.error_message or "Unknown error",
                        result.error_cause,
                    )

        except JobCancelled:
            logger.info(f"Job {job.id} was cancelled")
            self.mark_cancelled(job.id)

        except RetryableError as e:
            logger.error(f"Job {job.id} failed with retryable error: {e}")
            self.mark_failed(
                job.id,
                e.error_code,
                str(e),
                is_retryable=True,
            )

        except NonRetryableError as e:
            logger.error(f"Job {job.id} failed with non-retryable error: {e}")
            self.mark_failed(
                job.id,
                e.error_code,
                str(e),
                e.error_cause,
            )

        except Exception as e:
            # Project viewers can read the stored message, so keep the detail in the log.
            logger.exception(f"Job {job.id} failed with exception: {e}")
            self.mark_failed(
                job.id,
                "JOB_FAILED",
                "An unexpected error stopped this job. The administrator can find details "
                "in the logs.",
                "INTERNAL_ERROR",
            )

    def mark_partial(
        self,
        job_id: str,
        progress: Optional[JobProgress] = None,
    ) -> None:
        """Mark a job as partial (some parts succeeded, some failed).

        Args:
            job_id: Job ID
            progress: Final progress data

        """
        self._finish_with_progress(job_id, JobStatus.PARTIAL, progress)

    def mark_cancelled(self, job_id: str) -> None:
        """Mark a job as cancelled.

        Args:
            job_id: Job ID

        """
        self._finish_with_progress(job_id, JobStatus.CANCELLED, None)

    def get_job(self, job_id: str) -> Optional[Job]:
        """Get a job by ID.

        Args:
            job_id: Job ID

        Returns:
            Job object if found, None otherwise

        """
        with self.catalog_engine.connect() as conn:
            result = conn.execute(
                text("SELECT * FROM jobs WHERE id = :id"),
                {"id": job_id},
            )
            row = result.fetchone()
            if not row:
                return None
            return self._row_to_job(row)

    def list_jobs(self, user_id: Optional[str] = None, limit: int = 50) -> List[Job]:
        """List jobs, optionally filtered by user.

        Args:
            user_id: If provided, list only this user's jobs
            limit: Maximum number of jobs to return

        Returns:
            List of Job objects ordered by created_at desc

        """
        with self.catalog_engine.connect() as conn:
            if user_id:
                result = conn.execute(
                    text(
                        (
                            "SELECT * FROM jobs WHERE user_id = :user_id ORDER BY created_at "
                            "DESC LIMIT :limit"
                        )
                    ),
                    {"user_id": user_id, "limit": limit},
                )
            else:
                result = conn.execute(
                    text("SELECT * FROM jobs ORDER BY created_at DESC LIMIT :limit"),
                    {"limit": limit},
                )

            jobs = []
            for row in result.fetchall():
                jobs.append(self._row_to_job(row))
            return jobs

    def record_heartbeat(self) -> None:
        """Report that this worker is alive, whether or not it has a job."""
        now = datetime.now(timezone.utc)
        with self.catalog_engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO worker_heartbeats (worker_id, started_at, last_heartbeat_at)
                    VALUES (:id, :now, :now)
                    ON CONFLICT(worker_id) DO UPDATE
                        SET last_heartbeat_at = excluded.last_heartbeat_at
                """),
                {"id": self.worker_id, "now": now},
            )
            conn.execute(
                text("DELETE FROM worker_heartbeats WHERE last_heartbeat_at < :day_ago"),
                {"day_ago": now - timedelta(days=1)},
            )

    def remove_heartbeat(self) -> None:
        """Withdraw this worker's heartbeat after a clean stop."""
        with self.catalog_engine.begin() as conn:
            conn.execute(
                text("DELETE FROM worker_heartbeats WHERE worker_id = :id"),
                {"id": self.worker_id},
            )

    def get_queue_health(self) -> Dict[str, Any]:
        """Get job queue health statistics.

        Returns:
            Dict with keys:
            - queued_count: Number of queued jobs
            - running_count: Number of running jobs
            - failed_count: Number of failed jobs (in last 24h)
            - worker_heartbeats: List of {worker_id, last_heartbeat, status}

        """
        now = datetime.now(timezone.utc)
        day_ago = now - timedelta(days=1)

        with self.catalog_engine.connect() as conn:
            # Queued jobs
            result = conn.execute(
                text("""
                    SELECT COUNT(*) FROM jobs WHERE status = 'queued'
                """)
            )
            queued_count = result.scalar()

            # Running jobs
            result = conn.execute(
                text("""
                    SELECT COUNT(*) FROM jobs WHERE status IN ('running','cancelling')
                """)
            )
            running_count = result.scalar()

            # Failed jobs (last 24h)
            result = conn.execute(
                text("""
                    SELECT COUNT(*) FROM jobs
                    WHERE status = 'failed' AND completed_at > :day_ago
                """),
                {"day_ago": day_ago},
            )
            failed_count = result.scalar()

            result = conn.execute(
                text("""
                    SELECT worker_id, last_heartbeat_at FROM worker_heartbeats
                    ORDER BY started_at, worker_id
                """)
            )
            worker_heartbeats = []
            for worker_id, heartbeat_at in result.fetchall():
                last_heartbeat = self._parse_timestamp(heartbeat_at)
                is_alive = (now - last_heartbeat).total_seconds() < LEASE_DURATION_SECONDS
                worker_heartbeats.append(
                    {
                        "worker_id": worker_id,
                        "last_heartbeat": last_heartbeat.isoformat(),
                        "status": "active" if is_alive else "stale",
                    }
                )

        return {
            "queued_count": queued_count,
            "running_count": running_count,
            "failed_count": failed_count,
            "worker_heartbeats": worker_heartbeats,
        }

    # Private helper methods

    def _reclaim_expired_leases(self, conn, now: datetime) -> None:
        """Reclaim expired leases by moving jobs back to queued or failed."""
        # A cancelled worker must not restart its operation after a crash.
        conn.execute(
            text("""
                UPDATE jobs SET status = 'cancelled', lease_owner = NULL,
                    lease_expires_at = NULL, completed_at = :now, updated_at = :now
                WHERE status = 'cancelling'
                    AND (lease_expires_at IS NULL OR lease_expires_at <= :now)
                """),
            {"now": now},
        )

        # Jobs with expired leases that haven't reached max attempts
        conn.execute(
            text("""
                UPDATE jobs SET
                    status = :queued,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    attempt = attempt + 1,
                    updated_at = :now
                WHERE status = :running
                    AND lease_expires_at < :now
                    AND attempt < max_attempts
                """),
            {
                "queued": JobStatus.QUEUED.value,
                "running": JobStatus.RUNNING.value,
                "now": now,
            },
        )

        # Jobs with expired leases that have reached max attempts
        conn.execute(
            text("""
                UPDATE jobs SET
                    status = :failed,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    error_code = :error_code,
                    error_message = :error_message,
                    completed_at = :now,
                    updated_at = :now
                WHERE status = :running
                    AND lease_expires_at < :now
                    AND attempt >= max_attempts
                """),
            {
                "failed": JobStatus.FAILED.value,
                "running": JobStatus.RUNNING.value,
                "error_code": "LEASE_EXPIRED",
                "error_message": "Job lease expired after maximum retry attempts",
                "now": now,
            },
        )

        self._cleanup_finished_writes(conn)

    @staticmethod
    def _fail_malformed_scopes(conn, now: datetime) -> None:
        """Fail queued jobs whose scope would break claiming for every worker."""
        conn.execute(
            text("""
                UPDATE jobs SET status = 'failed', error_code = 'JOB_FAILED',
                    error_cause = 'INVALID_WRITE_SCOPE',
                    error_message = 'The job has an invalid write scope',
                    completed_at = :now, updated_at = :now
                WHERE status = 'queued' AND scope_json IS NOT NULL
                    AND CASE WHEN json_valid(scope_json)
                        THEN json_type(scope_json) <> 'object' ELSE 1 END
            """),
            {"now": now},
        )

    @staticmethod
    def _cleanup_finished_writes(conn) -> None:
        """Release record locks once a job is no longer a running writer."""
        conn.execute(
            text("""
            DELETE FROM job_locked_works WHERE job_id IN (
                SELECT id FROM jobs WHERE status NOT IN ('running','cancelling')
                AND NOT EXISTS (SELECT 1 FROM active_writers aw WHERE aw.job_id=jobs.id)
            )
        """)
        )
        # A reclaimed job lease does not prove the old process stopped writing.
        # WriteCoordinator.reclaim_abandoned_writers removes only dead owners.

    def _renew_lease(self, job_id: str, worker_id: str) -> None:
        """Renew the lease for a running job."""
        now = datetime.now(timezone.utc)

        with self.catalog_engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE jobs SET
                        lease_expires_at = :expires_at,
                        updated_at = :now
                    WHERE id = :id
                        AND lease_owner = :owner
                        AND status IN ('running','cancelling')
                    """),
                {
                    "expires_at": now + timedelta(seconds=LEASE_DURATION_SECONDS),
                    "now": now,
                    "id": job_id,
                    "owner": worker_id,
                },
            )

            conn.execute(
                text("""
                    UPDATE active_writers SET lease_expires_at=:expires_at
                    WHERE job_id=:id AND EXISTS (
                        SELECT 1 FROM jobs WHERE id=:id AND lease_owner=:owner
                            AND status IN ('running','cancelling')
                    )
                """),
                {
                    "id": job_id,
                    "owner": worker_id,
                    "expires_at": now + timedelta(seconds=LEASE_DURATION_SECONDS),
                },
            )

    def _check_cancelled(self, job_id: str) -> None:
        """Stop a cancelled job or a job whose lease was reclaimed by another worker."""
        with self.catalog_engine.connect() as conn:
            result = conn.execute(
                text("SELECT status, lease_owner FROM jobs WHERE id = :id"),
                {"id": job_id},
            )
            row = result.fetchone()
            if row is None or row[0] != JobStatus.RUNNING.value or row[1] != self.worker_id:
                raise JobCancelled()

    def _update_progress(self, job_id: str, progress: JobProgress) -> None:
        """Update job progress."""
        now = datetime.now(timezone.utc)
        progress_json = json.dumps(progress.to_dict())

        with self.catalog_engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE jobs SET
                        progress_json = :progress_json,
                        updated_at = :now
                    WHERE id = :id AND lease_owner = :worker
                        AND status IN ('running','cancelling')
                    """),
                {
                    "progress_json": progress_json,
                    "now": now,
                    "id": job_id,
                    "worker": self.worker_id,
                },
            )

    def _check_authorization(
        self,
        user_id: str,
        project_id: Optional[str],
        required_role: str,
    ) -> bool:
        """Check the live requester and use the canonical project access rules."""
        with Session(self.catalog_engine) as session:
            user = session.get(User, user_id)
            if user is None or not user.active:
                return False
            if project_id is None:
                return True
            return authorize(user, project_id, session).allows_action(AccessLevel(required_role))

    def _register_active_writer(self, job_id: str, project_id: str, operation: str) -> str:
        """Reauthorize a job and register its write, waiting for maintenance."""
        from litfoundry.jobs.write import BarrierFrozen, WriteCoordinator

        coordinator = WriteCoordinator(self.catalog_engine)
        writer_id = str(uuid4())
        while True:
            self._check_cancelled(job_id)
            job = self.get_job(job_id)
            if job is None or job.project_id != project_id:
                raise NonRetryableError(
                    "Project is unavailable", "JOB_FAILED", "PROJECT_UNAVAILABLE"
                )
            if not self._check_authorization(job.user_id, project_id, "editor"):
                raise NonRetryableError("Permission denied", "JOB_FAILED", "FORBIDDEN")
            if not job.scope_json or json.loads(job.scope_json).get("scope") != operation:
                raise NonRetryableError("Write scope mismatch", "JOB_FAILED", "INVALID_WRITE_SCOPE")
            try:
                coordinator._register_active_writer(
                    writer_id,
                    job_id,
                    project_id,
                    operation,
                    require_ready=True,
                    worker_id=self.worker_id,
                )
                return writer_id
            except BarrierFrozen:
                self._wait_for_barrier(job_id, self.worker_id)
            except RuntimeError as exc:
                if str(exc) == "PROJECT_UNAVAILABLE":
                    raise NonRetryableError(
                        "Project is unavailable", "JOB_FAILED", "PROJECT_UNAVAILABLE"
                    ) from exc
                if str(exc) == "JOB_LEASE_LOST":
                    raise JobCancelled() from exc
                raise

    def _unregister_active_writer(self, writer_id: str) -> None:
        from litfoundry.jobs.write import WriteCoordinator

        WriteCoordinator(self.catalog_engine)._unregister_active_writer(writer_id)

    def _wait_for_barrier(
        self, job_id: Optional[str] = None, worker_id: Optional[str] = None
    ) -> None:
        """Pause a job while keeping cancellation and lease renewal responsive."""
        from litfoundry.jobs.write import BarrierState, WriteCoordinator

        coordinator = WriteCoordinator(self.catalog_engine)
        heartbeat = time.monotonic()
        while coordinator._get_barrier_state()["state"] != BarrierState.RELEASED:
            if job_id and worker_id:
                self._check_cancelled(job_id)
                if time.monotonic() - heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    self._renew_lease(job_id, worker_id)
                    heartbeat = time.monotonic()
            time.sleep(0.05)

    def _check_barrier_for_write(self) -> None:
        """Check barrier for a write operation."""
        from litfoundry.jobs.write import BarrierFrozen, WriteCoordinator

        coordinator = WriteCoordinator(self.catalog_engine)
        try:
            coordinator._check_barrier_for_write(timeout_seconds=2)
        except BarrierFrozen:
            raise

    def _check_record_locks(self, project_id: str, work_ids: List[str]) -> None:
        """Check if any work IDs are locked by running jobs."""
        from litfoundry.jobs.write import WriteCoordinator

        coordinator = WriteCoordinator(self.catalog_engine)
        try:
            coordinator._check_record_locks(project_id, work_ids)
        except RuntimeError as e:
            if str(e) == "RECORD_LOCKED":
                raise
            raise

    def _check_project_busy(self, project_id: str) -> None:
        """Check if the project is busy with another write."""
        from litfoundry.jobs.write import WriteCoordinator

        coordinator = WriteCoordinator(self.catalog_engine)
        try:
            coordinator._check_project_busy(project_id)
        except RuntimeError as e:
            if str(e) == "PROJECT_BUSY":
                raise
            raise

    def get_running_jobs_count(self, user_id: Optional[str] = None) -> int:
        """Get the number of running jobs globally or for a user.

        Args:
            user_id: If provided, count only this user's jobs

        Returns:
            Number of running jobs

        """
        with self.catalog_engine.connect() as conn:
            if user_id:
                result = conn.execute(
                    text(
                        "SELECT COUNT(*) FROM jobs WHERE user_id = :user_id "
                        "AND status IN ('running','cancelling')"
                    ),
                    {"user_id": user_id},
                )
            else:
                result = conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE status IN ('running','cancelling')"),
                )
            return int(result.scalar_one())

    @staticmethod
    def _parse_timestamp(value):
        # Raw SQLite text() queries do not apply SQLAlchemy datetime conversion.
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    @staticmethod
    def _row_to_job(row) -> Job:
        """Convert a database row to a Job object."""
        parse_timestamp = JobQueue._parse_timestamp

        return Job(
            id=row[0],
            project_id=row[1],
            user_id=row[2],
            type=row[3],
            status=JobStatus(row[4]),
            scope_json=row[5],
            priority=row[6],
            not_before=parse_timestamp(row[7]),
            lease_owner=row[8],
            lease_expires_at=parse_timestamp(row[9]),
            attempt=row[10],
            max_attempts=row[11],
            progress_json=row[12],
            error_code=row[13],
            error_message=row[14],
            error_cause=row[15],
            correlation_id=row[16],
            idempotency_key=row[17],
            created_at=parse_timestamp(row[18]),
            updated_at=parse_timestamp(row[19]),
            started_at=parse_timestamp(row[20]),
            completed_at=parse_timestamp(row[21]),
        )
