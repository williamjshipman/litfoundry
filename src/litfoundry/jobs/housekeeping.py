"""Periodic maintenance that workers share."""

import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from litfoundry.catalog import DirectoryConfig
from litfoundry.config import Config
from litfoundry.directory.revalidation import run_ad_revalidation
from litfoundry.jobs.write import BarrierFrozen, WriteCoordinator
from litfoundry.project_health import check_projects
from litfoundry.project_housekeeping import purge_trash

logger = logging.getLogger(__name__)

POLL_SECONDS = 30  # How often each worker looks for due tasks
PURGE_INTERVAL = timedelta(hours=1)
CHECK_INTERVAL = timedelta(days=1)


class Housekeeper:
    """Runs due tasks outside the job loop, once across all workers."""

    def __init__(self, engine: Engine, data_root: Path):
        """Prepare a scheduler; it does nothing until started."""
        self.engine = engine
        self.data_root = data_root
        self.coordinator = WriteCoordinator(engine)
        self.trash_retention = Config.trash_retention()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start checking for due tasks in the background."""
        self._thread = threading.Thread(target=self._loop, daemon=True, name="housekeeping")
        self._thread.start()

    def stop(self) -> None:
        """Stop after the step in progress, without waiting out a network timeout."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due(datetime.now(timezone.utc))
            except BarrierFrozen:
                logger.debug("Housekeeping postponed during maintenance")
            except Exception:
                logger.exception("Housekeeping failed")
            self._stop.wait(POLL_SECONDS)

    def run_due(self, now: datetime) -> None:
        """Run every task whose interval has passed."""
        interval = self._revalidation_interval()
        if interval is not None and self._claim("ad_revalidation", interval, now):
            run_ad_revalidation(
                self.coordinator, data_root=self.data_root, should_stop=self._stop.is_set
            )
        if self.trash_retention is not None and self._claim("trash_purge", PURGE_INTERVAL, now):
            purge_trash(self.coordinator, self.data_root.resolve(), self.trash_retention, now)
        if self._claim("project_check", CHECK_INTERVAL, now):
            check_projects(self.coordinator, self.data_root.resolve(), self._stop.is_set)

    def _revalidation_interval(self) -> timedelta | None:
        with Session(self.engine) as session:
            config = session.get(DirectoryConfig, 1)
            if config is None or not config.enabled:
                return None
            return timedelta(minutes=config.revalidation_interval_minutes)

    def _claim(self, task: str, interval: timedelta, now: datetime) -> bool:
        """Record a run if the task is due, so that only one worker performs it."""
        key = f"housekeeping.{task}"

        def due(conn) -> bool:
            value = conn.execute(
                text("SELECT value FROM system_settings WHERE key = :key"), {"key": key}
            ).scalar()
            # A time in the future means the clock was corrected.
            return value is None or not timedelta(0) <= now - datetime.fromisoformat(value) < (
                interval
            )

        with self.engine.connect() as conn:
            if not due(conn):
                return False
        with self.coordinator.write_unit(), self.engine.begin() as conn:
            conn.execute(text("BEGIN IMMEDIATE"))
            if not due(conn):
                return False
            conn.execute(
                text("""
                    INSERT INTO system_settings (key, value, last_updated)
                    VALUES (:key, :now, :now)
                    ON CONFLICT(key) DO UPDATE
                        SET value = excluded.value, last_updated = excluded.last_updated
                """),
                {"key": key, "now": now.isoformat()},
            )
            return True
