"""End-to-end project administration and sharing review regressions."""

import json
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from playwright.sync_api import expect
from sqlalchemy import text

from litfoundry.catalog.models import AuditEvent, ProjectDirectory, User
from tests.browser_fixtures import (
    browser_chromium as browser_chromium,
)
from tests.browser_fixtures import (
    browser_page as browser_page,
)
from tests.browser_fixtures import (
    browser_url as browser_url,
)
from tests.test_project_review_regressions import PASSWORD, _signed_in
from tests.test_project_review_regressions import accounts as accounts


def _create(client, headers, title="Audited project"):
    response = client.post("/api/v1/projects", json={"title": title}, headers=headers)
    assert response.status_code == 201, response.get_json()
    return response.get_json()["id"]


def _admin_headers(client):
    return {
        "Origin": "http://localhost",
        "X-CSRF-TOKEN": client.get_cookie("csrf_access_token").value,
    }


def _audit(session, project_id, action):
    session.expire_all()
    return session.query(AuditEvent).filter_by(resource_id=project_id, action=action).all()


def _assert_audit(event, actor, response, old, new):
    assert str(UUID(event.id)) == event.id
    assert event.created_at is not None
    assert event.actor_user_id == actor
    assert event.request_id == response.headers["X-Request-ID"]
    assert event.ip_address
    assert json.loads(event.details) == {"old": old, "new": new}


def test_sharing_change_logged_with_old_and_new_values(app, accounts, db_session):
    """Persist actor, old/new sharing values and request correlation."""
    owner, headers = _signed_in(app, "owner")
    project_id = _create(owner, headers)
    url = f"/api/v1/projects/{project_id}/sharing"
    old = {"visibility": "none", "acl": []}
    new = {"visibility": "viewer", "acl": [{"user_id": accounts["reader"], "role": "editor"}]}
    response = owner.put(url, json=new, headers=headers)
    assert response.status_code == 200, response.get_json()
    events = _audit(db_session, project_id, "sharing_changed")
    assert len(events) == 1
    _assert_audit(events[0], accounts["owner"], response, old, new)
    reader, _ = _signed_in(app, "reader")
    log = reader.get(f"/api/v1/projects/{project_id}/audit-events?action=sharing_changed")
    assert log.status_code == 200, log.get_json()
    assert json.loads(log.get_json()["items"][0]["details"]) == {"old": old, "new": new}
    # An unchanged request does not create a misleading new event.
    assert owner.put(url, json=new, headers=headers).status_code == 200
    assert len(_audit(db_session, project_id, "sharing_changed")) == 1
    rejected = owner.put(url, json={"visibility": "editor"}, headers=headers)
    assert rejected.status_code == 400
    assert owner.get(url).get_json()["visibility"] == "viewer"
    assert len(_audit(db_session, project_id, "sharing_changed")) == 1


def test_sharing_audit_failure_rolls_back_acl_and_visibility(app, accounts, db_session):
    """Audit and sharing mutations roll back together on database failure."""
    owner, headers = _signed_in(app, "owner")
    project_id = _create(owner, headers)
    url = f"/api/v1/projects/{project_id}/sharing"
    db_session.execute(
        text("""
        CREATE TRIGGER reject_sharing_audit BEFORE INSERT ON audit_events
        WHEN NEW.action = 'sharing_changed'
        BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END
    """)
    )
    db_session.commit()
    response = owner.put(
        url,
        json={"visibility": "viewer", "acl": [{"user_id": accounts["reader"], "role": "viewer"}]},
        headers=headers,
    )
    assert response.status_code == 500
    result = owner.get(url).get_json()
    assert result["visibility"] == "none" and result["acl"] == []
    assert not _audit(db_session, project_id, "sharing_changed")


def test_registered_admin_quarantine_and_release(app, accounts, db_session, client):
    """Admin routes reject other users and enforce quarantine availability."""
    owner, headers = _signed_in(app, "owner")
    project_id = _create(owner, headers)
    path = f"/api/v1/admin/projects/{project_id}"
    for action in ("quarantine", "release"):
        assert owner.post(f"{path}/{action}", headers=headers).status_code == 403
        assert app.test_client().post(
            f"{path}/{action}", headers={"Origin": "http://localhost"}
        ).status_code in (401, 403)
    quarantine = client.post(path + "/quarantine", headers=_admin_headers(client))
    assert quarantine.status_code == 200, quarantine.get_json()
    assert quarantine.get_json()["status"] == "quarantined"
    response = owner.get(f"/api/v1/projects/{project_id}")
    assert response.status_code == 409
    assert response.get_json()["details"]["detail"] == "PROJECT_UNAVAILABLE"
    (event,) = _audit(db_session, project_id, "quarantine")
    _assert_audit(
        event, accounts["admin"], quarantine, {"state_code": "ready"}, {"state_code": "quarantined"}
    )
    release = client.post(path + "/release", headers=_admin_headers(client))
    assert release.status_code == 200, release.get_json()
    assert owner.get(f"/api/v1/projects/{project_id}").status_code == 200
    (event,) = _audit(db_session, project_id, "release")
    _assert_audit(
        event, accounts["admin"], release, {"state_code": "quarantined"}, {"state_code": "ready"}
    )


@pytest.mark.parametrize("admin_alias", [False, True])
def test_transfer_changes_owner_not_files_and_audits(
    app, accounts, db_session, client, admin_alias
):
    """Transfer ownership without moving project files and audit the change."""
    owner, headers = _signed_in(app, "owner")
    reader, _ = _signed_in(app, "reader")
    project_id = _create(owner, headers)
    folder = app.config["DATA_ROOT"] / "projects" / project_id
    if admin_alias:
        endpoint = f"/api/v1/admin/projects/{project_id}/transfer-to"
        assert (
            owner.post(endpoint, json={"owner_id": accounts["reader"]}, headers=headers).status_code
            == 403
        )
        actor = accounts["admin"]
        response = client.post(
            endpoint, json={"owner_id": accounts["reader"]}, headers=_admin_headers(client)
        )
    else:
        endpoint = f"/api/v1/projects/{project_id}/transfer-ownership"
        actor = accounts["owner"]
        response = owner.post(endpoint, json={"owner_id": accounts["reader"]}, headers=headers)
    assert response.status_code == 200, response.get_json()
    assert folder.is_dir()
    (event,) = _audit(db_session, project_id, "transfer_ownership")
    _assert_audit(
        event,
        actor,
        response,
        {"owner_user_id": accounts["owner"]},
        {"owner_user_id": accounts["reader"]},
    )
    project = db_session.get(ProjectDirectory, project_id)
    assert project.owner_user_id == accounts["reader"]
    assert project.relative_path == f"projects/{project_id}"
    assert owner.get(f"/api/v1/projects/{project_id}").status_code == 404
    assert reader.get(f"/api/v1/projects/{project_id}").status_code == 200


@pytest.mark.parametrize("admin_alias", [False, True])
def test_bulk_transfer_disabled_source_to_active_destination(
    app, accounts, db_session, client, admin_alias
):
    """Allow disabled source owners but require an active destination."""
    owner, headers = _signed_in(app, "owner")
    projects = [_create(owner, headers, f"Project {index}") for index in range(2)]
    source = db_session.get(User, accounts["owner"])
    source.active = False
    destination = db_session.get(User, accounts["reader"])
    destination.active = False
    db_session.commit()
    if admin_alias:
        endpoint = "/api/v1/admin/projects/transfer-all"
        data = {"from_user_id": accounts["owner"], "to_user_id": accounts["reader"]}
    else:
        endpoint = f"/api/v1/admin/users/{accounts['owner']}/transfer-projects"
        data = {"to_user_id": accounts["reader"]}
    response = client.post(endpoint, json=data, headers=_admin_headers(client))
    assert response.status_code == 400, response.get_json()
    assert not _audit(db_session, projects[0], "transfer_ownership")
    destination = db_session.get(User, accounts["reader"])
    destination.active = True
    db_session.commit()
    response = client.post(endpoint, json=data, headers=_admin_headers(client))
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["projects_count"] == 2
    for project_id in projects:
        (event,) = _audit(db_session, project_id, "transfer_ownership")
        _assert_audit(
            event,
            accounts["admin"],
            response,
            {"owner_user_id": accounts["owner"]},
            {"owner_user_id": accounts["reader"]},
        )
        assert db_session.get(ProjectDirectory, project_id).owner_user_id == accounts["reader"]


def test_browser_sharing_lookup_and_change_log(browser_page, browser_url, app, accounts):
    """Real browser sends lookup parameters and shows sharing history."""
    owner, headers = _signed_in(app, "owner")
    project_id = _create(owner, headers)
    page = browser_page
    login = page.request.post(
        browser_url + "/api/v1/auth/login",
        data={"username": "owner", "password": PASSWORD},
        headers={"Origin": browser_url},
    )
    assert login.ok
    page.goto(browser_url + f"/projects/{project_id}")
    expect(page.get_by_role("heading", name="Audited project")).to_be_visible()
    page.get_by_role("button", name="Sharing", exact=True).click()
    with page.expect_response(lambda response: "/api/v1/users/lookup" in response.url) as lookup:
        page.get_by_placeholder("Search for user...").fill("read")
    assert lookup.value.ok
    assert parse_qs(urlsplit(lookup.value.url).query) == {"q": ["read"], "limit": ["10"]}
    results = page.locator(".search-results")
    expect(results.get_by_text("reader", exact=True)).to_be_visible()
    results.locator("select").select_option("viewer")
    expect(page.locator(".permissions-table")).to_contain_text("reader")
    expect(page.locator(".project-audit-log")).to_contain_text("sharing_changed")
    # Public edit requires and accepts the explicit GUI confirmation.
    page.locator('input[name="visibility"][value="editor"]').check()
    warning = page.locator(".warning-dialog")
    expect(warning).to_be_visible()
    warning.get_by_role("button", name="Confirm", exact=True).click()
    expect(warning).to_have_count(0)
    assert owner.get(f"/api/v1/projects/{project_id}/sharing").get_json()["visibility"] == "editor"
    page.get_by_role("button", name="History & Settings").click()
    expect(page.locator(".project-audit-log")).to_contain_text(accounts["reader"])
