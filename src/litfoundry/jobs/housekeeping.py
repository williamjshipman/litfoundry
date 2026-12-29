"""Periodic maintenance that workers share."""

import logging
import threading
from collections.abc import Callable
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
        # Runs that maintenance interrupted, by the time recorded for them. Kept here
        # because the catalogue cannot be changed during maintenance.
        self._interrupted: dict[str, str] = {}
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
            self.run_due(datetime.now(timezone.utc))
            self._stop.wait(POLL_SECONDS)

    def run_due(self, now: datetime) -> None:
        """Run every task whose interval has passed, whether or not another one fails."""
        self._run("ad_revalidation", self._revalidation_interval, now, self._revalidate)
        retention = self.trash_retention
        if retention is not None:
            self._run(
                "trash_purge",
                lambda: PURGE_INTERVAL,
                now,
                lambda: purge_trash(self.coordinator, self.data_root.resolve(), retention, now),
            )
        self._run(
            "project_check",
            lambda: CHECK_INTERVAL,
            now,
            lambda: check_projects(self.coordinator, self.data_root.resolve(), self._stop.is_set),
        )

    def _run(
        self,
        task: str,
        get_interval: Callable[[], timedelta | None],
        now: datetime,
        action: Callable[[], object],
    ) -> None:
        """Run one task if it is due; without an interval it is switched off."""
        try:
            interval = get_interval()
            if interval is None or not self._claim(task, interval, now):
                return
            try:
                action()
            except BarrierFrozen:
                self._interrupted[task] = now.isoformat()
                raise
        except BarrierFrozen:
            logger.debug("Housekeeping task %s postponed during maintenance", task)
        except Exception:
            logger.exception("Housekeeping task %s failed", task)

    def _revalidate(self) -> None:
        run_ad_revalidation(
            self.coordinator, data_root=self.data_root, should_stop=self._stop.is_set
        )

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
            if value is None or value == self._interrupted.get(task):
                return True
            # A time in the future means the clock was corrected.
            return not timedelta(0) <= now - datetime.fromisoformat(value) < interval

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
