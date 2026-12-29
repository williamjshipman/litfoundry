"""Background job worker implementation."""

import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from uuid import uuid4

from litfoundry.auth.authorization import AccessLevel
from litfoundry.jobs.housekeeping import Housekeeper
from litfoundry.jobs.queue import HEARTBEAT_INTERVAL_SECONDS, JobQueue

logger = logging.getLogger(__name__)

SUPERVISOR_POLL_SECONDS = 1
STABLE_UPTIME_SECONDS = 60  # A child that ran this long restarts without extra delay
MAX_RESTART_DELAY_SECONDS = 60


def _install_shutdown_handler(handler: Callable) -> None:
    """Handle every shutdown signal this platform can deliver."""
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):
            pass  # Signals are only available on the main thread


class Worker:
    """A background job worker process."""

    def __init__(
        self,
        catalog_engine,
        data_root: Path,
        worker_id: Optional[str] = None,
    ):
        """Initialize a worker.

        Args:
            catalog_engine: SQLAlchemy engine for the catalogue database
            data_root: Root directory for project databases
            worker_id: Optional worker ID (auto-generated if not provided)

        """
        self.catalog_engine = catalog_engine
        self.data_root = data_root
        self.worker_id = worker_id or str(uuid4())
        self.queue = JobQueue(catalog_engine, self.worker_id)
        self._running = False
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stop = threading.Event()

    def register_handler(
        self,
        job_type: str,
        handler: Callable,
        *,
        required_role: AccessLevel | str = AccessLevel.EDITOR,
    ) -> None:
        """Register a job handler.

        Args:
            job_type: Type of job
            handler: Handler callable
            required_role: Minimum project access for this handler.

        """
        self.queue.register_handler(job_type, handler, required_role=required_role)

    def run(self) -> None:
        """Run the worker main loop.

        Continuously claims and executes jobs until interrupted.
        Handles graceful shutdown on SIGTERM and SIGINT.
        """
        logger.info(f"Worker {self.worker_id} starting")
        self._running = True

        def handle_shutdown(signum, frame):
            # Finish the current job; its lease stays renewed until it ends.
            self._running = False

        _install_shutdown_handler(handle_shutdown)

        # Start heartbeat thread
        self._start_heartbeat_thread()
        housekeeper = Housekeeper(self.catalog_engine, self.data_root)
        housekeeper.start()

        try:
            # Main loop: claim and execute jobs
            while self._running:
                try:
                    job = self.queue.claim()
                    if not job:
                        # No jobs available, sleep before trying again
                        time.sleep(1)
                        continue

                    logger.info(f"Claimed job {job.id} (type={job.type}, user={job.user_id})")

                    # Create temp directory for this job
                    job_temp_dir = self.data_root / ".jobs" / job.id
                    job_temp_dir.mkdir(parents=True, exist_ok=True)

                    try:
                        # Execute the job
                        self.queue.execute_job(job, job_temp_dir)
                        logger.info(f"Completed job {job.id}")
                    except Exception as e:
                        logger.exception(f"Failed to execute job {job.id}: {e}")
                    finally:
                        shutil.rmtree(job_temp_dir, ignore_errors=True)

                except Exception as e:
                    logger.exception(f"Error in worker main loop: {e}")
                    time.sleep(1)

        finally:
            housekeeper.stop()
            self._stop_heartbeat_thread()
            logger.info(f"Worker {self.worker_id} stopped")

    def _start_heartbeat_thread(self) -> None:
        """Start the thread that reports this worker and renews its leases."""
        if self._heartbeat_thread is not None:
            return

        def heartbeat_loop():
            # Runs until the job loop has ended, not until shutdown is requested:
            # a job still finishing must keep its lease.
            while not self._heartbeat_stop.is_set():
                try:
                    self.queue.record_heartbeat()
                    self._renew_all_leases()
                except Exception as e:
                    logger.exception(f"Error in heartbeat loop: {e}")
                self._heartbeat_stop.wait(HEARTBEAT_INTERVAL_SECONDS)

        self._heartbeat_thread = threading.Thread(
            target=heartbeat_loop,
            daemon=True,
            name=f"heartbeat-{self.worker_id}",
        )
        self._heartbeat_thread.start()
        logger.debug(f"Heartbeat thread started for worker {self.worker_id}")

    def _stop_heartbeat_thread(self) -> None:
        """Stop the heartbeat thread and withdraw this worker's heartbeat."""
        if self._heartbeat_thread is None:
            return

        self._heartbeat_stop.set()
        self._heartbeat_thread.join(timeout=5.0)
        try:
            self.queue.remove_heartbeat()
        except Exception as e:
            logger.warning(f"Could not remove the worker heartbeat: {e}")

        logger.debug(f"Heartbeat thread stopped for worker {self.worker_id}")

    def _renew_all_leases(self) -> None:
        """Renew leases until running or cancelling jobs have actually settled."""
        from sqlalchemy import text

        with self.catalog_engine.connect() as conn:
            # Cancellation is cooperative, so keep renewing until the handler finishes.
            result = conn.execute(
                text(
                    "SELECT id FROM jobs WHERE lease_owner = :owner "
                    "AND status IN ('running','cancelling')"
                ),
                {"owner": self.worker_id},
            )
            job_ids = [row[0] for row in result.fetchall()]

        for job_id in job_ids:
            try:
                self.queue._renew_lease(job_id, self.worker_id)
            except Exception as e:
                logger.warning(f"Could not renew lease for job {job_id}: {e}")


class Supervisor:
    """Supervisor process that manages worker processes and server."""

    def __init__(
        self,
        data_root: Path,
        port: int = 5080,
        mode: str = "server",
        num_workers: int = 4,
    ):
        """Initialize the supervisor.

        Args:
            data_root: Root directory for project databases
            port: Port for the server
            mode: Execution mode (server or workstation)
            num_workers: Number of worker processes to run

        """
        self.data_root = data_root
        self.port = port
        self.mode = mode
        self.num_workers = num_workers
        self._running = False
        self._child_processes: dict[str, subprocess.Popen[str]] = {}
        self._restart_backoff: dict[str, float] = {}
        self._started_at: dict[str, float] = {}
        self._next_start: dict[str, float] = {}

    def run(self) -> None:
        """Run the supervisor main loop.

        Manages the server process and worker processes.
        Restarts crashed children with exponential backoff.
        Forwards SIGTERM/SIGINT for graceful shutdown.
        """
        logger.info(f"Supervisor starting with {self.num_workers} workers")
        self._running = True

        def handle_shutdown(signum, frame):
            # Only request shutdown here. Logging or waiting for children inside
            # a signal handler can deadlock on locks the main thread holds.
            self._running = False

        _install_shutdown_handler(handle_shutdown)

        root = str(self.data_root)
        commands = {
            "server": ["serve", "--data-root", root, "--port", str(self.port), "--mode", self.mode]
        }
        for i in range(self.num_workers):
            commands[f"worker-{i}"] = ["worker", "--data-root", root]

        try:
            while self._running:
                for name, arguments in commands.items():
                    self._ensure_child(name, arguments)
                time.sleep(SUPERVISOR_POLL_SECONDS)
        finally:
            self._shutdown_children()
            logger.info("Supervisor stopped")

    def _ensure_child(self, name: str, arguments: list[str]) -> None:
        """Start a missing child, waiting longer after each quick failure."""
        now = time.monotonic()
        proc = self._child_processes.get(name)
        if proc is not None:
            exit_code = proc.poll()
            if exit_code is None:
                return
            del self._child_processes[name]
            if now - self._started_at[name] >= STABLE_UPTIME_SECONDS:
                self._restart_backoff.pop(name, None)
            self._delay_restart(name, now)
            logger.warning(f"{name} exited unexpectedly with code {exit_code}")
        if now < self._next_start.get(name, now):
            return

        try:
            # Inherit stdout/stderr: undrained child pipes would eventually
            # fill and stall otherwise healthy server/worker processes.
            proc = subprocess.Popen(
                [sys.executable, "-m", "litfoundry.cli", *arguments],
                stdout=None,
                stderr=None,
                text=True,
                start_new_session=sys.platform != "win32",
                # A separate group lets Windows children be asked to stop.
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except OSError as e:
            self._delay_restart(name, now)
            logger.error(f"Failed to start {name}: {e}")
            return
        self._child_processes[name] = proc
        self._started_at[name] = now
        logger.info(f"Started {name} (PID {proc.pid})")

    def _delay_restart(self, name: str, now: float) -> None:
        """Double a child's restart delay, up to the maximum."""
        previous = self._restart_backoff.get(name)
        delay = 1.0 if previous is None else min(previous * 2, MAX_RESTART_DELAY_SECONDS)
        self._restart_backoff[name] = delay
        self._next_start[name] = now + delay

    def _shutdown_children(self) -> None:
        """Ask all child processes to stop and wait for them to exit."""
        if not self._child_processes:
            return

        logger.info("Shutting down child processes")

        for name, proc in list(self._child_processes.items()):
            if proc and proc.poll() is None:
                logger.debug(f"Terminating {name} (PID {proc.pid})")
                try:
                    if sys.platform != "win32":
                        # The child leads its own process group.
                        os.killpg(proc.pid, signal.SIGTERM)
                    else:
                        try:
                            # Lets a worker finish its job; needs a shared console.
                            proc.send_signal(signal.CTRL_BREAK_EVENT)
                        except OSError:
                            proc.terminate()
                except Exception as e:
                    logger.warning(f"Could not terminate {name}: {e}")

        # Wait for all children to exit with timeout
        deadline = time.time() + 30
        for name, proc in self._child_processes.items():
            timeout = max(0, deadline - time.time())
            if proc and proc.poll() is None:
                logger.debug(f"Waiting for {name} to exit (timeout {timeout}s)")
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    logger.warning(f"{name} did not exit, killing")
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception as e:
                        logger.error(f"Could not kill {name}: {e}")

        self._child_processes.clear()
        logger.info("All child processes terminated")
