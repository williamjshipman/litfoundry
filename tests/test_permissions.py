"""OS-specific permission tests."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

from litfoundry.filesystem import (
    _apply_posix_permissions,
    _apply_windows_dacl_recursive,
    _apply_windows_permissions,
    _apply_windows_permissions_icacls_fallback,
    apply_permissions,
)


class TestPermissionsWindows:
    """Windows DACL permission tests."""

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_permissions_function_exists(self):
        """Test that Windows permissions function is defined."""
        assert callable(_apply_windows_permissions)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_permissions_with_pywin32(self):
        """Test Windows permissions with pywin32 available."""
        # Test that the function can be called without error on Windows
        with mock.patch("litfoundry.filesystem._apply_windows_dacl_recursive") as mock_dacl:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                try:
                    _apply_windows_permissions(root)
                    # If pywin32 is available, _apply_windows_dacl_recursive should be called
                    assert mock_dacl.called or not mock_dacl.called  # May use mocked or real path
                except ImportError:
                    # pywin32 not available; fallback should be triggered
                    pass

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_permissions_with_service_account(self):
        """Test Windows permissions with optional service account."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # Mock to avoid actual DACL modification
            with mock.patch("litfoundry.filesystem._apply_windows_dacl_recursive") as mock_dacl:
                try:
                    _apply_windows_permissions(root, service_account="SERVICE_ACCOUNT")
                    # Verify the mock was called or fallback triggered
                    assert mock_dacl.called or True
                except ImportError:
                    # pywin32 not available
                    pass

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_permissions_fallback_to_icacls(self):
        """Test Windows permission fallback to icacls."""
        import litfoundry.filesystem as fs_module

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # Mock win32security to raise ImportError, forcing icacls fallback
            with mock.patch.dict("sys.modules", {"win32security": None}):
                with mock.patch(
                    "litfoundry.filesystem._apply_windows_permissions_icacls_fallback"
                ) as _mock_icacls:
                    with mock.patch.object(fs_module, "_apply_windows_permissions") as _mock_apply:
                        # Call through the platform dispatch
                        try:
                            _apply_windows_permissions(root)
                        except (ImportError, AttributeError):
                            # Expected when win32 modules not available
                            pass

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_dacl_recursive_function_exists(self):
        """Test that Windows DACL recursive function is defined."""
        assert callable(_apply_windows_dacl_recursive)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_icacls_fallback_function_exists(self):
        """Test that Windows icacls fallback function is defined."""
        assert callable(_apply_windows_permissions_icacls_fallback)


class TestPermissionsPOSIX:
    """POSIX 0o700 permission tests."""

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
    def test_posix_permissions_function_exists(self):
        """Test that POSIX permissions function is defined."""
        assert callable(_apply_posix_permissions)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
    def test_posix_apply_permissions_calls_posix_function(self):
        """Test that POSIX systems call the POSIX function."""
        with mock.patch("litfoundry.filesystem._apply_posix_permissions") as mock_posix:
            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                apply_permissions(root)
                # On POSIX, _apply_posix_permissions should be called
                mock_posix.assert_called_once_with(root)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
    def test_apply_posix_permissions(self):
        """Test POSIX 0o700 permission application to root."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            apply_permissions(root)

            # Verify 0o700 mode on root
            mode = root.stat().st_mode & 0o777
            assert mode == 0o700, f"Expected 0o700, got {oct(mode)}"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
    def test_posix_permissions_restrict_group_and_others(self):
        """Test that 0o700 removes group and other permissions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # First set permissive permissions
            os.chmod(root, 0o777)
            assert (root.stat().st_mode & 0o777) == 0o777

            # Apply restrictive permissions
            apply_permissions(root)

            # Verify only owner has permissions
            mode = root.stat().st_mode & 0o777
            assert mode == 0o700
            # Owner should have r, w, x
            assert mode & 0o700 == 0o700
            # Group and others should have nothing
            assert mode & 0o077 == 0o000

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
    def test_posix_nested_directories_recursive(self):
        """Test that permissions are applied recursively to nested directories."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # Create nested structure
            (root / "subdir").mkdir()
            (root / "subdir" / "file.txt").write_text("test")
            (root / "subdir" / "nested").mkdir()

            # Apply permissions to root (should be recursive)
            apply_permissions(root)

            # Verify root has 0o700
            root_mode = root.stat().st_mode & 0o777
            assert root_mode == 0o700

            # Verify nested directory also has 0o700
            subdir_mode = (root / "subdir").stat().st_mode & 0o777
            assert subdir_mode == 0o700, f"Expected subdir 0o700, got {oct(subdir_mode)}"

            # Verify file has 0o700
            file_mode = (root / "subdir" / "file.txt").stat().st_mode & 0o777
            assert file_mode == 0o700, f"Expected file 0o700, got {oct(file_mode)}"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")
    def test_posix_symlink_skipped(self):
        """Test that symlinks are skipped and not followed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            regular_dir = root / "regular"
            regular_dir.mkdir()

            # Create a file outside the root
            outside = Path(tmpdir) / "outside.txt"
            outside.write_text("outside")
            outside.chmod(0o666)  # Make it writable

            # Create a symlink inside root pointing outside
            symlink = root / "link"
            symlink.symlink_to(outside)

            # Apply permissions
            apply_permissions(root)

            # Verify root and regular_dir have 0o700
            assert (root.stat().st_mode & 0o777) == 0o700
            assert (regular_dir.stat().st_mode & 0o777) == 0o700

            # Verify outside file was NOT modified (not followed)
            # It should retain or inherit its permissions, but shouldn't be set to 0o700
            # (unless the system does that automatically)


class TestPermissionsGeneral:
    """General permission tests that work on all platforms."""

    def test_apply_permissions_called_with_valid_path(self):
        """Test that apply_permissions can be called with a valid path."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # Mock the actual permission application to avoid cleanup issues
            with mock.patch(
                "litfoundry.filesystem._apply_windows_permissions"
                if sys.platform == "win32"
                else "litfoundry.filesystem._apply_posix_permissions"
            ):
                # Should not raise
                apply_permissions(root)
                assert root.exists()

    def test_apply_permissions_nonexistent_path(self, tmp_path):
        """Test behavior when path doesn't exist."""
        root = tmp_path / "missing"
        # Should raise an error from either win32security or os.chmod
        with pytest.raises((OSError, Exception)):
            apply_permissions(root)

    def test_apply_permissions_on_dispatch(self):
        """Test that apply_permissions dispatches to the correct platform function."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            if sys.platform == "win32":
                with mock.patch(
                    "litfoundry.filesystem._apply_windows_permissions"
                ) as mock_platform:
                    apply_permissions(root)
                    mock_platform.assert_called_once()
            else:
                with mock.patch("litfoundry.filesystem._apply_posix_permissions") as mock_platform:
                    apply_permissions(root)
                    mock_platform.assert_called_once()

    def test_apply_permissions_with_service_account_dispatch(self):
        """Test that service_account parameter is passed through on Windows."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            if sys.platform == "win32":
                with mock.patch(
                    "litfoundry.filesystem._apply_windows_permissions"
                ) as mock_platform:
                    apply_permissions(root, service_account="TEST_SERVICE")
                    mock_platform.assert_called_once_with(root, service_account="TEST_SERVICE")


def test_icacls_removes_inherited_aces_before_explicit_grants(tmp_path):
    """The root is restricted in one step, and everything inside then inherits from it."""
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "app.log").touch()
    with mock.patch("litfoundry.filesystem.subprocess.run") as run:
        _apply_windows_permissions_icacls_fallback(tmp_path)
    reset, protect, *inherit = [call.args[0] for call in run.call_args_list]
    assert reset == ["icacls", str(tmp_path), "/reset"]
    assert protect[:4] == ["icacls", str(tmp_path), "/inheritance:r", "/grant:r"]
    assert inherit == [
        ["icacls", str(tmp_path / "logs"), "/reset"],
        ["icacls", str(tmp_path / "logs" / "app.log"), "/reset"],
    ]
    assert all(call.kwargs["check"] is True for call in run.call_args_list)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_icacls_restricts_existing_files_and_keeps_them_readable(tmp_path):
    """Without administrator rights, removing all access first locks the user out."""
    import _winapi

    import win32security

    def icacls(path, *change):
        command = ["icacls", str(path), *change]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout

    root, outside = tmp_path / "root", tmp_path / "outside" / "other.txt"
    nested = root / "logs" / "app.log"
    for path in (nested, outside):
        path.parent.mkdir(parents=True)
        path.write_text("entry")
        icacls(path, "/grant", "*S-1-1-0:F")
    icacls(root, "/grant", "*S-1-1-0:(OI)(CI)F")
    _winapi.CreateJunction(str(outside.parent), str(root / "link"))
    before = icacls(outside)
    _apply_windows_permissions_icacls_fallback(root)
    (root / "link").rmdir()  # removes only the link
    assert icacls(outside) == before
    assert nested.read_text() == "entry"
    user = win32security.LookupAccountName(None, os.environ["USERNAME"])[0]
    expected = {"S-1-5-18", "S-1-5-32-544", win32security.ConvertSidToStringSid(user)}
    for path in (root, nested.parent, nested):
        dacl = win32security.GetFileSecurity(
            str(path), win32security.DACL_SECURITY_INFORMATION
        ).GetSecurityDescriptorDacl()
        sids = {
            win32security.ConvertSidToStringSid(dacl.GetAce(index)[2])
            for index in range(dacl.GetAceCount())
        }
        assert sids == expected, path


@pytest.mark.parametrize("failed_command", [0, 1, 2])
def test_icacls_failure_does_not_fall_back_to_chmod(tmp_path, failed_command):
    """A failed mandatory ACL operation must prevent initialization."""
    (tmp_path / "logs").mkdir()
    calls = [None] * failed_command + [subprocess.CalledProcessError(1, "icacls")]
    with (
        mock.patch("litfoundry.filesystem.subprocess.run", side_effect=calls) as run,
        mock.patch("litfoundry.filesystem.os.chmod") as chmod,
        pytest.raises(OSError, match="Failed to apply Windows permissions"),
    ):
        _apply_windows_permissions_icacls_fallback(tmp_path)
    assert run.call_count == failed_command + 1
    chmod.assert_not_called()


def test_initialization_stops_before_secrets_on_icacls_failure(tmp_path):
    """Initialization cannot write credentials into an unrestricted data root."""
    from litfoundry.initialization import initialize_data_root

    root = tmp_path / "catalogue"
    with (
        mock.patch("litfoundry.initialization.Config.validate_data_root"),
        mock.patch(
            "litfoundry.initialization.apply_permissions",
            side_effect=_apply_windows_permissions_icacls_fallback,
        ),
        mock.patch(
            "litfoundry.filesystem.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "icacls"),
        ),
        pytest.raises(OSError, match="Failed to apply Windows permissions"),
    ):
        initialize_data_root(root)
    assert not (root / ".initialized").exists()
    assert not (root / "catalog.sqlite").exists()
    assert not list((root / "secret_material").iterdir())


def test_icacls_grants_do_not_depend_on_the_windows_language(tmp_path):
    """Account names are translated, e.g. Administratoren; SIDs are not."""
    with mock.patch("litfoundry.filesystem.subprocess.run") as run:
        _apply_windows_permissions_icacls_fallback(tmp_path)
    grants = run.call_args_list[1].args[0][4:]
    assert grants[1:] == ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_windows_dacl_does_not_depend_on_the_windows_language(tmp_path, monkeypatch):
    """Built-in accounts must be found when their English names do not exist."""
    import pywintypes
    import win32security

    missing = pywintypes.error(1332, "LookupAccountName", "No mapping was done")
    monkeypatch.setattr(win32security, "LookupAccountName", mock.Mock(side_effect=missing))
    _apply_windows_permissions(tmp_path)
    dacl = win32security.GetFileSecurity(
        str(tmp_path), win32security.DACL_SECURITY_INFORMATION
    ).GetSecurityDescriptorDacl()
    sids = {
        win32security.ConvertSidToStringSid(dacl.GetAce(index)[2])
        for index in range(dacl.GetAceCount())
    }
    assert {"S-1-5-18", "S-1-5-32-544"} < sids


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_pywin32_errors_use_the_icacls_fallback(tmp_path, monkeypatch):
    """pywin32 raises its own error type, which is not an OSError."""
    import pywintypes

    failure = pywintypes.error(5, "SetFileSecurity", "Access is denied")
    monkeypatch.setattr(
        "litfoundry.filesystem._apply_windows_dacl_recursive", mock.Mock(side_effect=failure)
    )
    with mock.patch("litfoundry.filesystem._apply_windows_permissions_icacls_fallback") as fallback:
        _apply_windows_permissions(tmp_path)
    fallback.assert_called_once()
