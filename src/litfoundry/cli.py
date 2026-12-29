"""LitFoundry command-line interface."""

import sys
from pathlib import Path

import click

from litfoundry import __version__
from litfoundry.config import Config
from litfoundry.process_lock import ProcessLock


@click.group()
@click.version_option(version=__version__, prog_name="litfoundry")
def main() -> None:
    """LitFoundry: systematic literature reviews and bibliometric analysis."""
    pass


@main.command()
@click.option(
    "--data-root",
    type=click.Path(file_okay=False, dir_okay=True, writable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
def init(data_root: str | None) -> None:
    """Initialize a new LitFoundry data root."""
    from litfoundry.initialization import initialize_data_root

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        initialize_data_root(root)
        click.echo(f"Initialized LitFoundry data root at: {root}", err=False)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command()
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, readable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
@click.option(
    "--port",
    type=int,
    default=5080,
    envvar="LITFOUNDRY_PORT",
    help="Port to listen on (default: 5080).",
)
@click.option(
    "--mode",
    type=click.Choice(["server", "workstation"]),
    envvar="LITFOUNDRY_RUN_MODE",
    required=True,
    help="Execution mode: server (behind proxy) or workstation (local only). Required.",
)
def serve(data_root: str | None, port: int, mode: str) -> None:
    """Start the web server only, without background workers.

    To start LitFoundry, use litfoundry supervise. Without a worker no jobs or
    housekeeping run, and litfoundry status reports a failure.
    """
    from litfoundry.server import start_server

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        start_server(root, port=port, mode=mode)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.group()
def admin() -> None:
    """Administration commands (host-only access required)."""
    pass


@admin.command("reset-password")
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, writable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
def admin_reset_password(data_root: str | None) -> None:
    """Reset the admin account password (host-only recovery).

    This command requires operating system access to the data root and is
    not accessible through the web API. It revokes all admin sessions and
    records an audit event.
    """
    from datetime import datetime, timezone
    from pathlib import Path
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from litfoundry.auth import LocalProvider
    from litfoundry.catalog import AuditEvent, User, create_catalog_engine

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        # Connect to catalog
        catalog_path = root / "catalog.sqlite"
        engine = create_catalog_engine(catalog_path)
        session_factory = sessionmaker(bind=engine)
        session = session_factory()

        # Find admin user
        admin = session.query(User).filter_by(role="admin").first()
        if not admin:
            click.echo("Error: No admin account found", err=True)
            sys.exit(1)

        # Prompt for new password
        while True:
            password = click.prompt("New admin password", hide_input=True, confirmation_prompt=True)
            if len(password) < 8:
                click.echo("Error: Password must be at least 8 characters", err=True)
                continue
            break

        # Reset password
        provider = LocalProvider()
        provider.change_password(admin, password, session)

        # Increment session_version to revoke all sessions
        admin.session_version += 1

        # Record audit event
        audit = AuditEvent(
            id=str(uuid4()),
            actor_user_id=None,  # Host action, no user
            action="admin_password_reset",
            resource_type="user",
            resource_id=admin.id,
            status="success",
            created_at=datetime.now(timezone.utc),
        )
        session.add(audit)

        session.commit()
        session.close()

        click.echo("Admin password reset successfully", err=False)

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command("bootstrap-token")
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, writable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
def bootstrap_token(data_root: str | None) -> None:
    """Issue a new bootstrap token for setup (while setup is pending).

    Generates a new single-use token valid for 30 minutes.
    Only works when no admin account exists yet.
    """
    from datetime import datetime, timezone
    from pathlib import Path

    from sqlalchemy.orm import sessionmaker

    from litfoundry.auth.bootstrap import (
        generate_bootstrap_token,
        get_bootstrap_token_expiry_time,
        hash_bootstrap_token,
        write_bootstrap_token_file,
    )
    from litfoundry.catalog import BootstrapToken, User, create_catalog_engine

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        # Connect to catalog
        catalog_path = root / "catalog.sqlite"
        engine = create_catalog_engine(catalog_path)
        session_factory = sessionmaker(bind=engine)
        session = session_factory()

        # Check if admin exists (setup complete)
        admin = session.query(User).filter_by(role="admin").first()
        if admin:
            click.echo("Error: Setup is already complete", err=True)
            sys.exit(1)

        # Generate new token
        token = generate_bootstrap_token()
        token_hash = hash_bootstrap_token(token)
        now = datetime.now(timezone.utc)
        expires_at = get_bootstrap_token_expiry_time(now)

        # Delete any old unconsumed tokens
        session.query(BootstrapToken).filter_by(consumed_at=None).delete()

        # Store new token hash in database
        boot_token = BootstrapToken(
            token_hash=token_hash,
            expires_at=expires_at,
            consumed_at=None,
        )
        session.add(boot_token)
        session.commit()

        # Write token file
        try:
            write_bootstrap_token_file(root, token)
            click.echo(f"Bootstrap token written to {root / 'bootstrap-token.txt'}", err=False)
        except Exception as e:
            click.echo(f"Warning: Could not write token file: {e}", err=True)

        # Display token (only on first generation; warn about file write)
        click.echo("", err=False)
        click.echo("Bootstrap Token (valid for 30 minutes):", err=False)
        click.echo(token, err=False)
        click.echo("", err=False)
        click.echo("Use this token with: POST /api/v1/setup/admin", err=False)

        session.close()

    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command()
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, writable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
def reconcile(data_root: str | None) -> None:
    """Repair project folders and catalogue entries after a crash.

    Fixes and reports each of these:
    - Projects whose creation never finished
    - Project folders without a catalogue entry (moved to trash)
    - Projects whose deletion never finished

    Waits for running writes and briefly blocks new ones.
    """
    from litfoundry.catalog import create_catalog_engine
    from litfoundry.jobs.write import WriteCoordinator
    from litfoundry.project_housekeeping import reconcile_projects

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        engine = create_catalog_engine(root / "catalog.sqlite", require_existing=True)
        reported = False

        def report(line: str) -> None:
            nonlocal reported
            reported = True
            click.echo(f"  {line}")

        try:
            repairs = reconcile_projects(WriteCoordinator(engine), root.resolve(), report)
        finally:
            engine.dispose()
        if repairs:
            summary = f"{repairs} action(s) taken"
        else:
            summary = "Nothing repaired, see above" if reported else "No issues found"
        click.echo(f"Reconciliation completed: {summary}")
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command("migrate")
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, writable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Confirm all server and worker processes are stopped (required before schema v7).",
)
def migrate(data_root: str | None, offline: bool) -> None:
    """Back up and migrate the catalogue and registered project databases."""
    import json
    from contextlib import ExitStack
    from datetime import datetime, timezone
    from uuid import uuid4

    from sqlalchemy import text

    from litfoundry.catalog import create_catalog_engine, run_alembic_upgrade
    from litfoundry.filesystem import validate_contained_path
    from litfoundry.jobs.write import WriteCoordinator
    from litfoundry.project_migrations import (
        backup_database,
        get_latest_project_schema_version,
        get_project_schema_version,
        restore_database,
        run_alembic_upgrade_project,
        run_integrity_check,
    )
    from litfoundry.status import (
        get_catalogue_schema_version,
        get_expected_catalogue_schema_version,
    )

    root = Path(data_root) if data_root else Config.get_default_data_root()
    catalog_path = root / "catalog.sqlite"
    owner = str(uuid4())
    # The exclusive marker also protects pre-v7 offline migrations, which do
    # not have a barrier table. Never discard another operation's marker.
    lock_path = root / ".migration-lock"
    lock_acquired = False
    # Held while migrating, so recovery can tell a live migration from a crashed one.
    process_lock = ProcessLock(lock_path)
    try:
        if not catalog_path.is_file():
            raise RuntimeError("Catalogue not found; run litfoundry init first")
        try:
            with lock_path.open("x", encoding="utf-8") as lock:
                lock_acquired = True
                lock.write(owner)
        except FileExistsError as exc:
            raise RuntimeError(
                "Another migration holds the migration marker. If it crashed, stop all "
                "LitFoundry processes and run litfoundry recover --offline."
            ) from exc
        if not process_lock.acquire(create=False):
            raise RuntimeError("Recovery is running; try again when it has finished")

        version = get_catalogue_schema_version(catalog_path)
        expected = get_expected_catalogue_schema_version()
        if version == 0 or version > expected:
            raise RuntimeError(f"Unsupported catalogue schema v{version}")
        if version < 7 and not offline:
            raise RuntimeError(
                "Catalogue predates the write barrier. Stop all LitFoundry server and worker "
                "processes, then rerun litfoundry migrate --offline."
            )

        engine = create_catalog_engine(catalog_path, require_existing=True)
        with ExitStack() as stack:
            stack.callback(engine.dispose)
            coordinator = WriteCoordinator(engine)
            maintenance_token = None
            barrier_token = None

            def record_result(outcome: str, failed_projects: list[str]) -> None:
                # Store only outcome metadata, not exception details or secrets.
                with engine.begin() as conn:
                    conn.execute(
                        text("""
                        INSERT INTO system_settings (key, value, last_updated)
                        VALUES ('last_migration_run', :value, CURRENT_TIMESTAMP)
                        ON CONFLICT(key) DO UPDATE SET
                        value=excluded.value, last_updated=excluded.last_updated
                        """),
                        {
                            "value": json.dumps(
                                {
                                    "status": outcome,
                                    "finished_at": datetime.now(timezone.utc).isoformat(),
                                    "failed_projects": failed_projects,
                                }
                            )
                        },
                    )

            def acquire_barrier():
                nonlocal maintenance_token, barrier_token
                # Keep the named maintenance lease for other maintenance operations
                # and the actual write barrier for all application-data writers.
                maintenance_token = coordinator.acquire_system_lease(
                    "maintenance", owner, duration_seconds=86400
                )
                stack.callback(coordinator.release_system_lease, "maintenance", maintenance_token)
                barrier_token = coordinator.acquire_system_lease(
                    "write-barrier", owner, duration_seconds=86400
                )
                stack.callback(coordinator.release_system_lease, "write-barrier", barrier_token)
                coordinator.raise_barrier(owner, barrier_token)
                if not coordinator.freeze_barrier(owner, barrier_token):
                    raise RuntimeError(
                        "Could not drain active writers; no migrations performed. If no write "
                        "is running, stop all LitFoundry processes and run "
                        "litfoundry recover --offline."
                    )

            def check_barrier():
                # Renew both leases together only for this live fencing generation.
                with engine.begin() as conn:
                    for name, token in (
                        ("maintenance", maintenance_token),
                        ("write-barrier", barrier_token),
                    ):
                        state_filter = "AND state='frozen'" if name == "write-barrier" else ""
                        result = conn.execute(
                            text(f"""
                            UPDATE system_leases SET expires_at=datetime('now', '+1 day')
                            WHERE lease_key=:name AND owner=:owner AND fencing_token=:token
                            AND julianday(expires_at)>julianday('now') {state_filter}
                        """),
                            {"name": name, "owner": owner, "token": token},
                        )
                        if result.rowcount != 1:
                            raise RuntimeError("Migration maintenance lease or write barrier lost")

            if version >= 7:
                acquire_barrier()
                check_barrier()
            else:
                with engine.connect() as conn:
                    if (
                        version >= 4
                        and conn.execute(
                            text("""
                        SELECT COUNT(*) FROM system_leases
                        WHERE holder_id IS NOT NULL AND julianday(expires_at)>julianday('now')
                    """)
                        ).scalar_one()
                    ):
                        raise RuntimeError("A legacy maintenance lease is still held")
                    # Even offline, an abandoned writer must be resolved explicitly.
                    if (
                        version >= 6
                        and conn.execute(text("SELECT COUNT(*) FROM active_writers")).scalar_one()
                    ):
                        raise RuntimeError(
                            "Active writers remain; run litfoundry recover --offline first"
                        )

            backup_dir = (
                root
                / "backup_staging"
                / (f"migrate-{datetime.now(timezone.utc):%Y%m%d_%H%M%S}-{owner}")
            )
            click.echo("Migrating catalogue...")
            catalog_backup = backup_database(catalog_path, backup_dir, "catalog_backup.sqlite")
            click.echo(f"  Backup: {catalog_backup}")
            if version >= 7:
                check_barrier()
            try:
                # SQLite DDL is transactional when BEGIN is explicit. Operational
                # writes may occur before this lock is acquired; rolling back this
                # transaction preserves them instead of restoring a stale snapshot.
                with engine.begin() as migration_connection:
                    migration_connection.execute(text("BEGIN IMMEDIATE"))
                    run_alembic_upgrade(catalog_path, "head", connection=migration_connection)
                    if migration_connection.execute(text("PRAGMA integrity_check")).all() != [
                        ("ok",)
                    ]:
                        raise RuntimeError("Catalogue integrity check failed")
                    revision = migration_connection.execute(
                        text("SELECT version_num FROM alembic_version")
                    ).scalar_one()
                    if int(revision.split("_")[0]) != expected:
                        raise RuntimeError("Catalogue schema did not reach the expected version")
            except Exception:
                record_result("catalogue_failed", [])
                click.echo(
                    "Catalogue migration failed; transaction rolled back, backup retained",
                    err=True,
                )
                raise
            if version < 7:
                # The confirmed offline migration has now installed the barrier.
                acquire_barrier()
            check_barrier()
            click.echo("  Catalogue upgraded")

            with engine.connect() as conn:
                projects = conn.execute(
                    text("""
                    SELECT id, relative_path, project_schema_version
                    FROM project_directory
                    WHERE state_code NOT IN ('deleting', 'provisioning', 'deleted')
                    ORDER BY id
                """)
                ).fetchall()

            latest = get_latest_project_schema_version()
            failed_projects: list[str] = []
            click.echo(f"Migrating projects ({len(projects)})...")
            for project_id, relative_path, recorded_version in projects:
                check_barrier()
                backup_path: Path | None = None
                project_db: Path | None = None
                try:
                    project_dir = validate_contained_path(root, Path(relative_path))
                    project_db = validate_contained_path(project_dir, Path("project.sqlite"))
                    if not project_db.is_file():
                        raise RuntimeError("Project database not found")
                    current = get_project_schema_version(project_dir)
                    if current > latest:
                        raise RuntimeError("Project schema is newer than this installation")
                    if current < latest:
                        backup_path = backup_database(
                            project_db, backup_dir, f"{uuid4()}_project_backup.sqlite"
                        )
                        click.echo(f"  {project_id} backup: {backup_path}")
                        check_barrier()
                        run_alembic_upgrade_project(project_dir, "head")
                    is_ok, error = run_integrity_check(project_dir)
                    if not is_ok or get_project_schema_version(project_dir) != latest:
                        raise RuntimeError(
                            f"Project verification failed: {error or 'schema mismatch'}"
                        )
                    check_barrier()
                    with engine.begin() as conn:
                        conn.execute(
                            text("""
                            UPDATE project_directory SET project_schema_version=:version
                            WHERE id=:id
                        """),
                            {"version": latest, "id": project_id},
                        )
                    click.echo(f"  {project_id}: v{current} -> v{latest}")
                except Exception as exc:
                    failed_projects.append(project_id)
                    check_barrier()
                    if backup_path is not None and project_db is not None:
                        restore_database(backup_path, project_db)
                        click.echo(f"  {project_id}: restored from backup", err=True)
                    check_barrier()
                    with engine.begin() as conn:
                        if recorded_version == latest:
                            conn.execute(
                                text("""
                                UPDATE project_directory SET state_code='error'
                                WHERE id=:id
                            """),
                                {"id": project_id},
                            )
                        # Older versions remain unavailable via the schema gate,
                        # preserving their previous ready/archived state for retry.
                    click.echo(f"  {project_id}: failed ({exc})", err=True)
            record_result("project_failed" if failed_projects else "success", failed_projects)
            if failed_projects:
                raise RuntimeError("Migration completed with errors")
        click.echo("Migration completed successfully")
    except Exception as exc:
        click.echo(f"Migration failed: {exc}", err=True)
        sys.exit(1)
    finally:
        process_lock.release(unlink=False)
        if lock_acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except PermissionError:
                pass  # Recovery has it open, and will remove it.


@main.command("recover")
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, writable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Confirm all LitFoundry server, worker and supervisor processes are stopped.",
)
def recover(data_root: str | None, offline: bool) -> None:
    """Clear write registrations and maintenance locks left by a crash.

    LitFoundry normally recovers from crashes by itself. Use this command only
    when another command tells you to, after stopping every LitFoundry process.
    """
    from sqlalchemy import inspect, text

    from litfoundry.catalog import create_catalog_engine
    from litfoundry.jobs.write import WriteCoordinator

    root = Path(data_root) if data_root else Config.get_default_data_root()
    marker = root / ".migration-lock"
    marker_lock = ProcessLock(marker)
    try:
        if not offline:
            raise RuntimeError(
                "Stop all LitFoundry processes, then rerun litfoundry recover --offline"
            )
        engine = create_catalog_engine(root / "catalog.sqlite", require_existing=True)
        try:
            if marker.exists() and not marker_lock.acquire(create=False):
                raise RuntimeError("A migration is still running")
            tables = inspect(engine).get_table_names()
            if "active_writers" in tables:
                if WriteCoordinator(engine).live_writers():
                    raise RuntimeError("A LitFoundry process is still running a write")
                with engine.begin() as conn:
                    cleared = conn.execute(text("DELETE FROM active_writers")).rowcount
                click.echo(f"Cleared {cleared} abandoned write registration(s)")
            if "system_leases" in tables:
                columns = {c["name"] for c in inspect(engine).get_columns("system_leases")}
                # Crashed maintenance would otherwise block writes until its leases expire.
                release = "holder_id=NULL, expires_at=CURRENT_TIMESTAMP"
                if "owner" in columns:
                    release += ", owner=NULL, state='released'"
                with engine.begin() as conn:
                    released = conn.execute(
                        text(f"UPDATE system_leases SET {release} WHERE holder_id IS NOT NULL")
                    ).rowcount
                click.echo(f"Released {released} maintenance lease(s)")
            if marker.exists():
                marker_lock.release(unlink=False)
                marker.unlink(missing_ok=True)
                click.echo("Cleared the lock of an interrupted migration")
        finally:
            engine.dispose()
        click.echo("Recovery completed")
    except Exception as exc:
        click.echo(f"Recovery failed: {exc}", err=True)
        sys.exit(1)
    finally:
        marker_lock.release(unlink=False)


@main.command()
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, readable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
def status(data_root: str | None) -> None:
    """Check the status of a LitFoundry installation.

    Displays health checks and exits non-zero if any critical checks fail.
    """
    from litfoundry.status import check_status

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        result = check_status(root)

        # Print header with overall status
        status_str = result["status"].upper()
        click.echo(f"LitFoundry Status: {status_str}", err=False)
        click.echo(f"Version: {result['version']}", err=False)
        click.echo(f"Python: {result['python_version']}")
        click.echo(f"Framework: {result['framework']}")
        click.echo(f"Database: {result['database']}")
        click.echo("", err=False)

        # Print individual checks
        click.echo("Health Checks:", err=False)
        for check_name, check_result in result["checks"].items():
            status_val = check_result.get("status", "unknown").upper()
            reason = check_result.get("reason", "")
            path = check_result.get("path", "")
            free_mb = check_result.get("free_mb", "")

            # Format output for each check
            line = f"  {check_name}: {status_val}"
            if reason:
                line += f" ({reason})"
            elif path:
                line += f" ({path})"
            elif free_mb:
                line += f" ({free_mb} MB)"

            click.echo(line, err=False)

        click.echo("Migration status:")
        for name, value in result["migrations"].items():
            click.echo(f"  {name}: {value}")

        # Exit non-zero if not healthy
        if not result["healthy"]:
            sys.exit(1)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command()
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, readable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
def worker(data_root: str | None) -> None:
    """Start a background job worker process.

    This process claims and executes long-running jobs from the queue.
    The supervisor typically runs multiple worker processes.
    """
    from litfoundry.catalog import create_catalog_engine
    from litfoundry.jobs.handlers import create_test_job_handler
    from litfoundry.jobs.worker import Worker
    from litfoundry.logging import claim_worker_log, setup_logging, shutdown_logging
    from litfoundry.schema_gates import check_catalogue_schema_on_startup

    root = Path(data_root) if data_root else Config.get_default_data_root()
    log = None

    try:
        Config.trash_retention()  # refuse a bad setting before starting
        # Refuse incompatible or missing catalogue before creating a worker.
        check_catalogue_schema_on_startup(root)
        log = claim_worker_log(root)
        setup_logging(root, process_name="litfoundry-worker", file_name=log.file_name)
        catalog_path = root / "catalog.sqlite"
        engine = create_catalog_engine(catalog_path, require_existing=True)

        # Create worker
        worker_instance = Worker(engine, root)

        # Register default handlers (test job, and others)
        worker_instance.register_handler("test", create_test_job_handler())

        # Run the worker
        worker_instance.run()

    except KeyboardInterrupt:
        click.echo("Worker interrupted", err=False)
        sys.exit(0)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        shutdown_logging()
        if log is not None:
            log.release()


@main.command()
@click.option(
    "--data-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, readable=True),
    envvar="LITFOUNDRY_DATA_ROOT",
    help="Data root directory. If not set, uses platform default.",
)
@click.option(
    "--port",
    type=int,
    default=5080,
    envvar="LITFOUNDRY_PORT",
    help="Port for the server to listen on (default: 5080).",
)
@click.option(
    "--mode",
    type=click.Choice(["server", "workstation"]),
    envvar="LITFOUNDRY_RUN_MODE",
    default="server",
    help="Execution mode: server (behind proxy) or workstation (local only).",
)
@click.option(
    "--workers",
    type=int,
    default=4,
    envvar="LITFOUNDRY_NUM_WORKERS",
    help="Number of worker processes (default: 4).",
)
def supervise(data_root: str | None, port: int, mode: str, workers: int) -> None:
    """Start LitFoundry: the web server and its workers.

    This is the main entry point for running LitFoundry with a managed
    server and worker pool. The supervisor restarts any crashed processes
    and forwards signals for graceful shutdown.

    Typically used by OS service managers instead of running serve/worker separately.
    """
    from litfoundry.jobs.worker import Supervisor
    from litfoundry.logging import setup_logging, shutdown_logging

    root = Path(data_root) if data_root else Config.get_default_data_root()

    try:
        Config.trash_retention()  # refuse a bad setting before starting workers
        setup_logging(
            root, process_name="litfoundry-supervisor", file_name="litfoundry-supervisor.log"
        )

        # Create supervisor
        supervisor = Supervisor(
            data_root=root,
            port=port,
            mode=mode,
            num_workers=workers,
        )

        # Run the supervisor
        supervisor.run()

    except KeyboardInterrupt:
        click.echo("Supervisor interrupted", err=False)
        sys.exit(0)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        shutdown_logging()


if __name__ == "__main__":
    main()
