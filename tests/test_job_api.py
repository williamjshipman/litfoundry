"""Tests for job API endpoints (task 2.1)."""

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from flask_jwt_extended import get_csrf_token
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from litfoundry.app import create_app
from litfoundry.auth.sessions import create_token_pair
from litfoundry.catalog import User, create_catalog_engine, run_alembic_upgrade
from litfoundry.catalog.models import ProjectACL, ProjectDirectory
from litfoundry.jobs.queue import JobQueue
from litfoundry.jobs.types import JobResult, JobStatus
from tests.conftest import create_test_project


class TestJobAPI:
    """Test job API endpoints."""

    @pytest.fixture
    def app_and_client(self):
        """Create test app and client."""
        tmpdir = tempfile.TemporaryDirectory()
        data_root = Path(tmpdir.name)

        # Set up catalog
        catalog_path = data_root / "catalog.sqlite"
        run_alembic_upgrade(catalog_path, target_revision="head")
        engine = create_catalog_engine(catalog_path)

        # Create app
        app = create_app(
            {
                "TESTING": True,
                "DATA_ROOT": data_root,
                "WTF_CSRF_ENABLED": False,
                "SECRET_KEY": "test-secret-key",
            }
        )

        # Re-configure app's engine
        from sqlalchemy.orm import scoped_session
        from sqlalchemy.orm import sessionmaker as sm

        session_factory = sm(bind=engine)
        app.config["DB_SESSION_FACTORY"] = scoped_session(session_factory)
        app.config["job_queue"] = JobQueue(engine)

        client = app.test_client()

        yield app, client, engine, tmpdir

        engine.dispose()
        tmpdir.cleanup()

    def create_test_user(self, engine, username, role="editor"):
        """Create a test user."""
        session_factory = sessionmaker(bind=engine)
        session = session_factory()

        user = User(
            id=str(uuid4()),
            account_type="local",
            username=username,
            username_normalized=username.lower(),
            password_hash="dummy",
            must_change_password=False,
            role=role,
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

    @staticmethod
    def issue_access_token(app, engine, user_id):
        """Issue the same tracked token family as a successful sign-in."""
        with app.app_context(), sessionmaker(bind=engine)() as session:
            user = session.get(User, user_id)
            token = create_token_pair(user, session)["access_token"]
            return token, get_csrf_token(token)

    def test_get_job_returns_200_for_requester(self, app_and_client):
        """Test GET /api/v1/jobs/{job_id} returns 200 for job requester."""
        app, client, engine, tmpdir = app_and_client

        # Create user and job
        user_id = self.create_test_user(engine, "testuser")
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # Create JWT token
        access_token, csrf_token = self.issue_access_token(app, engine, user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        # GET the job
        response = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

        assert response.status_code == 200
        data = response.get_json()
        assert data["id"] == job_id
        assert data["status"] == JobStatus.QUEUED.value
        assert data["user_id"] == user_id

    def test_get_job_returns_404_for_unauthorized_user(self, app_and_client):
        """Test GET /api/v1/jobs/{job_id} returns 404 for unauthorized user."""
        app, client, engine, tmpdir = app_and_client

        # Create two users
        user_id = self.create_test_user(engine, "testuser1")
        other_user_id = self.create_test_user(engine, "testuser2")

        # Create job for first user
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # Try to access with other user
        access_token, csrf_token = self.issue_access_token(app, engine, other_user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

        assert response.status_code == 404

    def test_get_job_returns_200_for_admin(self, app_and_client):
        """Test GET /api/v1/jobs/{job_id} returns 200 for admin."""
        app, client, engine, tmpdir = app_and_client

        # Create user, admin, and job
        user_id = self.create_test_user(engine, "testuser")
        admin_id = self.create_test_user(engine, "admin", role="admin")

        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # GET as admin
        access_token, csrf_token = self.issue_access_token(app, engine, admin_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.get(f"/api/v1/jobs/{job_id}", headers=headers)

        assert response.status_code == 200
        data = response.get_json()
        assert data["id"] == job_id

    def test_list_jobs_returns_user_jobs(self, app_and_client):
        """Test GET /api/v1/jobs returns user's jobs."""
        app, client, engine, tmpdir = app_and_client

        # Create user and jobs
        user_id = self.create_test_user(engine, "testuser")
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)

        job_ids = []
        for i in range(3):
            job_id = queue.enqueue(
                user_id=user_id,
                project_id=project_id,
                job_type="test_job",
            )
            job_ids.append(job_id)

        # List jobs
        access_token, csrf_token = self.issue_access_token(app, engine, user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.get("/api/v1/jobs", headers=headers)

        assert response.status_code == 200
        data = response.get_json()
        assert len(data["jobs"]) == 3
        returned_ids = {job["id"] for job in data["jobs"]}
        assert returned_ids == set(job_ids)

    def test_list_jobs_admin_sees_all(self, app_and_client):
        """Test GET /api/v1/jobs for admin returns all jobs."""
        app, client, engine, tmpdir = app_and_client

        # Create two users
        user_id1 = self.create_test_user(engine, "testuser1")
        user_id2 = self.create_test_user(engine, "testuser2")
        admin_id = self.create_test_user(engine, "admin", role="admin")

        # Create jobs from both users
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id1)

        for user_id in [user_id1, user_id2]:
            for i in range(2):
                queue.enqueue(
                    user_id=user_id,
                    project_id=project_id,
                    job_type="test_job",
                )

        # List as admin
        access_token, csrf_token = self.issue_access_token(app, engine, admin_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.get("/api/v1/jobs", headers=headers)

        assert response.status_code == 200
        data = response.get_json()
        assert len(data["jobs"]) == 4

    def test_cancel_job_moves_queued_to_cancelled(self, app_and_client):
        """Test POST /api/v1/jobs/{job_id}/cancel moves queued -> cancelled."""
        app, client, engine, tmpdir = app_and_client

        # Create user and job
        user_id = self.create_test_user(engine, "testuser")
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # Cancel job
        access_token, csrf_token = self.issue_access_token(app, engine, user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers)

        assert response.status_code == 202
        data = response.get_json()
        assert data["job_id"] == job_id
        assert data["status"] == JobStatus.CANCELLED.value

        # Verify job is cancelled in database
        job = queue.get_job(job_id)
        assert job.status == JobStatus.CANCELLED

    def test_cancel_job_moves_running_to_cancelling(self, app_and_client):
        """Test POST /api/v1/jobs/{job_id}/cancel moves running -> cancelling."""
        app, client, engine, tmpdir = app_and_client

        # Create user and job
        user_id = self.create_test_user(engine, "testuser")
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # Claim the job (move to RUNNING)
        job = queue.claim()
        assert job is not None
        assert job.status == JobStatus.RUNNING

        # Cancel job
        access_token, csrf_token = self.issue_access_token(app, engine, user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers)

        assert response.status_code == 202
        data = response.get_json()
        assert data["job_id"] == job_id
        assert data["status"] == JobStatus.CANCELLING.value

        # Verify job is cancelling in database
        job = queue.get_job(job_id)
        assert job.status == JobStatus.CANCELLING

    def test_cancel_job_is_idempotent(self, app_and_client):
        """Test POST /api/v1/jobs/{job_id}/cancel is idempotent."""
        app, client, engine, tmpdir = app_and_client

        # Create user and job
        user_id = self.create_test_user(engine, "testuser")
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        access_token, csrf_token = self.issue_access_token(app, engine, user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        # Cancel twice
        response1 = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers)
        response2 = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers)

        assert response1.status_code == 202
        assert response2.status_code == 202

        # Both should indicate cancelled status
        assert response1.get_json()["status"] == JobStatus.CANCELLED.value
        assert response2.get_json()["status"] == JobStatus.CANCELLED.value

    def test_cancel_job_forbidden_for_other_user(self, app_and_client):
        """Test POST /api/v1/jobs/{job_id}/cancel hides the job from other users."""
        app, client, engine, tmpdir = app_and_client

        # Create two users
        user_id = self.create_test_user(engine, "testuser1")
        other_user_id = self.create_test_user(engine, "testuser2")

        # Create job for first user
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # Try to cancel as other user
        access_token, csrf_token = self.issue_access_token(app, engine, other_user_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers)

        assert response.status_code == 404

    def test_cancel_requires_csrf_and_active_user(self, app_and_client):
        """Cancellation checks the CSRF token and current account state."""
        app, client, engine, _tmpdir = app_and_client
        user_id = self.create_test_user(engine, "testuser")
        queue = JobQueue(engine, "test-worker")
        job_id = queue.enqueue(
            user_id=user_id, project_id=create_test_project(engine, user_id), job_type="test_job"
        )
        token, csrf = self.issue_access_token(app, engine, user_id)
        client.set_cookie("access_token_cookie", token)
        url = f"/api/v1/jobs/{job_id}/cancel"
        assert client.post(url, headers={"Origin": "http://localhost"}).status_code in (401, 403)
        with engine.begin() as conn:
            conn.execute(text("UPDATE users SET active = 0 WHERE id = :id"), {"id": user_id})
        response = client.post(url, headers={"Origin": "http://localhost", "X-CSRF-TOKEN": csrf})
        assert response.status_code == 401
        assert response.get_json()["code"] == "UNAUTHENTICATED"
        assert queue.get_job(job_id).status == JobStatus.QUEUED

    def test_cancel_job_allowed_for_admin(self, app_and_client):
        """Test POST /api/v1/jobs/{job_id}/cancel is allowed for admin."""
        app, client, engine, tmpdir = app_and_client

        # Create user and admin
        user_id = self.create_test_user(engine, "testuser")
        admin_id = self.create_test_user(engine, "admin", role="admin")

        # Create job for user
        queue = JobQueue(engine, "test-worker")
        project_id = create_test_project(engine, user_id)
        job_id = queue.enqueue(
            user_id=user_id,
            project_id=project_id,
            job_type="test_job",
        )

        # Cancel as admin
        access_token, csrf_token = self.issue_access_token(app, engine, admin_id)
        client.set_cookie("access_token_cookie", access_token)
        headers = {"X-CSRF-TOKEN": csrf_token, "Origin": "http://localhost"}

        response = client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers)

        assert response.status_code == 202
        assert response.get_json()["status"] == JobStatus.CANCELLED.value

    @staticmethod
    def grant_project_access(engine, project_id, user_id, public_access, acl_role):
        """Seed public and explicit permissions in the migrated catalogue."""
        with sessionmaker(bind=engine).begin() as session:
            project = session.get(ProjectDirectory, project_id)
            project.public_access = public_access
            if acl_role is not None:
                now = datetime.now(timezone.utc)
                session.add(
                    ProjectACL(
                        id=str(uuid4()),
                        project_id=project_id,
                        user_id=user_id,
                        role=acl_role,
                        granted_at=now,
                        updated_at=now,
                    )
                )

    @pytest.mark.parametrize(
        "owner,public_access,acl_role,expected",
        [
            (True, "none", None, 200),
            (False, "viewer", None, 200),
            (False, "editor", None, 200),
            (False, "none", "viewer", 200),
            (False, "editor", "deny", 404),
            (False, "none", None, 404),
        ],
    )
    def test_read_other_requesters_project_job(
        self, app_and_client, owner, public_access, acl_role, expected
    ):
        """Read permission includes owners and public users, but respects explicit deny."""
        app, client, engine, _ = app_and_client
        requester = self.create_test_user(engine, "requester")
        viewer = self.create_test_user(engine, "viewer")
        project_id = create_test_project(engine, viewer if owner else requester)
        self.grant_project_access(engine, project_id, viewer, public_access, acl_role)
        job_id = JobQueue(engine).enqueue("test", requester, project_id)
        client.set_cookie("access_token_cookie", self.issue_access_token(app, engine, viewer)[0])
        response = client.get(f"/api/v1/jobs/{job_id}")
        assert response.status_code == expected, response.get_json()
        if expected == 200:
            assert response.get_json()["id"] == job_id
        else:
            missing = client.get(f"/api/v1/jobs/{uuid4()}")
            assert missing.status_code == response.status_code
            assert missing.get_json()["code"] == response.get_json()["code"]
            assert missing.get_json()["message"] == response.get_json()["message"]

    @pytest.mark.parametrize(
        "owner,public_access,acl_role,active,admin,required_role,expected",
        [
            (True, "none", None, True, False, "editor", True),
            (False, "editor", None, True, False, "editor", True),
            (False, "viewer", None, True, False, "viewer", True),
            (False, "viewer", None, True, False, "editor", False),
            (False, "editor", "deny", True, False, "editor", False),
            (False, "none", "editor", True, False, "editor", True),
            (False, "none", None, True, True, "editor", True),
            (False, "none", None, False, True, "editor", False),
        ],
    )
    def test_worker_rechecks_project_permission(
        self, app_and_client, owner, public_access, acl_role, active, admin, required_role, expected
    ):
        """Workers use the same live rules for pre-start and handler permission checks."""
        _, _, engine, tmpdir = app_and_client
        requester = self.create_test_user(
            engine, "admin" if admin else "requester", role="admin" if admin else "user"
        )
        other = self.create_test_user(engine, "owner")
        project_id = create_test_project(engine, requester if owner else other)
        self.grant_project_access(engine, project_id, requester, public_access, acl_role)
        queue = JobQueue(engine)
        invoked = []

        def handler(ctx):
            invoked.append(ctx.authorize(required_role))
            return JobResult(status=JobStatus.COMPLETED)

        queue.register_handler("test", handler, required_role=required_role)
        job_id = queue.enqueue("test", requester, project_id)
        claimed = queue.claim()
        assert claimed is not None
        if not active:
            with engine.begin() as conn:
                conn.execute(text("UPDATE users SET active = 0 WHERE id = :id"), {"id": requester})
        queue.execute_job(claimed, Path(tmpdir.name))
        job = queue.get_job(job_id)
        assert job is not None
        if expected:
            assert invoked == [True]
            assert job.status == JobStatus.COMPLETED
        else:
            assert invoked == []
            assert job.status == JobStatus.FAILED
            assert job.error_code == "JOB_FAILED"
            assert job.error_cause == "FORBIDDEN"
