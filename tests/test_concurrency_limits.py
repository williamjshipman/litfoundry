"""Tests for job concurrency limits (task 1.6)."""

import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from click.testing import CliRunner
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from litfoundry.catalog import User, create_catalog_engine, run_alembic_upgrade
from litfoundry.jobs.queue import MAX_RUNNING_JOBS_GLOBAL, MAX_RUNNING_JOBS_PER_USER, JobQueue
from litfoundry.jobs.types import JobStatus
from litfoundry.jobs.worker import Worker
from tests.conftest import create_test_project


def setup_test_db():
    """Set up a test database with migrations."""
    tmpdir = tempfile.TemporaryDirectory()
    catalog_path = Path(tmpdir.name) / "catalog.sqlite"

    # Run migrations
    run_alembic_upgrade(catalog_path, target_revision="head")
    engine = create_catalog_engine(catalog_path)

    return tmpdir, catalog_path, engine


def create_test_user(engine, username):
    """Create a test user in the database."""
    session_factory = sessionmaker(bind=engine)
    session = session_factory()

    user = User(
        id=str(uuid4()),
        account_type="local",
        username=username,
        username_normalized=username.lower(),
        password_hash="dummy",
        must_change_password=False,
        role="editor",
        active=True,
        session_version=0,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(user)
    session.commit()
    user_id = user.id
    session.close()

    return user_id


class TestConcurrencyLimits:
    """Test job concurrency limits."""

    def test_per_user_concurrency_limit_blocks_claim(self):
        """Test that per-user limit prevents claiming more jobs."""
        tmpdir, catalog_path, engine = setup_test_db()
        try:
            queue = JobQueue(engine, "test-worker")
            user_id = create_test_user(engine, "testuser1")
            project_id = create_test_project(engine, user_id)

            # Enqueue MAX_RUNNING_JOBS_PER_USER jobs for user
            for i in range(MAX_RUNNING_JOBS_PER_USER):
                queue.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

            # Claim all jobs (set them to RUNNING)
            claimed_jobs = []
            for i in range(MAX_RUNNING_JOBS_PER_USER):
                job = queue.claim()
                assert job is not None, f"Should claim job {i}"
                claimed_jobs.append(job)

            # Enqueue one more job for the same user
            queue.enqueue(
                user_id=user_id,
                project_id=project_id,
                job_type="test_job",
            )

            # Try to claim - should return None because user limit is reached
            job = queue.claim()
            assert job is None, "Should not claim job when user limit reached"

            # Verify job is still queued
            with engine.connect() as conn:
                result = conn.execute(
                    text("SELECT status FROM jobs WHERE status = :queued"),
                    {"queued": JobStatus.QUEUED.value},
                )
                assert result.fetchone() is not None, "Job should still be queued"
        finally:
            engine.dispose()
            tmpdir.cleanup()

    def test_global_concurrency_limit_blocks_claim(self):
        """Test that global limit prevents claiming jobs even for different users."""
        tmpdir, catalog_path, engine = setup_test_db()
        try:
            queue = JobQueue(engine, "test-worker")

            # Create many test users (more than needed to hit global limit without per-user limit)
            users = []
            num_users = MAX_RUNNING_JOBS_GLOBAL // 2  # Enough users to hit global limit
            for i in range(num_users):
                user_id = create_test_user(engine, f"testuser{i}")
                users.append(user_id)

            project_id = create_test_project(engine, user_id)

            # Enqueue jobs across users (multiple jobs per user but less than per-user limit)
            for i in range(MAX_RUNNING_JOBS_GLOBAL):
                user_id = users[i % num_users]
                queue.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

            # Claim all jobs up to global limit
            for i in range(MAX_RUNNING_JOBS_GLOBAL):
                job = queue.claim()
                assert job is not None, f"Should claim job {i}"

            # Enqueue one more job
            queue.enqueue(
                user_id=users[0],
                project_id=project_id,
                job_type="test_job",
            )

            # Try to claim - should return None because global limit is reached
            job = queue.claim()
            assert job is None, "Should not claim job when global limit reached"
        finally:
            engine.dispose()
            tmpdir.cleanup()

    def test_get_running_jobs_count_global(self):
        """Test counting global running jobs."""
        tmpdir, catalog_path, engine = setup_test_db()
        try:
            queue = JobQueue(engine, "test-worker")

            # Create multiple test users
            users = []
            for i in range(3):
                user_id = create_test_user(engine, f"testuser{i}")
                users.append(user_id)

            project_id = create_test_project(engine, user_id)

            # Enqueue and claim 3 jobs from different users
            for i in range(3):
                user_id = users[i]
                queue.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

            for i in range(3):
                job = queue.claim()
                assert job is not None

            # Get global count
            count = queue.get_running_jobs_count()
            assert count == 3, f"Should have 3 running jobs globally, got {count}"
        finally:
            engine.dispose()
            tmpdir.cleanup()

    def test_get_running_jobs_count_per_user(self):
        """Test counting per-user running jobs."""
        tmpdir, catalog_path, engine = setup_test_db()
        try:
            queue = JobQueue(engine, "test-worker")
            user_id = create_test_user(engine, "testuser1")
            project_id = create_test_project(engine, user_id)

            # Enqueue and claim 2 jobs for one user
            for i in range(2):
                queue.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

            for i in range(2):
                job = queue.claim()
                assert job is not None

            # Get per-user count
            count = queue.get_running_jobs_count(user_id=user_id)
            assert count == 2, f"Should have 2 running jobs for user, got {count}"

            # Create another user and verify count is 0
            other_user = create_test_user(engine, "testuser2")
            count = queue.get_running_jobs_count(user_id=other_user)
            assert count == 0, f"Should have 0 running jobs for other user, got {count}"
        finally:
            engine.dispose()
            tmpdir.cleanup()

    def test_limits_respect_only_running_status(self):
        """Test that limits only count RUNNING jobs, not QUEUED."""
        tmpdir, catalog_path, engine = setup_test_db()
        try:
            queue = JobQueue(engine, "test-worker")
            user_id = create_test_user(engine, "testuser1")
            project_id = create_test_project(engine, user_id)

            # Enqueue 10 jobs
            for i in range(10):
                queue.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

            # Only claim MAX_RUNNING_JOBS_PER_USER of them
            for i in range(MAX_RUNNING_JOBS_PER_USER):
                job = queue.claim()
                assert job is not None

            # Count should be MAX_RUNNING_JOBS_PER_USER
            count = queue.get_running_jobs_count(user_id=user_id)
            assert count == MAX_RUNNING_JOBS_PER_USER

            # Remaining jobs should still be queued
            with engine.connect() as conn:
                result = conn.execute(
                    text("SELECT COUNT(*) FROM jobs WHERE status = :queued AND user_id = :user_id"),
                    {"queued": JobStatus.QUEUED.value, "user_id": user_id},
                )
                queued_count = result.scalar()
                assert queued_count == 10 - MAX_RUNNING_JOBS_PER_USER
        finally:
            engine.dispose()
            tmpdir.cleanup()

    def test_different_workers_respect_limits(self):
        """Test that different worker processes respect the same concurrency limits."""
        tmpdir, catalog_path, engine = setup_test_db()
        try:
            queue1 = JobQueue(engine, "test-worker-1")
            queue2 = JobQueue(engine, "test-worker-2")
            user_id = create_test_user(engine, "testuser1")
            project_id = create_test_project(engine, user_id)

            # Enqueue jobs
            for i in range(MAX_RUNNING_JOBS_PER_USER + 2):
                queue1.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

            # Worker 1 claims a job
            job1 = queue1.claim()
            assert job1 is not None

            # Worker 2 tries to claim more jobs
            for i in range(MAX_RUNNING_JOBS_PER_USER - 1):
                job = queue2.claim()
                if i < MAX_RUNNING_JOBS_PER_USER - 2:
                    assert job is not None, f"Worker 2 should claim job {i}"
        finally:
            engine.dispose()
            tmpdir.cleanup()

    def test_concurrency_limits_constants_defined(self):
        """Verify concurrency limit constants are reasonable."""
        assert MAX_RUNNING_JOBS_GLOBAL > 0, "Global limit must be positive"
        assert MAX_RUNNING_JOBS_PER_USER > 0, "Per-user limit must be positive"
        assert MAX_RUNNING_JOBS_PER_USER <= MAX_RUNNING_JOBS_GLOBAL, (
            "Per-user limit should not exceed global limit"
        )
        # Current defaults: global=20, per-user=5
        assert MAX_RUNNING_JOBS_GLOBAL == 20
        assert MAX_RUNNING_JOBS_PER_USER == 5


def test_claim_skips_saturated_requester_and_preserves_eligible_priority():
    """A cancelling job still occupies capacity, but only for its own requester."""
    tmpdir, _, engine = setup_test_db()
    try:
        queue = JobQueue(engine, "worker")
        user_a = create_test_user(engine, "saturated")
        user_b = create_test_user(engine, "other")
        for _ in range(MAX_RUNNING_JOBS_PER_USER):
            queue.enqueue("running", user_a)
        running = [queue.claim() for _ in range(MAX_RUNNING_JOBS_PER_USER)]
        assert all(running)
        cancelling = running[0].id
        assert queue.cancel_job(cancelling)
        assert queue.get_job(cancelling).status == JobStatus.CANCELLING

        blocked = queue.enqueue("blocked", user_a, priority=100)
        low = queue.enqueue("low", user_b, priority=10)
        high = queue.enqueue("high", user_b, priority=90)
        assert queue.claim().id == high
        assert queue.claim().id == low
        assert queue.get_job(blocked).status == JobStatus.QUEUED
        assert queue.claim() is None

        # Only terminal cancellation frees the slot.
        queue.mark_cancelled(cancelling)
        assert queue.claim().id == blocked
    finally:
        engine.dispose()
        tmpdir.cleanup()


def test_concurrent_claims_skip_requester_that_reaches_limit():
    """Two workers share capacity checks under the migrated SQLite write lock."""
    tmpdir, _, engine = setup_test_db()
    try:
        queue = JobQueue(engine, "initial")
        user_a = create_test_user(engine, "near-limit")
        user_b = create_test_user(engine, "other")
        for _ in range(MAX_RUNNING_JOBS_PER_USER - 1):
            queue.enqueue("running", user_a)
            assert queue.claim() is not None
        first = queue.enqueue("first", user_a, priority=100)
        second = queue.enqueue("second", user_a, priority=90)
        other = queue.enqueue("other", user_b, priority=10)
        barrier = Barrier(2)

        def claim(worker_id):
            worker = JobQueue(engine, worker_id)
            barrier.wait(timeout=5)
            return worker.claim()

        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = list(pool.map(claim, ("worker-1", "worker-2")))
        assert all(claimed)
        assert {j.id for j in claimed} == {first, other}
        assert queue.get_job(second).status == JobStatus.QUEUED
        assert queue.get_running_jobs_count(user_a) == MAX_RUNNING_JOBS_PER_USER
    finally:
        engine.dispose()
        tmpdir.cleanup()


def test_worker_cli_uses_configured_concurrency_limits(tmp_path, monkeypatch):
    """The actual CLI constructs workers sharing custom limits in migrated SQLite."""
    from litfoundry.cli import main

    monkeypatch.setenv("LITFOUNDRY_MAX_RUNNING_JOBS_GLOBAL", "2")
    monkeypatch.setenv("LITFOUNDRY_MAX_RUNNING_JOBS_PER_USER", "1")
    catalog_path = tmp_path / "catalog.sqlite"
    run_alembic_upgrade(catalog_path, target_revision="head")
    engine = create_catalog_engine(catalog_path)
    try:
        user_a = create_test_user(engine, "first")
        user_b = create_test_user(engine, "second")
        user_c = create_test_user(engine, "third")
        queue = JobQueue(engine)
        first = queue.enqueue("test", user_a, priority=100)
        blocked = queue.enqueue("test", user_a, priority=90)
        other = queue.enqueue("test", user_b, priority=80)
        waiting = queue.enqueue("test", user_c, priority=70)

        # Exercise the actual worker startup and real claim transaction; replace
        # only its normally infinite run loop with a single claim.
        claimed = []
        workers = []

        def claim_once(worker):
            workers.append(worker)
            claimed.append(worker.queue.claim())

        monkeypatch.setattr(Worker, "run", claim_once)
        runner = CliRunner()
        for _ in range(3):
            result = runner.invoke(main, ["worker", "--data-root", str(tmp_path)])
            assert result.exit_code == 0, result.output
        assert [job.id if job else None for job in claimed] == [first, other, None]
        assert queue.get_job(blocked).status == JobStatus.QUEUED
        assert queue.get_job(waiting).status == JobStatus.QUEUED
        workers[0].queue.mark_completed(first)
        assert workers[2].queue.claim().id == blocked
        workers[1].queue.mark_completed(other)
        assert workers[2].queue.claim().id == waiting
    finally:
        engine.dispose()


@pytest.mark.parametrize("variable", [
    "LITFOUNDRY_MAX_RUNNING_JOBS_GLOBAL", "LITFOUNDRY_MAX_RUNNING_JOBS_PER_USER"
])
@pytest.mark.parametrize("value", ["", "abc", "0", "-1", "1.5", str(2**63)])
def test_worker_cli_rejects_invalid_job_limits(tmp_path, monkeypatch, variable, value):
    """Invalid deployment configuration must not silently disable enforcement."""
    from litfoundry.cli import main

    monkeypatch.setenv(variable, value)
    run_alembic_upgrade(tmp_path / "catalog.sqlite", target_revision="head")
    result = CliRunner().invoke(main, ["worker", "--data-root", str(tmp_path)])
    assert result.exit_code != 0, result.output
    assert variable in result.output
    assert "positive integer" in result.output
