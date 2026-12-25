"""Browser-backed tests of the CSP-safe frontend helpers and product identity."""

from litfoundry.constants import ProductConstants
from tests.browser_fixtures import browser_chromium as browser_chromium
from tests.browser_fixtures import browser_page as browser_page
from tests.browser_fixtures import browser_url as browser_url


def test_about_page_serves_current_identity(browser_page, browser_url, app):
    """About is reachable in the SPA and renders escaped server metadata."""
    app.config["LITFOUNDRY_VERSION"] = "9.8.7<custom>"
    browser_page.goto(f"{browser_url}/about")
    browser_page.locator("#about-version").wait_for()
    assert browser_page.locator("#about-version").text_content() == "9.8.7<custom>"
    assert browser_page.locator("#about-version custom").count() == 0
    body = browser_page.locator("main").inner_text()
    assert ProductConstants.NAME in body
    assert ProductConstants.TAGLINE in body
    assert ProductConstants.DESCRIPTION in body
    assert ProductConstants.LICENSE in body
    assert ProductConstants.ADMIN_DISCLOSURE in body
    assert ProductConstants.NAME in browser_page.title()


def test_route_label_never_parses_html(browser_page, browser_url):
    """Route text is displayed literally; no element or event handler is injected."""
    browser_page.goto(f"{browser_url}/about")
    result = browser_page.evaluate(
        """async () => {
            const { Router } = await import('/frontend/js/router.js');
            const router = new Router();
            const payload = '<img src=x onerror="window.routeInjected=true">';
            const fixture = document.createElement('div');
            fixture.id = 'router-view';
            document.body.append(fixture);
            router.routes = [{ match: () => ({}), guard: null, path: payload }];
            await router.render();
            return {
                matches: fixture.textContent === payload,
                injectedElements: fixture.querySelectorAll('img').length,
                injected: !!window.routeInjected,
            };
        }"""
    )
    assert result == {"matches": True, "injectedElements": 0, "injected": False}


def test_text_helpers_render_text_and_check_normalized_origin(browser_page, browser_url):
    """Former Jest checks now exercise real Vue DOM rendering and hostile URLs."""
    browser_page.goto(f"{browser_url}/about")
    result = browser_page.evaluate(
        """async () => {
            const { createApp, h } = await import(
                '/frontend/vendor/vue.runtime.esm-browser.prod.js'
            );
            const {
                text, safeLink, safeCode, safeHeading, isTextOnly, escapeHtml
            } = await import('/frontend/js/text-helpers.js');
            const payload = '<img src=x onerror="window.helperInjected=true">';
            const fixture = document.createElement('div');
            document.body.append(fixture);
            const external = 'https://external.invalid';
            const instance = createApp({
                render: () => h('div', [
                    h('p', {id: 'safe-text-test'}, text(payload)),
                    safeLink('/projects', 'Projects'),
                    safeLink(window.location.origin + '/about', 'Same origin'),
                    safeLink(external, 'External'),
                    safeLink('//external.invalid/path', 'Protocol relative'),
                    safeLink('javascript:alert(1)', 'Unsafe scheme'),
                    safeLink(window.location.origin + '.external.invalid', 'Lookalike'),
                    safeCode('const x = 1;'),
                    safeHeading(1, 'Title'),
                    safeHeading(7, 'High'),
                    safeHeading(0, 'Low'),
                ]),
            });
            instance.mount(fixture);
            const result = {
                textRenderedLiterally:
                    fixture.querySelector('#safe-text-test').textContent === payload,
                injectedElements: fixture.querySelectorAll('img').length,
                injected: !!window.helperInjected,
                links: [...fixture.querySelectorAll('a')].map(el => el.textContent),
                spans: [...fixture.querySelectorAll('span')].map(el => el.textContent),
                code: fixture.querySelector('code').textContent,
                headings: [...fixture.querySelectorAll('h1, h6')].map(
                    el => [el.tagName, el.textContent]
                ),
                plain: text('hello'),
                nullText: text(null),
                detection: [isTextOnly('hello world'), isTextOnly('<b>bold</b>'),
                            isTextOnly('<script>')],
                escaped: [escapeHtml('<b>text</b>'), escapeHtml('"quoted"'), escapeHtml('a & b')],
            };
            instance.unmount();
            fixture.remove();
            return result;
        }"""
    )
    assert result == {
        "textRenderedLiterally": True,
        "injectedElements": 0,
        "injected": False,
        "links": ["Projects", "Same origin"],
        "spans": ["External", "Protocol relative", "Unsafe scheme", "Lookalike"],
        "code": "const x = 1;",
        "headings": [["H1", "Title"], ["H6", "High"], ["H1", "Low"]],
        "plain": "hello",
        "nullText": "",
        "detection": [True, False, False],
        "escaped": ["&lt;b&gt;text&lt;/b&gt;", "&quot;quoted&quot;", "a &amp; b"],
    }


def test_job_progress_module_uses_served_vue(browser_page, browser_url):
    """The browser can import JobProgress and render it without an import map."""
    browser_page.goto(f"{browser_url}/about")
    browser_page.route(
        "**/api/v1/jobs/test-job",
        lambda route: route.fulfill(
            json={
                "id": "test-job",
                "status": "completed",
                "created_at": "2026-12-25T12:00:00Z",
            }
        ),
    )
    browser_page.evaluate(
        """async () => {
            const { createApp, h } = await import(
                '/frontend/vendor/vue.runtime.esm-browser.prod.js'
            );
            const { default: JobProgress } = await import('/frontend/js/job-progress.js');
            const fixture = document.createElement('div');
            fixture.id = 'job-test';
            document.body.append(fixture);
            const instance = createApp({
                render: () => h(JobProgress, {jobId: 'test-job'}),
            });
            instance.mount(fixture);
            window.unmountTestJobProgress = () => instance.unmount();
        }"""
    )
    try:
        browser_page.locator("#job-test .job-progress__status").wait_for()
        browser_page.get_by_text("COMPLETED", exact=True).wait_for()
        assert browser_page.locator("#job-test .job-progress__id").text_content() == "test-job"
    finally:
        browser_page.evaluate("window.unmountTestJobProgress()")
