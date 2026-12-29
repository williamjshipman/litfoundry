"""Worker, supervisor and queue behaviour that operators and users rely on."""

import json
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from litfoundry.cli import main
from litfoundry.jobs import JobQueue, JobResult, JobStatus, NonRetryableError, RetryableError
from litfoundry.jobs.worker import Supervisor, Worker
from litfoundry.logging import setup_logging, shutdown_logging
from litfoundry.status import check_status
from tests.conftest import create_test_project


@pytest.fixture
def engine(app):
    """Return the initialized catalogue's engine."""
    engine = app.config["write_coordinator"].catalog_engine
    JobQueue(engine, "test-worker").remove_heartbeat()  # this file starts its own workers
    return engine


@pytest.fixture
def user_id(admin_user_local):
    """Return a requester with full access."""
    return admin_user_local.id


def _run(queue, tmp_path, handler):
    queue.register_handler("probe", handler)
    job = queue.claim()
    queue.execute_job(job, tmp_path)
    return queue.get_job(job.id)


def _make_due(engine):
    with engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET not_before='2000-01-01 00:00:00.000000'"))


def test_retryable_failures_back_off_exponentially(engine, user_id, tmp_path):
    """Each retry must wait longer than the one before it."""
    queue = JobQueue(engine)
    queue.enqueue("probe", user_id, max_attempts=3)

    def fail(_ctx):
        raise RetryableError("Try later", "TEMPORARY_ERROR")

    delays = []
    for _attempt in range(2):
        before = datetime.now(timezone.utc)
        job = _run(queue, tmp_path, fail)
        assert job.status == JobStatus.QUEUED
        delays.append((job.not_before - before).total_seconds())
        assert queue.claim() is None
        _make_due(engine)
    assert delays[0] >= 1
    assert delays[1] >= 1.9 * delays[0]
    assert _run(queue, tmp_path, fail).status == JobStatus.FAILED


def test_started_at_records_when_the_job_first_ran(engine, user_id, tmp_path):
    """The job API must be able to report a start time."""
    queue = JobQueue(engine)
    queue.enqueue("probe", user_id)
    job = _run(queue, tmp_path, lambda _ctx: JobResult(JobStatus.COMPLETED))
    assert job.created_at <= job.started_at <= job.completed_at


def test_concurrent_submissions_share_one_job(engine, user_id):
    """The same idempotency key must return one job even under a race."""
    queue = JobQueue(engine)
    for round_number in range(10):
        gate = threading.Barrier(4)

        def submit(_index, gate=gate, key=f"key-{round_number}"):
            gate.wait()
            return queue.enqueue("probe", user_id, idempotency_key=key)

        with ThreadPoolExecutor(4) as pool:
            assert len(set(pool.map(submit, range(4)))) == 1


@pytest.mark.parametrize(
    "scope",
    [
        "not json",
        "[]",
        '{"scope": "everything"}',
        '{"scope": "records"}',
        '{"scope": "records", "work_ids": [1]}',
    ],
)
def test_enqueue_rejects_malformed_scope(engine, user_id, scope):
    """A malformed scope must be refused before it reaches the queue."""
    with pytest.raises(ValueError, match="scope"):
        JobQueue(engine).enqueue("probe", user_id, scope_json=scope)


def test_malformed_scope_in_the_queue_does_not_block_other_jobs(engine, user_id):
    """One damaged row must not stop every worker from claiming."""
    queue = JobQueue(engine)
    damaged = queue.enqueue("probe", user_id, priority=90)
    with engine.begin() as conn:
        conn.execute(text("UPDATE jobs SET scope_json='{broken' WHERE id=:id"), {"id": damaged})
    healthy = queue.enqueue("probe", user_id)
    assert queue.claim().id == healthy
    assert queue.get_job(damaged).status == JobStatus.FAILED


def test_unexpected_errors_are_not_shown_to_project_viewers(engine, user_id, tmp_path):
    """Raw exception text can hold paths, SQL or secrets."""
    queue = JobQueue(engine)
    queue.enqueue("probe", user_id)

    def explode(_ctx):
        raise OSError(r"C:\private\data password=HUNTER2")

    job = _run(queue, tmp_path, explode)
    assert (job.error_code, job.error_cause) == ("JOB_FAILED", "INTERNAL_ERROR")
    assert "private" not in job.error_message and "HUNTER2" not in job.error_message


def test_typed_error_messages_are_redacted(engine, user_id, tmp_path):
    """Handlers write their own messages, which may quote a secret by mistake."""
    queue = JobQueue(engine)
    queue.enqueue("probe", user_id)

    def fail(_ctx):
        raise NonRetryableError("Source refused token=HUNTER2", "DENIED", "SOURCE_ACCESS_DENIED")

    job = _run(queue, tmp_path, fail)
    assert "Source refused" in job.error_message and "HUNTER2" not in job.error_message


def test_append_jobs_run_alongside_a_project_job(engine, user_id):
    """The write-coordination spec lets imports run while a lease is held."""
    project_id = create_test_project(engine, user_id)
    queue = JobQueue(engine)
    for scope in ("project", "append"):
        queue.enqueue("probe", user_id, project_id, scope_json=json.dumps({"scope": scope}))
    assert queue.claim() and queue.claim()


def test_idle_worker_reports_a_heartbeat_and_stopping_removes_it(app, engine):
    """Readiness must know about workers that are waiting for jobs."""
    root = Path(app.config["DATA_ROOT"])
    check = check_status(root)
    assert check["checks"]["job_queue"]["status"] == "failed"
    assert check["healthy"] is False

    worker = Worker(engine, root, "idle-worker")
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not JobQueue(engine).get_queue_health()["worker_heartbeats"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        health = JobQueue(engine).get_queue_health()["worker_heartbeats"]
        assert [(w["worker_id"], w["status"]) for w in health] == [("idle-worker", "active")]
        assert check_status(root)["checks"]["job_queue"]["status"] == "ok"
    finally:
        worker._running = False
        thread.join(20)
    assert JobQueue(engine).get_queue_health()["worker_heartbeats"] == []


def test_silent_worker_fails_readiness(app, engine):
    """A worker that stopped reporting within the lease period is not healthy."""
    JobQueue(engine, "silent").record_heartbeat()
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE worker_heartbeats SET last_heartbeat_at=:old"),
            {"old": datetime.now(timezone.utc) - timedelta(minutes=5)},
        )
    checks = check_status(Path(app.config["DATA_ROOT"]))["checks"]
    assert checks["job_queue"]["status"] == "failed"


def test_shutdown_keeps_renewing_the_lease_until_the_job_ends(app, engine, user_id, monkeypatch):
    """A shutdown request must not let another worker claim the running job."""
    monkeypatch.setattr("litfoundry.jobs.worker.HEARTBEAT_INTERVAL_SECONDS", 0.05)
    worker = Worker(engine, Path(app.config["DATA_ROOT"]), "stopping")
    renewed = []
    original = worker._renew_all_leases

    def renew():
        renewed.append(worker._running)
        original()

    monkeypatch.setattr(worker, "_renew_all_leases", renew)

    def handler(_ctx):
        worker._running = False
        count = len(renewed)
        deadline = time.monotonic() + 5
        while len(renewed) < count + 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        return JobResult(JobStatus.COMPLETED)

    worker.register_handler("probe", handler)
    worker.queue.enqueue("probe", user_id)
    worker.run()
    assert renewed.count(False) >= 3
    assert not worker._heartbeat_thread.is_alive()


def _supervise(monkeypatch, tmp_path, poll, iterations):
    """Run the supervisor on a fake clock, recording when each child starts."""
    clock = [0.0]
    starts = []
    supervisor = Supervisor(tmp_path, num_workers=0)

    def popen(_command, **_kwargs):
        starts.append(clock[0])
        process = Mock()
        started = clock[0]
        process.poll.side_effect = lambda: poll(clock[0] - started)
        return process

    def sleep(seconds):
        clock[0] += seconds
        if clock[0] > iterations:
            supervisor._running = False

    monkeypatch.setattr("litfoundry.jobs.worker.subprocess.Popen", popen)
    monkeypatch.setattr("litfoundry.jobs.worker.signal.signal", lambda *_args: None)
    monkeypatch.setattr("litfoundry.jobs.worker.time.sleep", sleep)
    monkeypatch.setattr("litfoundry.jobs.worker.time.monotonic", lambda: clock[0])
    supervisor.run()
    return starts


def test_supervisor_backs_off_from_a_crash_loop(monkeypatch, tmp_path):
    """A child that keeps crashing must be restarted less and less often."""
    starts = _supervise(monkeypatch, tmp_path, lambda _uptime: 1, 300)
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:], strict=False)]
    assert gaps[0] <= 5
    assert gaps[-1] >= 30
    assert max(gaps) <= 70


def test_supervisor_forgets_backoff_after_a_stable_run(monkeypatch, tmp_path):
    """One crash after a long healthy run must be repaired quickly."""
    starts = _supervise(monkeypatch, tmp_path, lambda uptime: 1 if uptime > 100 else None, 500)
    assert len(starts) >= 4
    assert all(b - a <= 110 for a, b in zip(starts, starts[1:], strict=False))


def test_supervisor_signal_handler_only_requests_shutdown(monkeypatch, tmp_path):
    """Waiting for children inside a signal handler can deadlock."""
    handlers = {}
    supervisor = Supervisor(tmp_path, num_workers=0)
    stopped = []
    monkeypatch.setattr(supervisor, "_shutdown_children", lambda: stopped.append(True))
    monkeypatch.setattr(supervisor, "_ensure_child", lambda *_args: None)
    monkeypatch.setattr(
        "litfoundry.jobs.worker.signal.signal", lambda number, fn: handlers.update({number: fn})
    )

    def sleep(_seconds):
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert stopped == []

    monkeypatch.setattr("litfoundry.jobs.worker.time.sleep", sleep)
    supervisor.run()
    assert stopped == [True]


def test_worker_process_logs_to_its_own_file_and_stops_gracefully(
    app, engine, client, admin_user_local
):
    """Admin Logs must show worker entries written by a separate process."""
    root = Path(app.config["DATA_ROOT"])
    windows = sys.platform == "win32"
    process = subprocess.Popen(
        [sys.executable, "-m", "litfoundry.cli", "worker", "--data-root", str(root)],
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while check_status(root)["checks"]["job_queue"]["status"] != "ok":
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.2)
        process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
        output, _ = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert process.returncode == 0, output
    logs = client.get("/api/v1/admin/logs?process=litfoundry-worker").json["logs"]
    messages = [entry["message"] for entry in logs]
    assert any("starting" in message for message in messages)
    assert any("stopped" in message for message in messages)


def test_admin_logs_merge_processes_newest_first(app, client, admin_user_local):
    """Entries from every process must appear in one time-ordered list."""
    logs = Path(app.config["DATA_ROOT"]) / "logs"

    def entry(second, process):
        return json.dumps(
            {
                "timestamp": f"2026-01-01T00:00:0{second}.000Z",
                "level": "ERROR",
                "process": process,
                "message": f"Zoë {second}",
            },
            ensure_ascii=False,
        )

    (logs / "litfoundry.log").write_text(
        entry(1, "server") + "\n" + entry(3, "server") + "\n", encoding="utf-8"
    )
    (logs / "litfoundry-worker-1.log").write_text(entry(2, "worker") + "\n", encoding="utf-8")
    data = client.get("/api/v1/admin/logs").json
    assert [item["message"] for item in data["logs"]] == ["Zoë 3", "Zoë 2", "Zoë 1"]
    assert (data["total"], data["filtered"]) == (3, 3)
    data = client.get("/api/v1/admin/logs?limit=1").json
    assert [item["message"] for item in data["logs"]] == ["Zoë 3"]
    assert (data["total"], data["filtered"]) == (3, 3)
    for limit in ("0", "-5"):
        assert client.get(f"/api/v1/admin/logs?limit={limit}").json["limit"] == 1


def test_supervisor_writes_its_own_log(app, monkeypatch):
    """Restart messages are useless if they never reach the log directory."""
    root = Path(app.config["DATA_ROOT"])
    monkeypatch.setattr(Supervisor, "_ensure_child", lambda *_args: None)
    monkeypatch.setattr(Supervisor, "_shutdown_children", lambda _self: None)
    monkeypatch.setattr(
        "litfoundry.jobs.worker.time.sleep", lambda _s: (_ for _ in ()).throw(KeyboardInterrupt)
    )
    result = CliRunner().invoke(main, ["supervise", "--data-root", str(root), "--workers", "1"])
    assert result.exit_code == 0, result.output
    assert "Supervisor starting" in (root / "logs" / "litfoundry-supervisor.log").read_text()


def test_two_workers_never_share_a_log_file(tmp_path):
    """Sharing a rotating file between processes breaks rotation on Windows."""
    from litfoundry.logging import claim_worker_log

    (tmp_path / "logs").mkdir()
    first, second = claim_worker_log(tmp_path), claim_worker_log(tmp_path)
    try:
        assert first.file_name != second.file_name
    finally:
        first.release()
    # Removing the lock file would let two later workers lock different files
    # with the same name, because POSIX can delete a file that is in use.
    assert (tmp_path / "logs" / f".{Path(first.file_name).stem}.lock").exists()
    third = claim_worker_log(tmp_path)
    assert third.file_name == first.file_name  # names are reused, so total size stays bounded
    second.release()
    third.release()
    setup_logging(tmp_path, file_name=first.file_name)
    shutdown_logging()
    assert (tmp_path / "logs" / first.file_name).exists()
