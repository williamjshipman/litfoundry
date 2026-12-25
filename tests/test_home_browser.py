"""Browser acceptance regressions for Home and the new-project wizard."""

import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from tests.browser_fixtures import (
    browser_chromium as browser_chromium,
)
from tests.browser_fixtures import (
    browser_page as browser_page,
)
from tests.browser_fixtures import (
    browser_url as browser_url,
)
from tests.conftest import login_test_admin


def _project(project_id, title, *, owned=False, shared=False, state="ready"):
    return {
        "id": project_id,
        "title": title,
        "owner_name": "Owner",
        "description": "",
        "state_code": state,
        "is_owned": owned,
        "is_shared": shared,
        "created_at": "2026-12-25T12:00:00Z",
        "updated_at": "2026-12-25T12:00:00Z",
    }


def _project_response(route, items, next_cursor=None):
    route.fulfill(json={"items": items, "next_cursor": next_cursor})


def test_home_paginates_groups_filters_and_opens_by_keyboard(browser_page, browser_url):
    """The real rendered page groups all pages, filters archive/search, and opens a link."""
    page = browser_page
    owned = _project("owned", "Owned project", owned=True)
    shared = _project("shared", "Shared project", shared=True)
    visible = _project("visible", "Public project")
    archived = _project("archived", "Archived project", owned=True, state="archived")
    later = _project("later", "Needle beyond page 50", shared=True)
    first = [owned, shared, visible, archived]
    first.extend(_project(f"extra-{i}", f"Other project {i}") for i in range(46))
    calls = []

    def projects(route):
        url = urlsplit(route.request.url)
        if url.path == "/api/v1/projects":
            cursor = parse_qs(url.query).get("cursor", [None])[0]
            calls.append(cursor)
            if cursor is None:
                _project_response(route, first, "opaque-next-token")
            else:
                assert cursor == "opaque-next-token"
                _project_response(route, [later])
        elif url.path == "/api/v1/projects/owned":
            route.fulfill(json=owned)
        else:
            route.continue_()

    page.route("**/api/v1/projects**", projects)
    page.goto(browser_url)
    expect(page.locator(".project-card")).to_have_count(51)
    assert calls == [None, "opaque-next-token"]
    own_group = page.get_by_role("heading", name="My Projects", exact=True).locator("..")
    shared_group = page.get_by_role("heading", name="Shared with Me", exact=True).locator("..")
    visible_group = page.get_by_role("heading", name="Other Projects", exact=True).locator("..")
    expect(own_group.get_by_text("Owned project", exact=True)).to_be_visible()
    expect(shared_group.get_by_text("Shared project", exact=True)).to_be_visible()
    expect(visible_group.get_by_text("Public project", exact=True)).to_be_visible()
    expect(shared_group.get_by_text("Needle beyond page 50", exact=True)).to_be_visible()

    page.get_by_role("button", name="Active", exact=True).click()
    expect(page.locator(".project-card")).to_have_count(50)
    page.get_by_role("button", name="Archived", exact=True).click()
    expect(page.locator(".project-card")).to_have_count(1)
    expect(page.locator(".project-card")).to_contain_text("Archived project")
    expect(page.locator(".project-card").get_by_text("Archived", exact=True)).to_be_visible()

    page.get_by_role("button", name="All", exact=True).click()
    search = page.get_by_role("textbox", name="Search projects")
    search.fill("NEEDLE")
    expect(page.locator(".project-card")).to_have_count(1)
    expect(page.locator(".project-card")).to_contain_text("Needle beyond page 50")
    search.fill("missing project")
    expect(page.get_by_text("Try changing the search text or filters")).to_be_visible()
    search.fill("")
    expect(page.locator(".project-card")).to_have_count(51)

    # Reach the first card by Tab and activate with Enter. It is a native link,
    # not a div simulating a link that is unreachable from the keyboard.
    page.get_by_role("button", name="Archived", exact=True).focus()
    page.keyboard.press("Tab")
    link = page.locator(".project-card").first
    expect(link).to_be_focused()
    assert link.get_attribute("href") == "/projects/owned"
    assert link.evaluate("(el) => getComputedStyle(el).outlineStyle") == "solid"
    page.keyboard.press("Enter")
    expect(page).to_have_url(browser_url + "/projects/owned")
    expect(
        page.locator(".project-overview").get_by_role("heading", name="Owned project")
    ).to_be_visible()


def test_home_loading_error_retry_and_empty(browser_page, browser_url):
    """A real pending request shows loading; error retry replaces it with empty state."""
    page = browser_page
    requests = []

    def projects(route):
        requests.append(route)
        if len(requests) > 1:
            _project_response(route, [])

    page.route("**/api/v1/projects", projects)
    page.goto(browser_url, wait_until="domcontentloaded")
    expect(page.get_by_text("Loading projects...", exact=True)).to_be_visible()
    assert len(requests) == 1
    requests[0].fulfill(
        status=503,
        json={"code": "MAINTENANCE_IN_PROGRESS", "message": "Unavailable", "request_id": "ref-123"},
    )
    expect(page.get_by_text("Unavailable (Reference: ref-123)")).to_be_visible()
    page.get_by_role("button", name="Retry", exact=True).click()
    expect(page.get_by_text("No projects found", exact=True)).to_be_visible()
    expect(page.get_by_text("Create your first project to get started")).to_be_visible()
    assert len(requests) == 2


def test_home_401_refresh_and_retry_once(browser_page, browser_url):
    """Home uses the shared client and retries once after a successful refresh."""
    page = browser_page
    calls = []
    refresh_headers = []
    page.context.add_cookies(
        [{"name": "csrf_refresh_token", "value": "refresh-csrf", "url": browser_url}]
    )

    def projects(route):
        calls.append(route.request.method)
        if len(calls) == 1:
            route.fulfill(
                status=401,
                json={"code": "UNAUTHENTICATED", "message": "Expired", "request_id": "r1"},
            )
        else:
            _project_response(route, [_project("renewed", "Renewed session", owned=True)])

    def refresh(route):
        refresh_headers.append(route.request.headers.get("x-csrf-token"))
        route.fulfill(json={"ok": True})

    page.route("**/api/v1/projects", projects)
    page.route("**/api/v1/auth/refresh", refresh)
    page.goto(browser_url)
    expect(page.get_by_text("Renewed session", exact=True)).to_be_visible()
    assert calls == ["GET", "GET"]
    assert refresh_headers == ["refresh-csrf"]


def test_home_failed_refresh_goes_to_sign_in_without_loop(browser_page, browser_url):
    """A rejected refresh is terminal and redirects once with the original route."""
    page = browser_page
    refresh_calls = []

    def unauthenticated(route):
        route.fulfill(
            status=401,
            json={"code": "UNAUTHENTICATED", "message": "Expired", "request_id": "r1"},
        )

    def refresh(route):
        refresh_calls.append(route.request.method)
        unauthenticated(route)

    page.route("**/api/v1/projects", unauthenticated)
    page.route("**/api/v1/auth/refresh", refresh)
    page.goto(browser_url + "/?q=flotation")
    expect(page).to_have_url(re.compile(r"/sign-in\?return_to="))
    expect(page.get_by_role("button", name="Sign in", exact=True)).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)["return_to"] == ["/?q=flotation"]
    assert refresh_calls == ["POST"]


def test_real_wizard_creates_project_and_opens_overview(browser_page, browser_url, app, client):
    """Sign in through the shipped GUI and create via the real cookie/CSRF API."""
    login_test_admin(app, client)
    page = browser_page
    page.goto(browser_url + "/sign-in")
    page.get_by_placeholder("username", exact=True).fill("admin")
    page.locator("input[type=password]").fill("AdminPass123")
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("button", name="New Project", exact=True)).to_be_visible()
    page.get_by_role("button", name="New Project", exact=True).click()
    page.get_by_label("Project Title *").fill("Flotation digital twins")
    page.get_by_label("Aims and Objectives").fill("Predict flotation recovery")
    page.get_by_label("Research Questions").fill("Which model works best?")
    page.get_by_role("button", name="Create Project", exact=True).click()
    expect(page).to_have_url(re.compile(r"/projects/[0-9a-fA-F-]+$"), timeout=20_000)
    overview = page.locator(".project-overview")
    expect(overview.get_by_role("heading", name="Flotation digital twins")).to_be_visible()
    expect(overview.get_by_text("Predict flotation recovery", exact=True)).to_be_visible()
    expect(overview.get_by_text("Which model works best?", exact=True)).to_be_visible()
    expect(overview.get_by_text("ready", exact=True)).to_be_visible()
    expect(overview.get_by_text("admin", exact=True)).to_be_visible()
