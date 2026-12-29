"""Browser regressions: sessions across tabs, sign-out and errors shown to the user."""

import json
from pathlib import Path
from time import sleep
from unittest.mock import patch

import pytest
from playwright.sync_api import expect

import litfoundry.api.auth
from litfoundry.directory import DirectoryConnectionError
from tests.browser_fixtures import browser_chromium as browser_chromium
from tests.browser_fixtures import browser_page as browser_page
from tests.browser_fixtures import browser_url as browser_url
from tests.test_ad_directory_api import CONFIG, headers
from tests.test_project_admin_sharing import _create
from tests.test_project_review_regressions import PASSWORD, _signed_in
from tests.test_project_review_regressions import accounts as accounts


@pytest.fixture
def sign_in(browser_page, browser_url):
    """Sign the browser in without using the form."""

    def login(username="admin", password="AdminPass123"):
        response = browser_page.request.post(
            browser_url + "/api/v1/auth/login",
            data={"username": username, "password": password},
            headers={"Origin": browser_url},
        )
        assert response.ok
        return browser_page

    return login


# --- Sessions -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "return_to, expected",
    [
        ("/.//evil.invalid/x", "/"),
        ("/x/..//evil.invalid/x", "/"),
        ("//evil.invalid/x", "/"),
        ("/\\evil.invalid/x", "/"),
        ("https://evil.invalid/x", "/"),
        ("/about?a=1#b", "/about?a=1#b"),
    ],
)
def test_sign_in_never_leaves_the_site(
    admin_user_local, browser_page, browser_url, return_to, expected
):
    """A crafted link must not send someone to another site after signing in."""
    page = browser_page
    page.route("**/*evil.invalid/**", lambda route: route.fulfill(body="stolen"))
    page.goto(browser_url + "/sign-in")
    page.evaluate(
        "value => history.replaceState(null, '', '?return_to=' + encodeURIComponent(value))",
        return_to,
    )
    page.get_by_placeholder("username", exact=True).fill("admin")
    page.locator("input[type=password]").fill("AdminPass123")
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.wait_for_url(lambda url: "/sign-in" not in url)
    assert page.url == browser_url + expected


def test_two_tabs_can_refresh_at_the_same_time(admin_user_local, sign_in, browser_url):
    """Sending one refresh token twice looks like theft and ends the session."""
    first = sign_in()
    second = first.context.new_page()
    for page in (first, second):
        page.goto(browser_url + "/about")
    first.context.clear_cookies(name="access_token_cookie")
    start = """() => { window.outcome = import('/frontend/js/api-client.js')
        .then(({ apiClient }) => apiClient.get('/auth/me'))
        .then(() => 'ok', error => error.code); }"""
    rotate = litfoundry.api.auth.rotate_refresh_token

    def slowly(*args, **kwargs):
        sleep(0.5)  # Keep the first renewal in progress while the second tab starts
        return rotate(*args, **kwargs)

    with patch("litfoundry.api.auth.rotate_refresh_token", slowly):
        for page in (first, second):
            page.evaluate(start)
        outcomes = [page.evaluate("() => window.outcome") for page in (first, second)]
    assert outcomes == ["ok", "ok"]
    me = first.request.get(browser_url + "/api/v1/auth/me")
    assert me.ok


def test_sign_out_ends_the_session(admin_user_local, sign_in, browser_url):
    """People on shared computers need a way to end their session."""
    page = sign_in()
    page.goto(browser_url + "/")
    page.get_by_role("button", name="Sign out").click()
    page.wait_for_url(browser_url + "/sign-in")
    expect(page.get_by_role("button", name="Sign out")).to_have_count(0)
    assert page.request.get(browser_url + "/api/v1/auth/me").status == 401


def test_sign_out_is_offered_after_the_access_token_expired(admin_user_local, sign_in, browser_url):
    """The page renews the session, so the menu must notice it too."""
    page = sign_in()
    for name in ("access_token_cookie", "csrf_access_token"):
        page.context.clear_cookies(name=name)
    page.goto(browser_url + "/")
    expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    expect(page.get_by_role("link", name="Audit")).to_be_visible()


def test_sign_out_is_not_offered_to_visitors(app, browser_page, browser_url):
    """Nobody is signed in on the public pages."""
    browser_page.goto(browser_url + "/about")
    expect(browser_page.locator("#about-version")).to_be_visible()
    expect(browser_page.get_by_role("button", name="Sign out")).to_have_count(0)


# --- Administrator pages ----------------------------------------------------------------


def test_failed_directory_test_names_the_controller(client, admin_user_local, sign_in, browser_url):
    """The administrator must learn which controller failed."""
    config = {**CONFIG, "domain_controllers": ["dc1.example.test", "dc2.example.test"]}
    saved = client.put("/api/v1/admin/ad-directory", json=config, headers=headers(client))
    assert saved.status_code == 200, saved.json
    page = sign_in()
    page.goto(browser_url + "/admin/authentication")

    def search(self, *args, **kwargs):
        raise DirectoryConnectionError("synthetic")

    with patch("litfoundry.directory.client.DirectoryClient.connect_and_search", search):
        page.get_by_role("button", name="Test Connection").click()
        expect(page.get_by_text("dc1.example.test: could not connect")).to_be_visible()
        expect(page.get_by_text("dc2.example.test: could not connect")).to_be_visible()


def _write_logs(app, count):
    lines = [
        {
            "timestamp": f"2026-12-29T10:00:{number:02}+00:00",
            "level": "INFO",
            "message": f"entry {number}",
        }
        for number in range(count)
    ]
    path = Path(app.config["DATA_ROOT"]) / "logs" / "litfoundry.log"
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def test_logs_page_order_refresh_and_filters(app, admin_user_local, sign_in, browser_url):
    """Newest entries come first, refreshing can be stopped and filters are sent intact."""
    _write_logs(app, 3)
    page = sign_in()
    requests = []
    page.on("request", lambda r: requests.append(r.url) if "/admin/logs?" in r.url else None)
    page.clock.install()
    page.goto(browser_url + "/admin/logs")
    entries = page.locator("[data-log-entry]")
    expect(entries.first).to_contain_text("entry 2")
    expect(entries.last).to_contain_text("entry 0")

    page.clock.run_for(5100)
    page.wait_for_timeout(200)
    assert len(requests) == 2
    page.get_by_label("Auto-refresh").uncheck()
    page.clock.run_for(20000)
    page.wait_for_timeout(200)
    assert len(requests) == 2
    page.get_by_label("Auto-refresh").check()
    page.clock.run_for(5100)
    page.wait_for_timeout(200)
    assert len(requests) >= 3

    with page.expect_request(lambda r: "request_id=" in r.url) as sent:
        page.get_by_placeholder("Filter by request_id").fill("a&level=ERROR#x")
    assert sent.value.url.endswith("request_id=a%26level%3DERROR%23x")


def test_audit_filters_are_sent_intact(admin_user_local, sign_in, browser_url):
    """Typed text must not become other query parameters."""
    page = sign_in()
    page.goto(browser_url + "/admin/audit")
    with page.expect_request(lambda r: "action=" in r.url) as sent:
        page.get_by_placeholder("Filter by action").fill("a&limit=1")
    assert sent.value.url.endswith("action=a%26limit%3D1")


# --- Projects ---------------------------------------------------------------------------


def test_sharing_failure_is_shown_and_the_choice_reset(app, accounts, sign_in, browser_url):
    """A refused change must not look as if it had been saved."""
    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    page = sign_in("owner", PASSWORD)
    page.goto(f"{browser_url}/projects/{project_id}")
    page.get_by_role("button", name="Sharing", exact=True).click()
    private = page.locator('input[name="visibility"][value="none"]')
    expect(private).to_be_checked()
    archive = f"/api/v1/projects/{project_id}/archive"
    assert owner.post(archive, headers=owner_headers).status_code == 200

    page.locator('input[name="visibility"][value="viewer"]').click()
    expect(page.locator(".sharing-tab").get_by_role("alert")).to_contain_text("archived")
    expect(private).to_be_checked()
    page.locator('input[name="visibility"][value="editor"]').click()
    page.locator(".warning-dialog").get_by_role("button", name="Cancel").click()
    expect(private).to_be_checked()
    page.get_by_placeholder("Search for user...").fill("read")
    access = page.locator(".search-results select")
    for _attempt in range(2):
        access.select_option("viewer")
        expect(page.locator(".sharing-tab").get_by_role("alert")).to_contain_text("archived")
        expect(access).to_have_value("")


def test_edit_project_details(app, accounts, sign_in, browser_url):
    """An editor changes the details, and a concurrent change is not overwritten."""
    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    url = f"/api/v1/projects/{project_id}"
    page = sign_in("owner", PASSWORD)
    page.goto(f"{browser_url}/projects/{project_id}")
    page.get_by_role("button", name="Edit details").click()
    page.get_by_label("Title").fill("Renamed")
    page.get_by_label("Research questions").fill("Why?")
    page.get_by_role("button", name="Save details").click()
    expect(page.get_by_role("heading", name="Renamed")).to_be_visible()
    body = owner.get(url).json
    assert (body["title"], body["research_questions"]) == ("Renamed", "Why?")
    assert body["description"] is None  # An empty field stays unset

    page.get_by_role("button", name="Edit details").click()
    page.get_by_label("Title").fill("Mine")
    other = {**owner_headers, "If-Match": 'W/"2"'}
    assert owner.patch(url, json={"title": "Theirs"}, headers=other).status_code == 200
    page.get_by_role("button", name="Save details").click()
    expect(page.get_by_role("alert")).to_contain_text("changed by someone else")
    expect(page.get_by_label("Title")).to_have_value("Mine")
    assert owner.get(url).json["title"] == "Theirs"
    sent = []
    page.on("request", lambda r: sent.append(r.url) if r.method == "PATCH" else None)
    page.get_by_label("Title").press("Enter")  # submits although there is no save button
    page.wait_for_timeout(200)
    assert sent == []
    page.get_by_role("button", name="Discard my changes").click()
    expect(page.get_by_role("heading", name="Theirs")).to_be_visible()


def test_leaving_the_overview_closes_the_edit_form(app, accounts, sign_in, browser_url):
    """A form must not reappear, least of all for a project archived meanwhile."""
    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    page = sign_in("owner", PASSWORD)
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"{browser_url}/projects/{project_id}")
    page.get_by_role("button", name="Edit details").click()
    page.get_by_label("Title").fill("Unsaved")
    page.get_by_role("button", name="Overview").click()  # already there
    expect(page.get_by_label("Title")).to_have_value("Unsaved")
    page.get_by_role("button", name="Sharing", exact=True).click()
    page.get_by_role("button", name="Overview").click()
    expect(page.get_by_role("heading", name="Audited project")).to_be_visible()
    page.get_by_role("button", name="Edit details").click()
    page.get_by_role("button", name="History & Settings").click()
    page.get_by_role("button", name="Archive Project", exact=True).click()
    expect(page.get_by_role("button", name="Unarchive Project")).to_be_visible()
    page.get_by_role("button", name="Overview").click()
    expect(page.get_by_role("heading", name="Audited project")).to_be_visible()
    expect(page.get_by_role("button", name="Edit details")).to_have_count(0)


def test_viewers_and_archived_projects_have_no_edit_button(app, accounts, sign_in, browser_url):
    """The form is only offered where saving can succeed."""
    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    acl = {"acl": [{"user_id": accounts["reader"], "role": "viewer"}]}
    url = f"/api/v1/projects/{project_id}"
    assert owner.put(url + "/sharing", json=acl, headers=owner_headers).status_code == 200
    page = sign_in("reader", PASSWORD)
    page.goto(f"{browser_url}/projects/{project_id}")
    expect(page.get_by_role("heading", name="Audited project")).to_be_visible()
    expect(page.get_by_role("button", name="Edit details")).to_have_count(0)
    page = sign_in("owner", PASSWORD)
    page.reload()
    expect(page.get_by_role("button", name="Edit details")).to_be_visible()
    assert owner.post(url + "/archive", headers=owner_headers).status_code == 200
    page.reload()
    expect(page.get_by_role("heading", name="Audited project")).to_be_visible()
    expect(page.get_by_role("button", name="Edit details")).to_have_count(0)


def test_administrator_is_told_about_damaged_projects(
    app, accounts, db_session, sign_in, browser_url
):
    """Damage found in the background must not wait for someone to open the project."""
    from litfoundry.catalog.models import ProjectDirectory

    owner, owner_headers = _signed_in(app, "owner")
    project_id = _create(owner, owner_headers)
    page = sign_in()
    page.goto(browser_url + "/")
    expect(page.get_by_role("link", name="Audited project")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_count(0)
    db_session.query(ProjectDirectory).filter_by(id=project_id).update({"state_code": "error"})
    db_session.commit()
    page.reload()
    expect(page.get_by_role("alert")).to_contain_text("Audited project")
    page.goto(browser_url + "/admin/system")
    expect(page.get_by_text("damaged project(s)")).to_be_visible()
