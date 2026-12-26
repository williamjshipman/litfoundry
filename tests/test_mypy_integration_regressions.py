"""Regression tests for integration defects exposed by mypy."""

import ssl
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import request
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from waitress.proxy_headers import proxy_headers_middleware

from litfoundry.api.serialization import LitFoundryJSONEncoder
from litfoundry.app import create_app
from litfoundry.directory.client import (
    DirectoryClient,
    DirectoryConnectionError,
    DirectoryEntryNotFoundError,
    DirectorySearchError,
)
from litfoundry.directory.revalidation import run_ad_revalidation
from litfoundry.project_migrations import get_latest_project_schema_version
from litfoundry.schema_gates import (
    ProjectUnavailableError,
    SchemaMismatchError,
    check_archived_state,
    check_project_schema_before_access,
)
from litfoundry.server import start_server


def test_flask_json_provider_normalizes_utc():
    """Use Flask's actual JSON provider and preserve the legacy encoder convention."""
    app = create_app({"TESTING": True, "DATA_ROOT": None})
    dt = datetime(2026, 12, 23, 20, 0, tzinfo=timezone(timedelta(hours=2)))
    assert app.json.loads(app.json.dumps({"when": dt}))["when"] == "2026-12-23T18:00:00Z"
    assert LitFoundryJSONEncoder().default(dt) == "2026-12-23T18:00:00Z"


def test_schema_error_responses():
    """Build real Werkzeug responses with the intended status and JSON envelope."""
    response = SchemaMismatchError("Migrate the catalogue").get_response()
    assert response.status_code == 503
    assert response.get_json()["detail"] == "SCHEMA_VERSION_MISMATCH"
    response = ProjectUnavailableError("PROJECT_ARCHIVED").get_response()
    assert response.status_code == 409
    assert response.get_json() == {"detail": "PROJECT_ARCHIVED", "error": "PROJECT_ARCHIVED"}


def test_project_schema_gate_uses_project_version_and_catalogue_columns(tmp_path):
    """Accept current project schema and reject writes to an archived project."""
    engine = create_engine("sqlite:///:memory:")
    version = get_latest_project_schema_version()
    (tmp_path / "projects" / "project-1").mkdir(parents=True)
    with Session(engine) as session:
        session.execute(
            text(
                "CREATE TABLE project_directory (id TEXT, owner_user_id TEXT, "
                "state_code TEXT, project_schema_version INTEGER)"
            )
        )
        session.execute(
            text("INSERT INTO project_directory VALUES ('project-1', 'owner', 'ready', :version)"),
            {"version": version},
        )
        result = check_project_schema_before_access(session, "project-1", tmp_path)
        assert result["owner_id"] == "owner"
        assert result["schema_version"] == version
        session.execute(text("UPDATE project_directory SET state_code = 'archived'"))
        with pytest.raises(ProjectUnavailableError):
            check_archived_state(session, "project-1")
    engine.dispose()


def test_ldap_client_keeps_cert_validation_and_uses_pool_strategy():
    """Keep certificate verification enabled and use the installed ldap3 signature."""
    with (
        patch("litfoundry.directory.client.Server"),
        patch("litfoundry.directory.client.ServerPool", autospec=True),
        patch("litfoundry.directory.client.Tls") as tls,
    ):
        DirectoryClient(["example.invalid"], "dc=example", "ldaps", ca_bundle_pem="fake PEM")
        assert tls.call_args.kwargs["validate"] == ssl.CERT_REQUIRED
        assert tls.call_args.kwargs["ca_certs_data"] == "fake PEM"


@pytest.mark.parametrize(
    "ldap_status,expected", [(0, DirectoryEntryNotFoundError), (51, DirectorySearchError)]
)
def test_directory_distinguishes_empty_search_and_failure(ldap_status, expected):
    """Treat LDAP error status as failure, not evidence that an account disappeared."""
    with (
        patch("litfoundry.directory.client.Server"),
        patch("litfoundry.directory.client.ServerPool"),
        patch("litfoundry.directory.client.Tls"),
        patch("litfoundry.directory.client.Connection") as connection,
    ):
        client = DirectoryClient(["example.invalid"], "dc=example", "ldaps")
        conn = connection.return_value
        conn.bind.return_value = True
        conn.search.return_value = False
        conn.entries = []
        conn.result = {"result": ldap_status}
        with pytest.raises(expected) as captured:
            client.connect_and_search("fake DN", "fake password", "(objectClass=*)")
        assert type(captured.value) is expected
        conn.unbind.assert_called_once()


@pytest.mark.parametrize(
    "entry,error,revoked,errors",
    [
        ({"attributes": {"objectSid": "S-1-5-21-7", "userAccountControl": 0}}, None, 0, 0),
        ({"attributes": {"objectSid": "S-1-5-21-8", "userAccountControl": 0}}, None, 1, 0),
        ({"attributes": {"objectSid": "S-1-5-21-7", "userAccountControl": 2}}, None, 1, 0),
        (
            {"attributes": {"objectSid": "S-1-5-21-7", "msDS-User-Account-Control-Computed": 16}},
            None,
            1,
            0,
        ),
        (None, DirectoryEntryNotFoundError("No entries"), 1, 0),
        (None, DirectoryConnectionError("Simulated network outage"), 0, 1),
        ({"attributes": {}}, None, 0, 1),
    ],
)
def test_ad_revalidation_preserves_security_on_search_results(entry, error, revoked, errors):
    """Revoke only on verified conditions and do not mark an outage as a successful check."""
    config = SimpleNamespace(
        enabled=True,
        service_account_username="fake DN",
        service_account_password_encrypted="fake ciphertext",
        domain_controllers_json='["example.invalid"]',
        base_dn="dc=example",
        tls_mode="ldaps",
        ca_bundle_pem_encrypted="fake CA ciphertext",
        connection_timeout_seconds=30,
        read_timeout_seconds=30,
        last_directory_success_at=None,
    )
    user = SimpleNamespace(id="u", session_version=5)
    binding = SimpleNamespace(
        samaccountname_normalized="person", upn_normalized=None, sid="S-1-5-21-7"
    )
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = config
    session.query.return_value.join.return_value.filter.return_value.all.return_value = [
        (user, binding)
    ]
    with (
        patch("litfoundry.directory.revalidation.DirectoryClient") as client,
        patch(
            "litfoundry.directory.revalidation.decrypt_secret",
            side_effect=["test password", "test CA certificate"],
        ),
    ):
        search = client.return_value.connect_and_search
        search.return_value = entry
        search.side_effect = error
        result = run_ad_revalidation(session)
        assert result["total_users"] == 1
        assert result["revoked_count"] == revoked
        assert len(result["errors"]) == errors
        assert user.session_version == 5 + revoked
        assert (config.last_directory_success_at is None) == bool(errors)
        assert client.call_args.kwargs["ca_bundle_pem"] == "test CA certificate"
        search.assert_called_once_with(
            service_account_dn="fake DN",
            service_account_password="test password",
            search_filter="(sAMAccountName=person)",
        )


@pytest.mark.parametrize("proxy_list,clear", [("", True), ("127.0.0.1,10.0.0.1", False)])
def test_waitress_configuration_defers_proxy_trust_to_application(
    tmp_path, monkeypatch, proxy_list, clear
):
    """Pass valid Waitress options without trusting all proxy addresses."""
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    from litfoundry.initialization import initialize_data_root

    initialize_data_root(tmp_path)
    config = SimpleNamespace(to_dict=lambda: {"LITFOUNDRY_TRUSTED_PROXIES": proxy_list})
    with (
        patch("litfoundry.server.Config.validate_data_root"),
        patch("litfoundry.server.Config.load_from_env", return_value=config),
        patch("litfoundry.server.setup_logging"),
        patch("litfoundry.server.create_app"),
        patch("waitress.serve", autospec=True) as serve,
    ):
        start_server(tmp_path)
        assert serve.call_args.kwargs["clear_untrusted_proxy_headers"] is clear
        assert "trusted_proxy" not in serve.call_args.kwargs
        assert serve.call_args.kwargs["host"] == "127.0.0.1"


def test_waitress_and_flask_reject_spoofed_proxy_identity():
    """Run the Waitress header middleware and real Flask allowlist without network I/O."""
    app = create_app({"TESTING": True, "LITFOUNDRY_TRUSTED_PROXIES": "10.0.0.1"})
    app.add_url_rule("/test-peer", view_func=lambda: {"peer": request.remote_addr})
    app.wsgi_app = proxy_headers_middleware(app.wsgi_app, clear_untrusted=False)
    with app.test_client() as client:
        blocked = client.get(
            "/test-peer",
            headers={"X-Forwarded-For": "10.0.0.1"},
            environ_base={"REMOTE_ADDR": "10.0.0.2"},
        )
        assert blocked.status_code == 403
        allowed = client.get(
            "/test-peer",
            headers={"X-Forwarded-For": "203.0.113.4"},
            environ_base={"REMOTE_ADDR": "10.0.0.1"},
        )
        assert allowed.status_code == 200
        assert allowed.get_json()["peer"] == "203.0.113.4"
