"""Background job endpoints."""

from pathlib import Path
from typing import cast

from flask import Blueprint, current_app, jsonify
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy.orm import Session
from werkzeug.exceptions import NotFound

from litfoundry.api.errors import ApiError, catalogue_unavailable_error
from litfoundry.api.middleware import mutating_route
from litfoundry.auth.authorization import AccessLevel, authorize
from litfoundry.catalog.models import User
from litfoundry.jobs.queue import JobQueue
from litfoundry.jobs.types import Job, JobStatus

jobs_bp = Blueprint("jobs", __name__, url_prefix="/api/v1/jobs")


def get_catalog_engine():
    """Get the catalogue engine without implicitly creating a database."""
    data_root = current_app.config.get("DATA_ROOT")
    if data_root is None:
        raise catalogue_unavailable_error()

    catalog_path = Path(data_root) / "catalog.sqlite"
    if not catalog_path.is_file():
        raise catalogue_unavailable_error()

    if "catalog_engine" not in current_app.config:
        from litfoundry.catalog import create_catalog_engine

        try:
            current_app.config["catalog_engine"] = create_catalog_engine(
                catalog_path, require_existing=True
            )
        except FileNotFoundError:
            raise catalogue_unavailable_error() from None
    return current_app.config["catalog_engine"]


def get_job_queue() -> JobQueue:
    """Get the job queue using an existing catalogue."""
    engine = get_catalog_engine()
    if "job_queue" not in current_app.config:
        current_app.config["job_queue"] = JobQueue(engine)
    return cast(JobQueue, current_app.config["job_queue"])


def accepted_response(job_id: str, status: str, status_url: str):
    """Return a 202 Accepted response for async operations."""
    return jsonify(
        {
            "job_id": job_id,
            "status": status,
            "links": {
                "status": status_url,
            },
        }
    ), 202


def get_user_role(user_id: str) -> str:
    """Get the user's role from the database."""
    engine = get_catalog_engine()
    with Session(engine) as session:
        user = session.get(User, user_id)
        if user is None or not user.active:
            raise ApiError(code="UNAUTHENTICATED", status=401, message="Authentication required")
        return user.role or "user"


def user_has_project_access(user_id: str, project_id: str, required_role: str = "viewer") -> bool:
    """Use the same current project authorization rules as project routes."""
    with Session(get_catalog_engine()) as session:
        user = session.get(User, user_id)
        return user is not None and authorize(user, project_id, session).allows_action(
            AccessLevel(required_role)
        )


def _visible_job(queue: JobQueue, job_id: str, user_id: str, user_role: str) -> Job:
    """Return a job the caller may see: their own, their project's, or any for an admin."""
    job = queue.get_job(job_id)
    if job is None or not (
        job.user_id == user_id
        or user_role == "admin"
        or (job.project_id and user_has_project_access(user_id, job.project_id, "viewer"))
    ):
        # The same answer for both, so that nobody can discover others' jobs.
        raise NotFound("Job not found")
    return job


@jobs_bp.route("", methods=["GET"])
@jwt_required()
def list_jobs():
    """Get the user's recent jobs or all jobs for admin.

    Returns:
        200 OK with list of jobs

    """
    user_id = get_jwt_identity()
    user_role = get_user_role(user_id)
    queue = get_job_queue()

    # Admin sees all jobs, others see only their own
    if user_role == "admin":
        jobs = queue.list_jobs(limit=50)
    else:
        jobs = queue.list_jobs(user_id=user_id, limit=50)

    # Convert to JSON-serializable dicts
    job_dicts = []
    for job in jobs:
        job_dicts.append(
            {
                "id": job.id,
                "type": job.type,
                "status": job.status.value,
                "user_id": job.user_id,
                "project_id": job.project_id,
                "progress": job.progress_json,
                "error_code": job.error_code,
                "error_message": job.error_message,
                "error_cause": job.error_cause,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "completed_at": job.completed_at,
            }
        )

    return jsonify({"jobs": job_dicts}), 200


@jobs_bp.route("/<job_id>", methods=["GET"])
@jwt_required()
def get_job(job_id: str):
    """Get a single job's status and progress.

    Access: Own job, users with read access to project, or admin.

    Args:
        job_id: Job ID

    Returns:
        200 OK with job details
        404 Not Found if job not accessible

    """
    user_id = get_jwt_identity()
    user_role = get_user_role(user_id)
    job = _visible_job(get_job_queue(), job_id, user_id, user_role)

    return jsonify(
        {
            "id": job.id,
            "type": job.type,
            "status": job.status.value,
            "user_id": job.user_id,
            "project_id": job.project_id,
            "progress": job.progress_json,
            "error_code": job.error_code,
            "error_message": job.error_message,
            "error_cause": job.error_cause,
            "attempt": job.attempt,
            "max_attempts": job.max_attempts,
            "correlation_id": job.correlation_id,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "completed_at": job.completed_at,
        }
    ), 200


@jobs_bp.route("/queue/health", methods=["GET"])
@jwt_required()
def get_queue_health():
    """Get job queue health statistics (admin only).

    Returns:
        200 OK with queue health data
        403 Forbidden if not admin

    """
    user_id = get_jwt_identity()
    user_role = get_user_role(user_id)

    if user_role != "admin":
        raise ApiError(code="FORBIDDEN", status=403, message="Admin access required")

    queue = get_job_queue()
    health = queue.get_queue_health()

    return jsonify(health), 200


@jobs_bp.route("/<job_id>/cancel", methods=["POST"])
@mutating_route()
def cancel_job(job_id: str):
    """Request cancellation; only the requester or administrator can cancel.

    Repeating the request succeeds. A job that already finished is refused with
    409 CONFLICT, because nothing is left to cancel.
    """
    user_id = get_jwt_identity()
    user_role = get_user_role(user_id)
    queue = get_job_queue()
    job = _visible_job(queue, job_id, user_id, user_role)
    if job.user_id != user_id and user_role != "admin":
        raise ApiError(code="FORBIDDEN", status=403, message="Job cancellation is not permitted")

    queue.cancel_job(job_id)
    job = _visible_job(queue, job_id, user_id, user_role)
    if job.status not in (JobStatus.CANCELLING, JobStatus.CANCELLED):
        raise ApiError(
            code="CONFLICT",
            status=409,
            message="The job has already finished",
            details={"detail": "JOB_FINISHED", "status": job.status.value},
        )
    return accepted_response(job_id, job.status.value, f"/api/v1/jobs/{job_id}")
