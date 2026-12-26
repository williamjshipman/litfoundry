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

    # Verify the documented code-to-status mapping, not merely code names.
    import ast
    import re

    documented = {
        code: int(status)
        for code, status in re.findall(r"^-?\s*- `([A-Z_]+)` \((\d+)\):", openapi_text, re.M)
    }
    for code, status in ERROR_CODES.items():
        assert documented.get(code) == status, f"Wrong or absent documented status for {code}"

    # A new literal ApiError call must not silently bypass the registry.
    source_root = openapi_path.parent.parent / "src" / "litfoundry"
    for path in source_root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id != "ApiError":
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            code_node = node.args[0] if node.args else keywords.get("code")
            status_node = node.args[1] if len(node.args) > 1 else keywords.get("status")
            if isinstance(code_node, ast.Constant) and isinstance(status_node, ast.Constant):
                assert ERROR_CODES.get(code_node.value) == status_node.value, (
                    f"Unregistered error mapping at {path}:{node.lineno}"
                )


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
