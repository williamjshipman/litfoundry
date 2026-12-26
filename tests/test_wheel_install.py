"""Smoke-test the non-editable wheel, outside the source checkout."""

import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_installed_wheel_runtime_resources(tmp_path):
    """Build and install a wheel, then drive CLI, API and frontend from its data."""
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("Wheel smoke test requires uv (the project's build tool)")

    wheel_dir = tmp_path / "wheels"
    subprocess.run(
        [uv, "build", "--offline", "--wheel", "--out-dir", str(wheel_dir)],
        cwd=ROOT,
        check=True,
        timeout=120,
        capture_output=True,
        text=True,
    )
    (wheel,) = wheel_dir.glob("litfoundry-*.whl")
    with ZipFile(wheel) as archive:
        names = set(archive.namelist())
        assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)
        # Bundled vendored bytes and notices are part of the distribution.
        for source in (ROOT / "frontend" / "vendor").iterdir():
            if source.is_file():
                assert (
                    archive.read(f"litfoundry/frontend/vendor/{source.name}") == source.read_bytes()
                )

    target = tmp_path / "installed"
    subprocess.run(
        [uv, "pip", "install", "--offline", "--no-deps", "--target", str(target), str(wheel)],
        cwd=tmp_path,
        check=True,
        timeout=120,
        capture_output=True,
        text=True,
    )
    # Existing dev interpreter provides dependencies, but -I ignores PYTHONPATH and
    # we explicitly put the actual wheel installation before the editable package.
    script = """
import sys
from pathlib import Path

installed = Path(sys.argv[1])
root = Path(sys.argv[2])
sys.path.insert(0, str(installed))

import litfoundry
from click.testing import CliRunner
from litfoundry.app import create_app
from litfoundry.cli import main
from litfoundry.project_migrations import (
    get_latest_project_schema_version, get_project_schema_version,
)
from litfoundry.resources import runtime_resource_root
from litfoundry.status import get_catalogue_schema_version, get_expected_catalogue_schema_version

package = installed / "litfoundry"
assert Path(litfoundry.__file__).resolve().is_relative_to(package)
assert runtime_resource_root("frontend") == package / "frontend"
assert runtime_resource_root("migrations") == package / "migrations"
result = CliRunner().invoke(main, ["init", "--data-root", str(root)])
assert result.exit_code == 0, result.output
assert get_catalogue_schema_version(root / "catalog.sqlite") == (
    get_expected_catalogue_schema_version()
) > 0
app = create_app({"DATA_ROOT": root, "TESTING": True})
client = app.test_client()
for path in ("/setup", "/frontend/js/main.js", "/frontend/css/app.css",
             "/frontend/vendor/vue.runtime.esm-browser.prod.js", "/frontend/vendor/axios.min.js",
             "/frontend/vendor/echarts.min.js"):
    response = client.get(path)
    assert response.status_code == 200 and response.data, path
assert b'/frontend/js/main.js' in client.get("/admin/users").data
origin = {"Origin": "http://localhost"}
token = (root / "bootstrap-token.txt").read_text().strip()
response = client.post(
    "/api/v1/setup/admin", json={"token": token, "password": "WheelSmoke123!"}, headers=origin,
)
assert response.status_code == 200, response.json
response = client.post(
    "/api/v1/auth/login",
    json={"username": "admin", "password": "WheelSmoke123!"}, headers=origin,
)
assert response.status_code == 200, response.json
csrf = client.get_cookie("csrf_access_token")
assert csrf
response = client.post("/api/v1/projects", json={"title": "Installed wheel project"},
                       headers={**origin, "X-CSRF-TOKEN": csrf.value})
assert response.status_code == 201, response.json
project = root / "projects" / response.json["id"]
assert get_project_schema_version(project) == get_latest_project_schema_version() > 0
result = CliRunner().invoke(main, ["migrate", "--data-root", str(root)])
assert result.exit_code == 0, result.output
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(target), str(tmp_path / "data")],
        cwd=tmp_path,
        timeout=120,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
