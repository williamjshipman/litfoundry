"""Browser regressions for the previously unreachable admin and first-run screens."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from flask_jwt_extended import create_access_token
from playwright.sync_api import expect

from litfoundry.catalog import AuditEvent
from tests.browser_fixtures import browser_chromium as browser_chromium
from tests.browser_fixtures import browser_page as browser_page
from tests.browser_fixtures import browser_url as browser_url


def _sign_in(page, base):
    page.goto(base + "/sign-in")
    page.get_by_placeholder("username", exact=True).fill("admin")
    page.locator("input[type=password]").fill("AdminPass123")
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page).to_have_url(base + "/")


def test_browser_setup_token_and_routes(app, browser_page, browser_url):
    """Bootstrap through the shipped setup form; then deep link and reload all admin routes."""
    page = browser_page
    token = (Path(app.config["DATA_ROOT"]) / "bootstrap-token.txt").read_text().strip()
    page.goto(browser_url + "/setup")
    page.get_by_placeholder("Enter your bootstrap token").fill(token)
    page.get_by_placeholder("Secure password").fill("AdminPass123")
    page.get_by_placeholder("Confirm password").fill("AdminPass123")
    with page.expect_response(lambda r: r.url.endswith("/api/v1/setup/admin")) as response:
        page.get_by_role("button", name="Create Admin Account").click()
    assert response.value.ok
    assert response.value.request.post_data_json == {"token": token, "password": "AdminPass123"}
    assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")
    expect(page).to_have_url(browser_url + "/sign-in")
    _sign_in(page, browser_url)
    for route, heading in [
        ("users", "User Management"),
        ("authentication", "Authentication"),
        ("audit", "Audit Log"),
        ("logs", "Application Logs"),
        ("system", "System Information"),
    ]:
        page.goto(browser_url + "/admin/" + route)
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    page.goto(browser_url + "/unknown/path")
    expect(page.get_by_role("heading", name="Page Not Found")).to_be_visible()
    expect(page.get_by_role("link", name="Back to Home")).to_have_attribute("href", "/")


def test_browser_admin_user_mutations_use_real_csrf(
    app, admin_user_local, browser_page, browser_url
):
    """Create, disable, enable, reset and revoke through actual cookie-authenticated endpoints."""
    page = browser_page
    _sign_in(page, browser_url)
    page.goto(browser_url + "/admin/users")
    page.get_by_role("button", name="Create User").click()
    page.get_by_placeholder("Username", exact=True).fill("review-user")
    page.get_by_placeholder("Password", exact=True).fill("InitialPass123")
    csrf = next(
        cookie["value"]
        for cookie in page.context.cookies()
        if cookie["name"] == "csrf_access_token"
    )
    with app.app_context():
        expired = create_access_token(
            identity=admin_user_local.id,
            expires_delta=timedelta(seconds=-1),
            additional_claims={"csrf": csrf},
        )
    page.context.add_cookies(
        [{"name": "access_token_cookie", "value": expired, "url": browser_url, "httpOnly": True}]
    )
    with (
        page.expect_response(lambda r: r.url.endswith("/auth/refresh")) as refresh,
        page.expect_response(
            lambda r: r.status == 201 and r.url.endswith("/admin/users")
        ) as created,
    ):
        page.get_by_role("button", name="Create", exact=True).click()
    assert refresh.value.ok
    assert created.value.status == 201
    assert created.value.request.headers["x-csrf-token"]
    row = page.get_by_role("row").filter(has_text="review-user")
    expect(row).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    row.get_by_role("button", name="Disable").click()
    expect(row.get_by_text("Inactive", exact=True)).to_be_visible()
    row.get_by_role("button", name="Enable").click()
    expect(row.get_by_text("Active", exact=True)).to_be_visible()
    row.get_by_role("button", name="Reset").click()
    page.once("dialog", lambda dialog: dialog.accept("ChangedPass123"))
    with page.expect_response(lambda r: r.url.endswith("/reset-password")) as reset:
        page.get_by_role("button", name="Confirm").click()
    assert reset.value.ok and reset.value.request.headers["x-csrf-token"]
    row.get_by_role("button", name="Revoke").click()
    with page.expect_response(lambda r: r.url.endswith("/revoke-sessions")) as revoked:
        page.get_by_role("button", name="Confirm").click()
    assert revoked.value.ok and revoked.value.request.headers["x-csrf-token"]


def test_browser_ad_configuration_and_user_resolution(admin_user_local, browser_page, browser_url):
    """Use real routes with only the outbound LDAP search mocked."""
    page = browser_page
    _sign_in(page, browser_url)
    page.goto(browser_url + "/admin/authentication")
    page.get_by_role("button", name="Configure Active Directory").click()
    for label, value in [
        ("Domain name", "example.test"),
        ("NetBIOS name", "EXAMPLE"),
        ("UPN suffixes (comma-separated)", "example.test"),
        ("Domain controllers (comma-separated)", "dc.example.test"),
        ("Base DN", "DC=example,DC=test"),
        ("Service account username", "CN=service,DC=example,DC=test"),
        ("Service account password", "ServicePass123"),
    ]:
        page.get_by_label(label, exact=True).fill(value)
    with page.expect_response(
        lambda r: r.url.endswith("/admin/ad-directory") and r.request.method == "PUT"
    ) as saved:
        page.get_by_role("button", name="Save Configuration").click()
    assert saved.value.ok and saved.value.request.headers["x-csrf-token"]
    result = {
        "dn": "CN=person,DC=example,DC=test",
        "attributes": {
            "sAMAccountName": "person",
            "userPrincipalName": "person@example.test",
            "displayName": "Person",
            "objectSid": "S-1-5-21-100",
            "userAccountControl": 0,
        },
    }
    with patch(
        "litfoundry.directory.client.DirectoryClient.connect_and_search", return_value=result
    ):
        with page.expect_response(lambda r: r.url.endswith("/ad-directory/test")) as tested:
            page.get_by_role("button", name="Test Connection").click()
        assert tested.value.ok and tested.value.request.headers["x-csrf-token"]
        with page.expect_response(
            lambda r: r.url.endswith("/admin/ad-directory") and r.request.method == "PUT"
        ) as enabled:
            page.get_by_role("button", name="Enable AD").click()
        assert enabled.value.ok and enabled.value.request.headers["x-csrf-token"]
        expect(page.get_by_text("Enabled", exact=True)).to_be_visible()
        page.goto(browser_url + "/sign-in")
        expect(page.get_by_role("radio", name="Active Directory")).to_be_checked()
        expect(page.get_by_placeholder("DOMAIN\\username or user@domain.com")).to_be_visible()
        page.get_by_role("radio", name="LitFoundry account").check()
        expect(page.get_by_placeholder("username", exact=True)).to_be_visible()

        page.goto(browser_url + "/admin/users")
        page.get_by_role("button", name="Create User").click()
        page.get_by_role("radio", name="Active Directory").check()
        page.get_by_placeholder("UPN (e.g., jsmith@domain.com)").fill("person@example.test")
        with page.expect_response(lambda r: r.url.endswith("/resolve-user")) as resolved:
            page.get_by_role("button", name="Resolve User in AD").click()
        assert resolved.value.ok and resolved.value.request.headers["x-csrf-token"]
        assert resolved.value.request.post_data_json == {"identifier": "person@example.test"}
        expect(page.get_by_text("S-1-5-21-100", exact=True)).to_be_visible()
        with page.expect_response(
            lambda r: r.url.endswith("/admin/users") and r.request.method == "POST"
        ) as created:
            page.get_by_role("button", name="Create AD User").click()
        assert created.value.status == 201
        assert created.value.request.post_data_json["sid"] == "S-1-5-21-100"
        expect(page.get_by_role("row").filter(has_text="person")).to_be_visible()
    page.goto(browser_url + "/admin/authentication")
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Disable AD").click()
    expect(page.get_by_role("button", name="Enable AD")).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(
        lambda r: r.url.endswith("/admin/ad-directory") and r.request.method == "DELETE"
    ) as removed:
        page.get_by_role("button", name="Remove Configuration").click()
    assert removed.value.ok and removed.value.request.headers["x-csrf-token"]
    expect(page.get_by_role("button", name="Configure Active Directory")).to_be_visible()


def test_browser_system_uses_real_runtime_metadata(
    app, admin_user_local, browser_page, browser_url
):
    """The admin screen shows actual runtime data and schema summaries, not placeholders."""
    import platform

    from litfoundry import __version__
    from litfoundry.status import get_expected_catalogue_schema_version

    app.config["LITFOUNDRY_RUN_MODE"] = "workstation"
    app.config["LITFOUNDRY_TRUSTED_PROXIES"] = "127.0.0.1"
    page = browser_page
    _sign_in(page, browser_url)
    with page.expect_response(lambda r: r.url.endswith("/health/ready")) as response:
        page.goto(browser_url + "/admin/system")
    payload = response.value.json()
    assert response.value.ok and payload["system"]["version"] == __version__
    assert payload["system"]["pythonVersion"] == platform.python_version()
    assert payload["migrations"]["catalogue_current"] == get_expected_catalogue_schema_version()
    expect(page.get_by_text("workstation", exact=True)).to_be_visible()
    expect(page.get_by_text(platform.python_version(), exact=True)).to_be_visible()
    expect(page.get_by_text("127.0.0.1", exact=True)).to_be_visible()
    expect(page.get_by_text("Schema and Migration Status")).to_be_visible()


def test_browser_audit_page_shows_event_details(app, admin_user_local, browser_page, browser_url):
    """Admins see who a failed sign-in was for; submitted text cannot pose as markup or fields."""
    submitted = "<b>mallory</b>, outcome: SUCCESS"
    long_name = "x" * 256
    for username in (submitted, long_name):
        response = app.test_client().post(
            "/api/v1/auth/login",
            json={"username": username, "password": "Wrong-Pass-1", "provider": "local"},
        )
        assert response.status_code == 401
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        for action, details in [
            ("text_event", "Admin opened project 'X'"),
            ("nested_event", '{"active": false, "checks": ["bind", "search"]}'),
            ("list_event", '["bind", "search"]'),
            ("empty_event", None),
        ]:
            session.add(
                AuditEvent(
                    id=str(uuid4()),
                    action=action,
                    resource_type="user",
                    details=details,
                    status="success",
                    created_at=datetime.now(timezone.utc),
                )
            )
    page = browser_page
    _sign_in(page, browser_url)
    page.goto(browser_url + "/admin/audit")
    expect(page.get_by_role("columnheader", name="Details", exact=True)).to_be_visible()

    def details_of(text):
        return page.get_by_role("row").filter(has_text=text).get_by_role("cell").last

    failed = details_of("mallory")
    expect(failed.locator("div")).to_have_text(
        [f"identifier: {submitted}", "outcome: UNAUTHENTICATED", "provider: local"]
    )
    expect(failed.locator("b")).to_have_count(0)
    expect(details_of("text_event")).to_have_text("Admin opened project 'X'")
    expect(details_of("nested_event").locator("div")).to_have_text(
        ["active: false", 'checks: ["bind","search"]']
    )
    expect(details_of("list_event")).to_have_text('["bind","search"]')
    expect(details_of("empty_event")).to_have_text("")
    # An unbroken 256-character name wraps instead of pushing the table off screen.
    expect(details_of(long_name)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
