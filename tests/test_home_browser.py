"""Browser acceptance regressions for Home and the new-project wizard."""

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from flask_jwt_extended import create_access_token
from playwright.sync_api import expect

from litfoundry.catalog import User
from litfoundry.jobs.queue import JobQueue
from litfoundry.jobs.types import JobProgress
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
    page.route("**/api/v1/jobs", lambda route: route.fulfill(json={"jobs": []}))
    owned = _project("owned", "Owned project", owned=True)
    shared = _project("shared", "Shared project", shared=True)
    visible = _project("visible", "Public project")
    archived = _project("archived", "Archived project", owned=True, state="archived")
    later = _project("later", "Needle beyond page 50", shared=True)
    visible["description"] = "needle"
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
    search = page.get_by_role("textbox", name="Search project titles")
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
    page.route("**/api/v1/jobs", lambda route: route.fulfill(json={"jobs": []}))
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
    page.route("**/api/v1/jobs", lambda route: route.fulfill(json={"jobs": []}))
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
    page.route("**/api/v1/jobs", lambda route: route.fulfill(json={"jobs": []}))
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
    page.get_by_role("button", name="History & Settings").click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Archive Project", exact=True).click()
    expect(page.get_by_role("button", name="Unarchive Project", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Unarchive Project", exact=True).click()
    expect(page.get_by_role("button", name="Archive Project", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Delete Project", exact=True).click()
    dialog = page.get_by_role("dialog", name="Confirm project deletion")
    expect(dialog.get_by_role("button", name="Confirm Delete")).to_be_disabled()
    expect(dialog.get_by_role("button", name="Export Project (unavailable)")).to_be_disabled()
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_have_count(0)
    page.get_by_role("button", name="Delete Project", exact=True).click()
    dialog.get_by_label("Type the project title to confirm").fill("Flotation digital twins")
    dialog.get_by_role("button", name="Confirm Delete").click()
    expect(page).to_have_url(browser_url + "/")
    expect(page.get_by_text("No projects found", exact=True)).to_be_visible()


def test_home_recent_job_error_retry(browser_page, browser_url):
    """Recent-job request errors retry separately without hiding projects."""
    page = browser_page
    page.route("**/api/v1/projects", lambda route: _project_response(route, []))
    requests = []

    def jobs(route):
        requests.append(route)
        if len(requests) == 1:
            route.fulfill(
                status=503,
                json={
                    "code": "MAINTENANCE_IN_PROGRESS",
                    "message": "Jobs unavailable",
                    "request_id": "jobs-ref",
                },
            )
        else:
            route.fulfill(json={"jobs": []})

    page.route("**/api/v1/jobs", jobs)
    page.goto(browser_url)
    recent = page.get_by_role("region", name="Recent jobs")
    expect(recent.get_by_text("Jobs unavailable (Reference: jobs-ref)")).to_be_visible()
    expect(page.get_by_text("No projects found")).to_be_visible()
    recent.get_by_role("button", name="Retry").click()
    expect(recent.get_by_text("No recent jobs")).to_be_visible()
    assert len(requests) == 2


def test_home_recent_job_progress_updates_without_reload(browser_page, browser_url, app, client):
    """Real job progress changes in Home as the job queue is polled."""
    login_test_admin(app, client)
    factory = app.config["DB_SESSION_FACTORY"].session_factory
    with factory() as session:
        user_id = session.query(User).filter_by(username="admin").one().id
    queue = JobQueue(factory.kw["bind"], worker_id="browser-test")
    job_id = queue.enqueue("browser-research", user_id)
    assert queue.claim().id == job_id
    queue._update_progress(job_id, JobProgress(percent_complete=20, message="Starting"))
    page = browser_page
    response = page.request.post(
        browser_url + "/api/v1/auth/login",
        data={"username": "admin", "password": "AdminPass123"},
        headers={"Origin": browser_url},
    )
    assert response.ok
    requests = []
    page.on(
        "request",
        lambda req: requests.append(req.url) if req.url.endswith("/api/v1/jobs") else None,
    )
    page.goto(browser_url)
    recent = page.get_by_role("region", name="Recent jobs")
    expect(recent.get_by_text("20%", exact=False)).to_be_visible()
    queue._update_progress(job_id, JobProgress(percent_complete=65, message="Working"))
    expect(recent.get_by_text("65%", exact=False)).to_be_visible(timeout=8000)
    expect(recent.get_by_text("Working", exact=True)).to_be_visible()
    assert len(requests) >= 2
    page.get_by_role("button", name="New Project").click()
    expect(page.get_by_role("heading", name="Create a New Project")).to_be_visible()
    previous_count = len(requests)
    page.wait_for_timeout(3400)
    assert len(requests) == previous_count


def test_real_expired_access_cookie_refreshes_home(browser_page, browser_url, app, client):
    """A real expired access token is refreshed using the existing refresh cookie."""
    login_test_admin(app, client)
    page = browser_page
    page.goto(browser_url + "/sign-in")
    page.get_by_placeholder("username", exact=True).fill("admin")
    page.locator("input[type=password]").fill("AdminPass123")
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_text("No projects found", exact=True)).to_be_visible()
    factory = app.config["DB_SESSION_FACTORY"].session_factory
    with factory() as session:
        user_id = session.query(User).filter_by(username="admin").one().id
    with app.app_context():
        expired = create_access_token(identity=user_id, expires_delta=timedelta(seconds=-1))
    page.context.add_cookies(
        [{"name": "access_token_cookie", "value": expired, "url": browser_url, "httpOnly": True}]
    )
    with page.expect_response(
        lambda response: response.url.endswith("/api/v1/auth/refresh")
    ) as refresh:
        page.reload()
    assert refresh.value.ok
    expect(page.get_by_text("No projects found", exact=True)).to_be_visible()
    expect(page.get_by_text("No recent jobs", exact=True)).to_be_visible()
    expect(page).to_have_url(browser_url + "/")


def test_invalid_login_does_not_refresh(browser_page, browser_url, app, client):
    """Bad credentials remain on sign-in with the generic error and no refresh."""
    login_test_admin(app, client)
    page = browser_page
    calls = []
    page.on("request", lambda request: calls.append(request.url))
    page.goto(browser_url + "/sign-in")
    page.get_by_placeholder("username", exact=True).fill("admin")
    page.locator("input[type=password]").fill("wrong-password")
    with page.expect_response(
        lambda response: response.url.endswith("/api/v1/auth/login")
    ) as login:
        page.get_by_role("button", name="Sign in", exact=True).click()
    assert login.value.status == 401
    expect(page.get_by_text("Invalid credentials", exact=True)).to_be_visible()
    expect(page).to_have_url(browser_url + "/sign-in")
    # The shared API client likewise treats a login 401 as a terminal credentials error.
    code = page.evaluate("""async () => {
        const {apiClient} = await import('/frontend/js/api-client.js');
        try {
            await apiClient.post('/auth/login', {username: 'admin', password: 'wrong-password'});
        } catch (error) {
            return error.code;
        }
    }""")
    assert code == "UNAUTHENTICATED"
    assert not any(url.endswith("/api/v1/auth/refresh") for url in calls)
