"""Exercise project permission failures through real authenticated API requests."""

from datetime import datetime, timezone
from uuid import uuid4

from litfoundry.auth import get_password_hasher
from litfoundry.catalog.models import ProjectACL, ProjectDirectory, User


def test_hidden_project_is_indistinguishable_from_nonexistent(client, db_session):
    """Private and explicitly denied projects return 404; visible viewers get 403 on write."""
    now = datetime.now(timezone.utc)
    owner_id, caller_id = str(uuid4()), str(uuid4())
    private_id, denied_id, visible_id, missing_id = (str(uuid4()) for _ in range(4))
    for user_id, name, role in [(owner_id, "admin", "admin"), (caller_id, "viewer", None)]:
        db_session.add(
            User(
                id=user_id,
                username=name,
                username_normalized=name,
                account_type="local",
                password_hash=get_password_hasher().hash("TestPassword123"),
                must_change_password=False,
                active=True,
                role=role,
                created_at=now,
                updated_at=now,
            )
        )
    db_session.flush()
    for project_id, visibility in [
        (private_id, "none"),
        (denied_id, "viewer"),
        (visible_id, "viewer"),
    ]:
        db_session.add(
            ProjectDirectory(
                id=project_id,
                relative_path=f"projects/{project_id}",
                owner_user_id=owner_id,
                public_access=visibility,
                state_code="ready",
                project_schema_version=1,
                title="Test project",
                created_at=now,
                updated_at=now,
            )
        )
    db_session.flush()
    db_session.add(
        ProjectACL(
            id=str(uuid4()),
            project_id=denied_id,
            user_id=caller_id,
            role="deny",
            granted_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    login = client.post(
        "/api/v1/auth/login", json={"username": "viewer", "password": "TestPassword123"}
    )
    assert login.status_code == 200, login.get_json()
    csrf = client.get_cookie("csrf_access_token")
    assert csrf is not None
    headers = {"Origin": "http://localhost", "X-CSRF-TOKEN": csrf.value}

    for project_id in (private_id, denied_id, missing_id):
        responses = [
            client.get(f"/api/v1/projects/{project_id}"),
            client.get(f"/api/v1/projects/{project_id}/sharing"),
            client.put(
                f"/api/v1/projects/{project_id}/sharing",
                json={"visibility": "editor"},
                headers=headers,
            ),
        ]
        for response in responses:
            assert response.status_code == 404, response.get_json()
            body = response.get_json()
            assert body["code"] == "NOT_FOUND"
            assert body["message"] == "Project not found"
            assert set(body) == {"code", "message", "request_id"}

    assert client.get(f"/api/v1/projects/{visible_id}/sharing").status_code == 200
    forbidden = client.put(
        f"/api/v1/projects/{visible_id}/sharing",
        json={"visibility": "editor"},
        headers=headers,
    )
    assert forbidden.status_code == 403, forbidden.get_json()
    assert forbidden.get_json()["code"] == "FORBIDDEN"
    db_session.expire_all()
    assert db_session.get(ProjectDirectory, visible_id).public_access == "viewer"
