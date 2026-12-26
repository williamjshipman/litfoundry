"""Real initialized catalogue schema gates and diagnostics."""

import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from litfoundry.cli import main
from litfoundry.initialization import initialize_data_root
from litfoundry.schema_gates import SchemaMismatchError
from litfoundry.server import start_server
from litfoundry.status import get_expected_catalogue_schema_version


@pytest.mark.parametrize("case", ["missing", "older", "newer"])
def test_server_and_worker_reject_incompatible_catalogue(tmp_path, case):
    """Gate both actual startup paths before creating applications or workers."""
    path = tmp_path / "catalog.sqlite"
    if case != "missing":
        initialize_data_root(tmp_path)
        expected = get_expected_catalogue_schema_version()
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(
                "UPDATE alembic_version SET version_num = ?",
                (f"{expected - 1 if case == 'older' else expected + 1:03d}_synthetic",),
            )
            conn.commit()
    with patch("litfoundry.server.create_app") as app, patch("waitress.serve") as serve:
        with pytest.raises(
            SchemaMismatchError,
            match="litfoundry init" if case == "missing" else "litfoundry migrate",
        ):
            start_server(tmp_path)
        app.assert_not_called()
        serve.assert_not_called()
    with patch("litfoundry.jobs.worker.Worker") as worker:
        result = CliRunner().invoke(main, ["worker", "--data-root", str(tmp_path)])
        assert result.exit_code != 0
        assert ("litfoundry init" if case == "missing" else "litfoundry migrate") in result.output
        worker.assert_not_called()
    assert path.exists() == (case != "missing")


def test_current_catalogue_allows_worker(tmp_path):
    """A current schema permits worker startup."""
    initialize_data_root(tmp_path)
    with patch("litfoundry.jobs.worker.Worker") as worker:
        result = CliRunner().invoke(main, ["worker", "--data-root", str(tmp_path)])
        assert result.exit_code == 0, result.output
        worker.return_value.run.assert_called_once()


def test_migration_result_visible_in_admin_readiness(app, admin_user_local, client):
    """CLI migration records result metadata visible to authorized diagnostics."""
    result = CliRunner().invoke(main, ["migrate", "--data-root", str(app.config["DATA_ROOT"])])
    assert result.exit_code == 0, result.output
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 200, response.json
    assert response.json["migrations"]["last_run"]["status"] == "success"
    assert response.json["migrations"]["last_run"]["failed_projects"] == []
