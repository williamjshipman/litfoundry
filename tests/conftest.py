"""Pytest configuration and shared fixtures."""

import tempfile
from pathlib import Path

import pytest
from flask.testing import FlaskClient


class BrowserTestClient(FlaskClient):
    """Use a same-origin browser's headers for ordinary API calls.

    Raw Flask clients remain available for absent-Origin/Referer tests.
    """

    def __init__(self, *args, **kwargs):
        """Initialize the test browser with its default localhost origin."""
        super().__init__(*args, **kwargs)
        self.environ_base["HTTP_ORIGIN"] = "http://localhost"


@pytest.fixture
def app():
    """Create a Flask app for testing."""
    from litfoundry.app import create_app
    from litfoundry.initialization import initialize_data_root

    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        initialize_data_root(root)
        report_test_worker(root)
        config = {
            "LITFOUNDRY_DATA_ROOT": str(root),
            "TESTING": True,
            "SECRET_KEY": "test-secret-key-for-testing-only",
        }
        app = create_app(config)
        app.test_client_class = BrowserTestClient
        factory = app.config["DB_SESSION_FACTORY"]
        try:
            yield app
        finally:
            factory.remove()
            factory.session_factory.kw["bind"].dispose()


@pytest.fixture
def client(app):
    """Create a Flask test client."""
    return app.test_client()


@pytest.fixture
def app_client(app):
    """Create a Flask app and test client."""
    return (app, app.test_client())


@pytest.fixture
def db_session(app):
    """Create a database session for testing."""
    with app.config["DB_SESSION_FACTORY"].session_factory() as session:
        yield session


@pytest.fixture
def admin_user_local(app, client, db_session):
    """Create an admin user and log them in."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from litfoundry.auth import get_password_hasher
    from litfoundry.catalog import User

    hasher = get_password_hasher()
    admin = User(
        id=str(uuid4()),
        account_type="local",
        username="admin",
        username_normalized="admin",
        password_hash=hasher.hash("AdminPass123"),
        must_change_password=False,
        role="admin",
        active=True,
        session_version=0,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db_session.add(admin)
    db_session.commit()
    db_session.refresh(admin)

    # Login to get JWT token - the Flask test client will preserve cookies across requests
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "AdminPass123"},
        headers={"Origin": "http://localhost"},
    )

    # Verify login was successful (200 OK)
    if response.status_code != 200:
        import pytest

        pytest.fail(f"Login failed with status {response.status_code}: {response.get_json()}")

    return admin


def login_test_admin(app, client):
    """Seed a local admin and authenticate through the real cookie login flow."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from litfoundry.auth import get_password_hasher
    from litfoundry.catalog import User

    assert app.config.get("JWT_SECRET_KEY"), "App has no configured session signing key"
    with app.config["DB_SESSION_FACTORY"].session_factory.begin() as session:
        session.add(
            User(
                id=str(uuid4()),
                account_type="local",
                username="admin",
                username_normalized="admin",
                password_hash=get_password_hasher().hash("AdminPass123"),
                must_change_password=False,
                role="admin",
                active=True,
                session_version=0,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "AdminPass123"},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 200, response.get_json()
    return client


def report_test_worker(root):
    """Record a live worker, which a healthy installation requires."""
    from litfoundry.catalog import create_catalog_engine
    from litfoundry.jobs import JobQueue

    engine = create_catalog_engine(Path(root) / "catalog.sqlite", require_existing=True)
    try:
        JobQueue(engine, "test-worker").record_heartbeat()
    finally:
        engine.dispose()


def create_test_project(engine, owner_user_id):
    """Seed a catalogue project with a real owner and enabled foreign keys."""
    from datetime import datetime, timezone
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker

    from litfoundry.catalog.models import ProjectDirectory

    project_id = str(uuid4())
    with sessionmaker(bind=engine).begin() as session:
        session.add(
            ProjectDirectory(
                id=project_id,
                relative_path=f"projects/{project_id}",
                owner_user_id=owner_user_id,
                title="Test project",
                public_access="none",
                state_code="ready",
                project_schema_version=1,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
    return project_id
