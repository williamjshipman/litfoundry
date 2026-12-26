"""Regression tests for combined audit feeds and bounded pagination."""

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from litfoundry.catalog import AuditEvent
from tests.test_project_admin_sharing import _create
from tests.test_project_review_regressions import _signed_in
from tests.test_project_review_regressions import accounts as accounts


def test_admin_feed_decodes_json_and_preserves_legacy_details(app, client, admin_user_local):
    """A single legacy text event must not break the entire admin audit feed."""
    now = datetime.now(timezone.utc)
    details = ["Admin opened project X", '{"old":"none","new":"viewer"}', None]
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        for detail in details:
            session.add(
                AuditEvent(
                    id=str(uuid4()),
                    actor_user_id=admin_user_local.id,
                    action="legacy_regression",
                    resource_type="project",
                    details=detail,
                    created_at=now,
                    status="success",
                )
            )
    response = client.get("/api/v1/admin/audit-events?action=legacy_regression")
    assert response.status_code == 200, response.json
    decoded = [event["details"] for event in response.json["events"]]
    assert details[0] in decoded and {"old": "none", "new": "viewer"} in decoded
    assert None in decoded


@pytest.fixture
def audit_history(app, accounts):
    """Populate both streams on a real provisioned project."""
    owner, headers = _signed_in(app, "owner")
    project_id = _create(owner, headers)
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        for day in (2, 3, 4):
            session.add(
                AuditEvent(
                    id=f"catalogue-{day}",
                    actor_user_id=accounts["owner"],
                    action="edit",
                    resource_type="project",
                    resource_id=project_id,
                    details=f"catalogue {day}",
                    status="success",
                    created_at=datetime(2025, 1, day, tzinfo=timezone.utc),
                )
            )
    path = app.config["DATA_ROOT"] / "projects" / project_id / "project.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        for day, actor, action in (
            (1, accounts["reader"], "view"),
            (3, accounts["owner"], "edit"),
            (5, accounts["reader"], "edit"),
        ):
            conn.execute(
                """INSERT INTO project_audit_events
                (id, project_info_id, actor_user_id, action, resource_type, resource_id,
                details, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"project-{day}",
                    project_id,
                    actor,
                    action,
                    "record",
                    "record-id",
                    f"project {day}",
                    "success",
                    f"2025-01-0{day} 00:00:00.000000",
                ),
            )
        conn.commit()
    return owner, f"/api/v1/projects/{project_id}/audit-events"


def test_combined_history_paginates_filters_and_sorts(app, accounts, audit_history):
    """Merge and filter both audit streams before paging."""
    owner, path = audit_history
    query = {"start_time": "2025-01-01T00:00:00Z", "end_time": "2025-01-05T00:00:00Z"}
    expected = ["project-5", "catalogue-4", "project-3", "catalogue-3", "catalogue-2", "project-1"]
    for offset in (0, 2, 4, 6):
        response = owner.get(path, query_string={**query, "limit": 2, "offset": offset})
        assert response.status_code == 200, response.json
        assert [item["id"] for item in response.json["items"]] == expected[offset : offset + 2]
        assert response.json["pagination"] == {"total": 6, "limit": 2, "offset": offset}
    result = owner.get(
        path,
        query_string={
            "actor_user_id": accounts["owner"],
            "action": "edit",
            "start_time": "2025-01-03T01:00:00+01:00",
            "end_time": "2025-01-04T00:00:00Z",
        },
    )
    assert [item["id"] for item in result.json["items"]] == [
        "catalogue-4",
        "project-3",
        "catalogue-3",
    ]
    assert result.json["pagination"]["total"] == 3
    denied, _ = _signed_in(app, "reader")
    assert denied.get(path).status_code == 404


@pytest.mark.parametrize(
    "query",
    [
        {"limit": -1},
        {"limit": "nonsense"},
        {"limit": 0},
        {"offset": -1},
        {"offset": "oops"},
        {"offset": 2**63},
        {"start_time": "invalid"},
        {"start_time": "2025-05-01", "end_time": "2025-01-01"},
    ],
)
def test_project_history_rejects_invalid_pagination_or_time(audit_history, query):
    """Reject malformed audit pagination and time bounds."""
    owner, path = audit_history
    response = owner.get(path, query_string=query)
    assert response.status_code == 400
    assert response.json["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("limit", ["-1", "0", "invalid"])
def test_user_lookup_rejects_unbounded_or_invalid_limits(app, accounts, limit):
    """Reject lookup limits that could expose all enabled accounts."""
    owner, _ = _signed_in(app, "owner")
    response = owner.get("/api/v1/users/lookup", query_string={"q": "re", "limit": limit})
    assert response.status_code == 400
    assert response.json["code"] == "VALIDATION_ERROR"


def test_missing_project_db_history_never_recreates_it(app, audit_history):
    """A missing project database is unavailable, not an empty replacement."""
    owner, url = audit_history
    project_id = url.split("/")[-2]
    path = app.config["DATA_ROOT"] / "projects" / project_id / "project.sqlite"
    path.unlink()
    response = owner.get(url)
    assert response.status_code == 409
    assert not path.exists()
