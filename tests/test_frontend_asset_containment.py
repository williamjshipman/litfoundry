"""Regression tests for strict containment of public frontend assets."""

import pytest

from litfoundry.api import frontend
from litfoundry.app import create_app


@pytest.fixture
def asset_app(tmp_path, monkeypatch):
    """Serve a private synthetic installation with adjacent non-public sentinels."""
    root = tmp_path / "frontend"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("outside-installation-secret", encoding="utf-8")
    (root / "secret.txt").write_text("outside-family-secret", encoding="utf-8")
    (root / "index.html").write_text("<html>GUI shell</html>", encoding="utf-8")
    for family in ("vendor", "css", "js"):
        directory = root / family / "nested"
        directory.mkdir(parents=True)
        (directory / "asset.js").write_text(f"{family}-public-asset", encoding="utf-8")
    monkeypatch.setattr(frontend, "_get_frontend_root", lambda: root)
    app = create_app({"TESTING": True, "SECRET_KEY": "test-secret-only"})
    return app, root


@pytest.mark.parametrize("family", ["vendor", "css", "js"])
@pytest.mark.parametrize(
    "filename",
    [
        "../secret.txt",
        "../../secret.txt",
        "%2e%2e/secret.txt",
        "%2e%2e%2f%2e%2e%2fsecret.txt",
        "..%5csecret.txt",
        "%2fsecret.txt",
        "%252e%252e%252fsecret.txt",
        "%5csecret.txt",
        "C:%5csecret.txt",
        "C:secret.txt",
        "..%20/secret.txt",
        "nested/../nested/asset.js",
        "nested%2f%2e%2e%2fnested%2fasset.js",
        "../js/nested/asset.js",
        "missing.js",
    ],
)
def test_asset_routes_refuse_uncontained_paths(asset_app, family, filename):
    """No family can expose neighboring files or accept parent components."""
    app, _ = asset_app
    response = app.test_client().get(f"/frontend/{family}/{filename}", follow_redirects=True)
    assert response.status_code == 404, response.data
    assert response.json["code"] == "NOT_FOUND"
    assert "outside-" not in response.get_data(as_text=True)


@pytest.mark.parametrize(
    ("family", "content_type"),
    [
        ("vendor", "text/javascript"),
        ("css", "text/css"),
        ("js", "text/javascript"),
    ],
)
def test_asset_routes_serve_legitimate_nested_files(asset_app, family, content_type):
    """Valid nested asset paths retain their family-specific response types."""
    app, _ = asset_app
    response = app.test_client().get(f"/frontend/{family}/nested/asset.js")
    assert response.status_code == 200
    assert response.get_data(as_text=True) == f"{family}-public-asset"
    # Windows registry may register application/javascript for JS files.
    if family == "vendor":
        assert response.mimetype in ("text/javascript", "application/javascript")
    else:
        assert response.mimetype == content_type


@pytest.mark.parametrize("family", ["vendor", "css", "js"])
def test_asset_routes_refuse_symlink_escape(asset_app, family):
    """Resolved symlinks cannot cross the designated family directory."""
    app, root = asset_app
    link = root / family / "outside.js"
    try:
        link.symlink_to(root / "secret.txt")
    except OSError:
        pytest.skip("Creating symlinks is not supported in this environment")
    response = app.test_client().get(f"/frontend/{family}/outside.js")
    assert response.status_code == 404
    assert b"outside-family-secret" not in response.data


def test_unknown_frontend_asset_does_not_fall_back_to_shell(asset_app):
    """Unknown asset routes are 404s, while non-asset GUI deep links still work."""
    app, _ = asset_app
    client = app.test_client()
    assert client.get("/frontend/missing/asset.js").status_code == 404
    for gui_path in ("/projects/synthetic", "/nonexistent"):
        response = client.get(gui_path)
        assert response.status_code == 200
        assert response.get_data(as_text=True) == "<html>GUI shell</html>"
    response = client.get("/api/v1/nonexistent")
    assert response.status_code == 404
    assert response.json["code"] == "NOT_FOUND"
    assert response.json["request_id"] == response.headers["X-Request-ID"]
