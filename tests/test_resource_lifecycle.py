"""Regressions for data-root and file-handler lifetime on Windows."""

import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import text

from litfoundry.app import create_app
from litfoundry.initialization import initialize_data_root
from litfoundry.logging import setup_logging, shutdown_logging


def test_catalogue_handles_released_without_garbage_collection():
    """The live app may outlast its data root without pinning SQLite handles."""
    with TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        initialize_data_root(root)
        app = create_app({"LITFOUNDRY_DATA_ROOT": str(root), "TESTING": True})
        with app.app_context():
            session = app.config["DB_SESSION_FACTORY"]()
            assert session.execute(text("SELECT 1")).scalar() == 1

        # App and session are still referenced; explicit teardown closed the DB.
        (root / "catalog.sqlite").unlink()


def test_reconfiguring_logging_releases_only_owned_handlers(tmp_path):
    """The old log can be removed while an unrelated handler remains installed."""
    root_logger = logging.getLogger()
    unrelated = logging.NullHandler()
    root_logger.addHandler(unrelated)
    try:
        first = tmp_path / "first"
        first.mkdir()
        second = tmp_path / "second"
        second.mkdir()
        setup_logging(first)
        setup_logging(second)
        (first / "logs" / "litfoundry.log").unlink()
        assert unrelated in root_logger.handlers
        shutdown_logging()
        (second / "logs" / "litfoundry.log").unlink()
        assert unrelated in root_logger.handlers
    finally:
        shutdown_logging()
        root_logger.removeHandler(unrelated)
        unrelated.close()


def test_factory_does_not_create_missing_catalogue(tmp_path):
    """App construction must not implicitly initialize or repair the data root."""
    missing = tmp_path / "missing"
    app = create_app({"LITFOUNDRY_DATA_ROOT": str(missing), "TESTING": True})
    assert app.test_client().get("/api/v1/health/live").status_code == 200
    assert not missing.exists()

    app = create_app({"LITFOUNDRY_DATA_ROOT": str(tmp_path), "TESTING": True})
    assert app.test_client().get("/api/v1/health/live").status_code == 200
    assert not (tmp_path / "catalog.sqlite").exists()


def test_factory_uses_initialized_signing_key_and_respects_rotation(tmp_path):
    """A restart keeps a session valid; rotating its persisted key invalidates it."""
    import pytest
    from flask_jwt_extended import create_access_token, decode_token
    from jwt.exceptions import InvalidSignatureError

    from litfoundry.secrets import SecretManager

    initialize_data_root(tmp_path)
    config = {"LITFOUNDRY_DATA_ROOT": str(tmp_path), "TESTING": True}
    app = create_app(config)
    with app.app_context():
        token = create_access_token(identity="test-user")
    with create_app(config).app_context():
        assert decode_token(token)["sub"] == "test-user"

    SecretManager(tmp_path / "secret_material").rotate_session_signing_key()
    with create_app(config).app_context(), pytest.raises(InvalidSignatureError):
        decode_token(token)
