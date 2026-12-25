"""Shared server-backed browser fixtures; no Node build or external service."""

import os
import sys
from pathlib import Path
from threading import Thread

import pytest
from playwright.sync_api import Error, sync_playwright
from werkzeug.serving import make_server


@pytest.fixture
def browser_chromium():
    """Launch local Chromium and close it after the test."""
    with sync_playwright() as playwright:
        if Path(playwright.chromium.executable_path).is_file():
            browser = playwright.chromium.launch(headless=True)
        else:
            message = "Playwright Chromium is not installed; run uv run playwright install chromium"
            if os.environ.get("CI") and sys.platform == "linux":
                pytest.fail(message)
            if os.environ.get("CI"):
                pytest.skip(message)
            try:
                # Local developer machines may already have Chrome installed.
                browser = playwright.chromium.launch(channel="chrome", headless=True)
            except Error:
                pytest.skip(message)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def browser_page(browser_chromium):
    """Provide an isolated browser context and page for each test."""
    context = browser_chromium.new_context()
    try:
        page = context.new_page()
        page.set_default_timeout(10_000)
        yield page
    finally:
        context.close()


@pytest.fixture
def browser_url(app):
    """Serve the real Flask SPA and an isolated catalogue on a loopback-only port."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
