"""Regression tests for unavailable catalogue behavior and factory injection."""

import pytest
from flask_jwt_extended import create_access_token, get_csrf_token
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import scoped_session, sessionmaker

from litfoundry.api.errors import ApiError
from litfoundry.app import create_app
from litfoundry.catalog import create_catalog_engine

TEST_CONFIG = {
    "TESTING": True,
    "SECRET_KEY": "test-only-signing-key-for-catalogue-availability",
}


@pytest.mark.parametrize("root_kind", ["unconfigured", "missing", "empty"])
def test_unavailable_catalogue_routes(tmp_path, root_kind):
    """Missing catalogues produce consistent 503s without creating any files."""
    config = TEST_CONFIG.copy()
    root = tmp_path / "missing" if root_kind == "missing" else tmp_path
    if root_kind != "unconfigured":
        config["LITFOUNDRY_DATA_ROOT"] = str(root)
    app = create_app(config)
    client = app.test_client()
    client.environ_base["HTTP_ORIGIN"] = "http://localhost"

    assert client.get("/api/v1/health/live").status_code == 200
    denied = client.get("/api/v1/health/ready")
    assert denied.status_code in (401, 403)
    assert denied.json["code"] == "FORBIDDEN"

    for endpoint in ("/api/v1/setup/status", "/api/v1/auth/methods"):
        response = client.get(endpoint)
        assert response.status_code == 503
        assert response.json["code"] == "MAINTENANCE_IN_PROGRESS"
        assert response.json["request_id"] == response.headers["X-Request-ID"]

    login = client.post(
        "/api/v1/auth/login", json={"username": "test-user", "password": "test-only"}
    )
    assert login.status_code == 503
    assert login.json["code"] == "MAINTENANCE_IN_PROGRESS"

    with app.app_context():
        token = create_access_token(identity="test-identity")
        csrf_token = get_csrf_token(token)
    client.set_cookie("access_token_cookie", token)

    # A valid signature does not prove the identity is an administrator.
    denied = client.get("/api/v1/health/ready")
    assert denied.status_code in (401, 403)
    assert denied.json["code"] == "FORBIDDEN"
    assert "catalogue" not in denied.json["message"].lower()
    assert "checks" not in denied.json and "reason" not in denied.json

    assert client.get("/api/v1/auth/me").status_code == 503
    for endpoint in ("/api/v1/jobs", "/api/v1/jobs/test-id", "/api/v1/jobs/queue/health"):
        response = client.get(endpoint)
        assert response.status_code == 503, endpoint
        assert response.json["code"] == "MAINTENANCE_IN_PROGRESS"

    response = client.post(
        "/api/v1/jobs/test-id/cancel",
        headers={"Origin": "http://localhost", "X-CSRF-TOKEN": csrf_token},
    )
    assert response.status_code == 503
    assert response.json["code"] == "MAINTENANCE_IN_PROGRESS"

    factory = app.config["DB_SESSION_FACTORY"]
    with pytest.raises(ApiError) as error:
        factory.session_factory()
    assert error.value.code == "MAINTENANCE_IN_PROGRESS"
    factory.remove()
    assert not (root / "catalog.sqlite").exists()
    if root_kind == "missing":
        assert not root.exists()


@pytest.mark.parametrize("configured_root", [False, True])
def test_explicit_scoped_factory_is_preserved_and_removed(tmp_path, configured_root):
    """Preserve the injected scoped factory and clean up its request session."""
    engine = create_engine("sqlite:///:memory:")
    factory = scoped_session(sessionmaker(bind=engine))
    config = {**TEST_CONFIG, "DB_SESSION_FACTORY": factory}
    if configured_root:
        config["LITFOUNDRY_DATA_ROOT"] = str(tmp_path / "missing")
    try:
        app = create_app(config)
        assert app.config["DB_SESSION_FACTORY"] is factory
        with app.app_context():
            assert factory.execute(text("SELECT 1")).scalar() == 1
            assert factory.registry.has()
        assert not factory.registry.has()
        assert not (tmp_path / "missing").exists()
    finally:
        factory.remove()
        engine.dispose()


def test_existing_catalogue_engine_never_recreates_deleted_database(tmp_path):
    """SQLite read/write mode avoids implicit creation even with an existing engine."""
    catalog_path = tmp_path / "catalogue with spaces #.sqlite"
    create = create_catalog_engine(catalog_path)
    try:
        with create.begin() as conn:
            conn.execute(text("CREATE TABLE example (id INTEGER PRIMARY KEY)"))
    finally:
        create.dispose()

    engine = create_catalog_engine(catalog_path, require_existing=True)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM example")).scalar() == 0
        catalog_path.unlink()
        with pytest.raises(OperationalError), engine.connect():
            pytest.fail("A deleted catalogue must not be created by opening a connection")
        assert not catalog_path.exists()
    finally:
        engine.dispose()
    with pytest.raises(FileNotFoundError):
        create_catalog_engine(catalog_path, require_existing=True)
    assert not catalog_path.exists()


def test_cached_job_engine_cannot_recreate_missing_catalogue(tmp_path):
    """A catalogue removed after the job engine is cached remains missing."""
    from litfoundry.api.jobs import get_catalog_engine

    catalog_path = tmp_path / "catalog.sqlite"
    create = create_catalog_engine(catalog_path)
    try:
        with create.begin() as conn:
            conn.execute(text("CREATE TABLE example (id INTEGER PRIMARY KEY)"))
    finally:
        create.dispose()

    app = create_app({**TEST_CONFIG, "DATA_ROOT": tmp_path})
    with app.app_context():
        engine = get_catalog_engine()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT 1")).scalar() == 1
        catalog_path.unlink()
        with pytest.raises(ApiError) as error:
            get_catalog_engine()
        assert error.value.status == 503
        assert not catalog_path.exists()
        engine.dispose()
