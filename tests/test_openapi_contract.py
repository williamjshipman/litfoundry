"""Test that OpenAPI document matches registered routes."""

import yaml


def test_openapi_document_contract():
    """Test that all registered API routes are documented in OpenAPI."""
    import tempfile
    from pathlib import Path

    from litfoundry.app import create_app

    with tempfile.TemporaryDirectory() as tmpdir:
        from litfoundry.initialization import initialize_data_root

        root = Path(tmpdir)
        initialize_data_root(root)

        config = {
            "LITFOUNDRY_DATA_ROOT": str(root),
            "TESTING": True,
        }
        app = create_app(config)

        # Load OpenAPI document
        openapi_path = Path(__file__).parent.parent / "docs" / "api.openapi.yaml"
        with open(openapi_path) as f:
            openapi = yaml.safe_load(f)

        # Compare every actual API path and method, excluding Flask's automatic
        # HEAD/OPTIONS and the non-API SPA/static routes.
        import re

        http_methods = {"get", "post", "put", "patch", "delete"}
        documented = {
            (path, method)
            for path, operations in openapi["paths"].items()
            for method in operations
            if method in http_methods
        }
        registered = {
            (
                re.sub(r"<(?:[^>:]+:)?([^>]+)>", r"{\1}", rule.rule.removeprefix("/api/v1")),
                method.lower(),
            )
            for rule in app.url_map.iter_rules()
            if rule.rule.startswith("/api/v1/")
            for method in rule.methods
            if method.lower() in http_methods
        }
        assert registered == documented, (
            f"Undocumented: {registered - documented}; stale: {documented - registered}"
        )


def test_error_codes_documented():
    """Test that all error codes used in code are documented in OpenAPI."""
    from pathlib import Path

    import yaml

    from litfoundry.api.errors import ERROR_CODES

    # Load OpenAPI
    openapi_path = Path(__file__).parent.parent / "docs" / "api.openapi.yaml"
    with open(openapi_path) as f:
        _openapi_doc = yaml.safe_load(f)

    # Extract documented error codes from the error code list in description
    openapi_text = openapi_path.read_text()

    # Verify all error codes are mentioned in the OpenAPI description
    for code in ERROR_CODES.keys():
        assert f"`{code}`" in openapi_text, f"Error code {code} not documented in OpenAPI"


def test_openapi_is_valid_yaml():
    """Test that the OpenAPI document is valid YAML."""
    from pathlib import Path

    import yaml

    openapi_path = Path(__file__).parent.parent / "docs" / "api.openapi.yaml"
    with open(openapi_path) as f:
        doc = yaml.safe_load(f)

    # Must have required fields
    assert "openapi" in doc
    assert "info" in doc
    assert "paths" in doc
