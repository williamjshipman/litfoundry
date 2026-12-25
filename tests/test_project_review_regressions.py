"""Project-list and provisioning regressions for the Home review findings."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session

from litfoundry.auth import get_password_hasher
from litfoundry.catalog.models import ProjectACL, ProjectDirectory, User
from litfoundry.project_manifest import ProjectManifest
from litfoundry.project_migrations import (
    get_latest_project_schema_version,
    get_project_schema_version,
)

PASSWORD = "SyntheticUser123!"


@pytest.fixture
def accounts(app, db_session, admin_user_local):
    """Create two real local accounts and return their IDs."""
    password_hash = get_password_hasher().hash(PASSWORD)
    now = datetime.now(timezone.utc)
    ids = {"admin": admin_user_local.id}
    for name in ("reader", "owner"):
        ids[name] = str(uuid4())
        db_session.add(
            User(
                id=ids[name],
                account_type="local",
                username=name,
                username_normalized=name,
                password_hash=password_hash,
                role="user",
                active=True,
                must_change_password=False,
                session_version=0,
                created_at=now,
                updated_at=now,
            )
        )
    db_session.commit()
    return ids


def _signed_in(app, username):
    client = app.test_client()
    response = client.post(
        "/api/v1/auth/login",
        json={
            "username": username,
            "password": PASSWORD,
        },
    )
    assert response.status_code == 200, response.get_json()
    csrf = client.get_cookie("csrf_access_token")
    assert csrf
    return client, {"Origin": "http://localhost", "X-CSRF-TOKEN": csrf.value}


def test_provision_project_and_open_overview(app, accounts, db_session):
    """Create a project via real cookie and CSRF auth, then read its details."""
    client, headers = _signed_in(app, "reader")
    payload = {
        "title": "Flotation digital twins",
        "description": "A description",
        "objectives": "Compare hybrid models",
        "research_questions": "How accurate?",
    }
    response = client.post("/api/v1/projects", json=payload, headers=headers)
    assert response.status_code == 201, response.get_json()
    body = response.get_json()
    project_id = body["id"]
    assert str(UUID(project_id)) == project_id
    assert body["state_code"] == "ready"
    assert body["owner_user_id"] == accounts["reader"]
    assert body["owner_name"] == "reader"
    assert body["public_access"] == "none"
    assert body["is_owned"] is True and body["is_shared"] is False
    assert response.headers["Location"] == f"/api/v1/projects/{project_id}"
    assert response.headers["ETag"] == 'W/"1"'
    record = db_session.get(ProjectDirectory, project_id)
    assert record is not None
    assert record.relative_path == f"projects/{project_id}"
    assert record.state_code == "ready"
    folder = app.config["DATA_ROOT"] / "projects" / project_id
    assert folder.is_dir()
    assert get_project_schema_version(folder) == get_latest_project_schema_version()
    assert ProjectManifest.validate_manifest(ProjectManifest.read_manifest(folder), project_id)
    assert all(
        (folder / name).is_dir()
        for name in (
            "sources",
            "imports",
            "attachments",
            "figures",
            "reports",
            "exports",
            "temp",
        )
    )
    assert not list(folder.parent.glob(".staging-*"))
    detail = client.get(response.headers["Location"])
    assert detail.status_code == 200, detail.get_json()
    assert detail.headers["ETag"] == 'W/"1"'
    for key in payload:
        assert detail.get_json()[key] == payload[key]
    assert detail.get_json()["state_code"] == "ready"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"title": "  "},
        {"title": 3},
        {"title": "x" * 513},
        {"title": "Valid", "objectives": ["wrong type"]},
    ],
)
def test_invalid_creation_has_no_side_effects(app, accounts, db_session, payload):
    """Invalid details do not create project files or catalogue records."""
    client, headers = _signed_in(app, "reader")
    response = client.post("/api/v1/projects", json=payload, headers=headers)
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["code"] == "VALIDATION_ERROR"
    assert db_session.query(ProjectDirectory).count() == 0
    assert not list((app.config["DATA_ROOT"] / "projects").iterdir())


def test_missing_csrf_and_disabled_account_are_refused(app, accounts, db_session):
    """Authentication and CSRF checks prevent unauthorized provisioning."""
    client, headers = _signed_in(app, "reader")
    response = client.post(
        "/api/v1/projects",
        json={"title": "Invalid"},
        headers={
            "Origin": "http://localhost",
        },
    )
    assert response.status_code == 403, response.get_json()
    assert response.get_json()["code"] == "FORBIDDEN"
    user = db_session.get(User, accounts["reader"])
    user.must_change_password = True
    db_session.commit()
    response = client.post("/api/v1/projects", json={"title": "Invalid"}, headers=headers)
    assert response.status_code == 403, response.get_json()
    assert response.get_json()["details"]["detail"] == "PASSWORD_CHANGE_REQUIRED"
    user.must_change_password = False
    user.active = False
    db_session.commit()
    response = client.post("/api/v1/projects", json={"title": "Invalid"}, headers=headers)
    assert response.status_code in (401, 403), response.get_json()
    assert db_session.query(ProjectDirectory).count() == 0
    assert not list((app.config["DATA_ROOT"] / "projects").iterdir())


@pytest.mark.parametrize("failure_stage", ["migration", "commit"])
def test_provisioning_failure_removes_catalogue_and_files(
    app, accounts, db_session, monkeypatch, failure_stage
):
    """Both pre-publication and post-rename failures leave no project behind."""
    client, headers = _signed_in(app, "reader")

    def fail(*args, **kwargs):
        raise RuntimeError("Synthetic provisioning failure")

    if failure_stage == "migration":
        monkeypatch.setattr("litfoundry.api.projects.create_project_database", fail)
    else:
        # Fail the catalogue commit after the project folder has been renamed.
        monkeypatch.setattr(Session, "commit", fail)
    response = client.post("/api/v1/projects", json={"title": "Should fail"}, headers=headers)
    assert response.status_code == 500, response.get_json()
    assert response.get_json()["code"] == "INTERNAL_ERROR"
    db_session.expire_all()
    assert db_session.query(ProjectDirectory).count() == 0
    assert not list((app.config["DATA_ROOT"] / "projects").iterdir())


def test_list_projects_cursor_and_caller_relative_groups(app, accounts, db_session, client):
    """Page all discoverable projects; explicit grants and public access stay distinct."""
    now = datetime.now(timezone.utc)

    def add_project(owner, title, visibility="none", state="ready", acl=None):
        project_id = str(uuid4())
        db_session.add(
            ProjectDirectory(
                id=project_id,
                relative_path=f"projects/{project_id}",
                owner_user_id=accounts[owner],
                public_access=visibility,
                state_code=state,
                title=title,
                project_schema_version=1,
                created_at=now,
                updated_at=now,
            )
        )
        if acl:
            db_session.flush()
            db_session.add(
                ProjectACL(
                    id=str(uuid4()),
                    project_id=project_id,
                    user_id=accounts["reader"],
                    role=acl,
                    granted_at=now,
                    updated_at=now,
                )
            )
        return project_id

    owned = {add_project("reader", f"Owned {index}") for index in range(55)}
    archived = add_project("reader", "Archive", state="archived")
    shared = add_project("owner", "Shared", acl="viewer")
    visible = add_project("owner", "Visible", visibility="editor")
    private = add_project("owner", "Private")
    denied = add_project("owner", "Denied public", visibility="viewer", acl="deny")
    db_session.commit()

    reader, _ = _signed_in(app, "reader")
    # Production does not configure Flask SECRET_KEY independently of JWT_SECRET_KEY.
    app.config["SECRET_KEY"] = None
    expected = owned | {archived, shared, visible}
    first = reader.get("/api/v1/projects").get_json()
    assert len(first["items"]) == 50
    assert first["pagination"]["total"] == len(expected)
    assert first["next_cursor"]
    second = reader.get(
        "/api/v1/projects",
        query_string={
            "cursor": first["next_cursor"],
        },
    )
    assert second.status_code == 200, second.get_json()
    second = second.get_json()
    assert second["pagination"]["offset"] == 50
    assert second["next_cursor"] is None
    items = {item["id"]: item for item in first["items"] + second["items"]}
    assert set(items) == expected
    assert items[shared]["owner_name"] == "owner"
    assert items[shared]["is_shared"] is True and items[shared]["is_owned"] is False
    assert items[visible]["is_shared"] is False and items[visible]["is_owned"] is False
    assert all(items[project_id]["is_owned"] for project_id in owned)
    assert items[archived]["state_code"] == "archived"

    filtered = reader.get(
        "/api/v1/projects",
        query_string={
            "ownership": "owned",
            "state": "archived",
            "q": "ARCH",
        },
    ).get_json()
    assert [item["id"] for item in filtered["items"]] == [archived]
    tampered = first["next_cursor"][:-1] + ("A" if first["next_cursor"][-1] != "A" else "B")
    assert reader.get("/api/v1/projects", query_string={"cursor": tampered}).status_code == 400
    assert (
        reader.get(
            "/api/v1/projects",
            query_string={
                "cursor": first["next_cursor"],
                "state": "archived",
            },
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/projects",
            query_string={
                "cursor": first["next_cursor"],
            },
        ).status_code
        == 400
    )
    admin = client.get("/api/v1/projects", query_string={"limit": 5000}).get_json()
    assert admin["pagination"]["limit"] == 500
    assert {item["id"] for item in admin["items"]} == expected | {private, denied}
