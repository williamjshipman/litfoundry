"""Network filesystem detection tests."""

import sys
import tempfile
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest

from litfoundry.filesystem import (
    _network_filesystem_type,
    _parse_mount_output,
    _parse_mountinfo,
    check_network_filesystem,
)


class TestWindowsNetworkDetection:
    """Windows network filesystem detection tests."""

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_reject_unc_path(self):
        """Test that UNC paths are rejected."""
        unc_path = Path("\\\\server\\share\\data")
        with pytest.raises(ValueError, match="UNC paths"):
            check_network_filesystem(unc_path)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_reject_network_drive_mocked(self):
        """Test that network drives (DRIVE_REMOTE=4) are rejected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # Mock GetDriveTypeW to return DRIVE_REMOTE (4)
            with mock.patch("ctypes.windll.kernel32.GetDriveTypeW", return_value=4):
                with pytest.raises(ValueError, match="Network drive"):
                    check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_accept_local_drive_mocked(self):
        """Test that local drives (DRIVE_FIXED=3) are accepted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # Mock GetDriveTypeW to return DRIVE_FIXED (3)
            with mock.patch("ctypes.windll.kernel32.GetDriveTypeW", return_value=3):
                # Should not raise
                check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_accept_path_when_drive_type_unavailable(self):
        """Test that paths are accepted when GetDriveTypeW is unavailable."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # Mock to raise AttributeError (unavailable on non-Windows)
            with mock.patch("ctypes.windll.kernel32.GetDriveTypeW", side_effect=AttributeError):
                # Should not raise; allows graceful fallback
                check_network_filesystem(root)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_a_relative_name_is_not_a_drive_letter(tmp_path, monkeypatch):
    """The folder zdata has nothing to do with a network drive Z:."""
    monkeypatch.chdir(tmp_path)
    drive_types = {"Z:\\": 4}
    with mock.patch(
        "ctypes.windll.kernel32.GetDriveTypeW",
        side_effect=lambda drive: drive_types.get(drive.upper(), 3),
    ):
        check_network_filesystem(Path("zdata"))
        with pytest.raises(ValueError, match="Network drive"):
            check_network_filesystem(Path("Z:\\data"))


class TestLinuxNetworkDetection:
    """Linux network filesystem detection tests."""

    @pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
    def test_reject_nfs_mount_mocked(self):
        """Test that NFS mounts are rejected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            mountinfo_content = f"""
26 25 0:25 / /dev devtmpfs rw,nosuid,size=4096k,nr_inodes=1024,mode=755 - devtmpfs devtmpfs rw
27 25 0:26 / /dev/shm tmpfs rw,nosuid,nodev - tmpfs tmpfs rw
28 25 0:27 / /run tmpfs rw,nosuid,nodev,mode=755 - tmpfs tmpfs rw
29 25 0:28 / /run/lock tmpfs rw,nosuid,nodev,noexec,mode=1777 - tmpfs tmpfs rw
80 29 8:1 / {root.resolve()} nfs ro,relatime - nfs server:/export rw
"""
            # Mock /proc/self/mountinfo to include an NFS mount
            with mock.patch("builtins.open", mock.mock_open(read_data=mountinfo_content)):
                with pytest.raises(ValueError, match="network filesystem nfs"):
                    check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
    def test_reject_cifs_mount_mocked(self):
        """Test that CIFS (SMB) mounts are rejected."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            mountinfo_content = f"""
28 25 0:27 / /run tmpfs rw,nosuid,nodev,mode=755 - tmpfs tmpfs rw
80 29 0:50 / {root.resolve()} cifs rw,relatime - cifs //server/share rw
"""
            with mock.patch("builtins.open", mock.mock_open(read_data=mountinfo_content)):
                with pytest.raises(ValueError, match="network filesystem cifs"):
                    check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
    def test_accept_local_mount_mocked(self):
        """Test that local mounts (ext4, btrfs, etc.) are accepted."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            mountinfo_content = """
26 25 0:25 / /dev devtmpfs rw,nosuid,size=4096k,nr_inodes=1024,mode=755 - devtmpfs devtmpfs rw
27 25 0:26 / /dev/shm tmpfs rw,nosuid,nodev - tmpfs tmpfs rw
28 25 0:27 / /run tmpfs rw,nosuid,nodev,mode=755 - tmpfs tmpfs rw
29 25 8:1 / / ext4 rw,relatime,errors=remount-ro - ext4 /dev/sda1 rw
"""
            with mock.patch("builtins.open", mock.mock_open(read_data=mountinfo_content)):
                # Should not raise
                check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
    def test_accept_path_when_mountinfo_unavailable(self):
        """Test that paths are accepted when /proc/self/mountinfo is unavailable."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            with mock.patch("builtins.open", side_effect=FileNotFoundError):
                # Should not raise; allows graceful fallback
                check_network_filesystem(root)


class TestMacOSNetworkDetection:
    """macOS network filesystem detection tests."""

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
    def test_reject_nfs_mount_mocked(self):
        """Test that NFS mounts are rejected on macOS."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            mount_content = f"""server:/export on {root.resolve()} (nfs, nodev, nosuid)
/dev/disk1s1 on / (apfs, local, journaled)
"""
            with mock.patch("subprocess.run", return_value=mock.Mock(stdout=mount_content)):
                with pytest.raises(ValueError, match="network filesystem nfs"):
                    check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
    def test_reject_smbfs_mount_mocked(self):
        """Test that SMB mounts are rejected on macOS."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            mount_content = f"""//user@server/share on {root.resolve()} (smbfs, nodev, nosuid)
/dev/disk1s1 on / (apfs, local, journaled)
"""
            with mock.patch("subprocess.run", return_value=mock.Mock(stdout=mount_content)):
                with pytest.raises(ValueError, match="network filesystem smbfs"):
                    check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
    def test_accept_local_mount_mocked(self):
        """Test that local mounts (apfs, hfs+) are accepted on macOS."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            mount_content = """/dev/disk1s1 on / (apfs, local, journaled)
/dev/disk2s1 on /Volumes/Data (hfs, local, nodev)
"""
            with mock.patch("subprocess.run", return_value=mock.Mock(stdout=mount_content)):
                # Should not raise
                check_network_filesystem(root)

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
    def test_accept_path_when_mount_unavailable(self):
        """Test graceful fallback when the mount command is unavailable."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            with mock.patch("subprocess.run", side_effect=FileNotFoundError):
                # Should not raise; allows graceful fallback
                check_network_filesystem(root)


class TestNetworkDetectionIntegration:
    """Integration tests for network filesystem detection."""

    def test_valid_local_path(self):
        """Test that a valid local path passes detection."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # Should not raise
            check_network_filesystem(root)

    def test_symlinked_path(self):
        """Test that symlinked paths are checked (may pass or fail depending on target)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target)

            # Symlink to local path should pass
            check_network_filesystem(link)


LINUX_MOUNTS = r"""
21 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw
30 21 0:40 / /srv rw,relatime shared:2 - nfs4 files:/srv rw
31 30 8:2 / /srv/local rw,relatime shared:3 - xfs /dev/sdb1 rw
32 21 0:41 / /data rw,relatime shared:4 - cifs //files/data rw
33 21 0:42 / /my\040files rw,relatime shared:5 - fuse.sshfs host:/ rw
34 21 0:43 / /net rw,relatime - ext4 /dev/sdc1 rw
35 34 0:44 / /net rw,relatime - nfs files:/net rw
"""
MACOS_MOUNTS = """/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)
//user@files/Share on /Volumes/Share (smbfs, nodev, nosuid, mounted by user)
/dev/disk4s1 on /Volumes/Share on disk (apfs, local)
files:/home on /home (nfs)
"""


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/srv/litfoundry", "nfs4"),
        ("/srv", "nfs4"),
        ("/srv/local/litfoundry", None),  # a local disk mounted inside a share
        ("/srv2/litfoundry", None),  # only shares a prefix with /srv
        ("/database", None),
        ("/data/x", "cifs"),
        ("/my files/x", "fuse.sshfs"),
        ("/net/x", "nfs"),  # the later mount hides the earlier one
        ("/home/me", None),
    ],
)
def test_linux_mounts_are_matched_by_folder(path, expected):
    """The deepest mount that contains the path decides."""
    mounts = _parse_mountinfo(LINUX_MOUNTS)
    assert _network_filesystem_type(PurePosixPath(path), mounts) == expected


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/Users/me", None),
        ("/Volumes/Share/x", "smbfs"),
        ("/Volumes/Share on disk/x", None),
        ("/homework", None),
        ("/home/me", "nfs"),
    ],
)
def test_macos_mounts_are_matched_by_folder(path, expected):
    """The same rule applies to the output of mount(8)."""
    mounts = _parse_mount_output(MACOS_MOUNTS)
    assert _network_filesystem_type(PurePosixPath(path), mounts) == expected


def test_a_link_into_a_network_mount_is_rejected(tmp_path, monkeypatch):
    """The check must follow links, because the data ends up at their target."""
    root = tmp_path / "root"
    target = Path("/srv/litfoundry")
    monkeypatch.setattr("litfoundry.filesystem.sys.platform", "linux")
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: target)
    monkeypatch.setattr("builtins.open", mock.mock_open(read_data=LINUX_MOUNTS))
    with pytest.raises(ValueError, match="nfs4"):
        check_network_filesystem(root)
