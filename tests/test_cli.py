"""Tests for the CLI."""

import subprocess


class TestCLI:
    """CLI tests."""

    def test_version(self):
        """Test litfoundry --version."""
        result = subprocess.run(
            ["litfoundry", "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "1.0.0" in result.stdout
        assert result.returncode == 0

    def test_help_names_the_start_command(self):
        """The server alone runs no jobs, so help must point to supervise."""

        def help_for(*args):
            result = subprocess.run(
                ["litfoundry", *args, "--help"], capture_output=True, text=True, check=True
            )
            return " ".join(result.stdout.split())

        assert "Start LitFoundry: the web server and its workers." in help_for()
        assert "use litfoundry supervise" in help_for("serve")

    def test_help(self):
        """Test litfoundry --help."""
        result = subprocess.run(
            ["litfoundry", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "LitFoundry" in result.stdout
        assert "init" in result.stdout
        assert "serve" in result.stdout
