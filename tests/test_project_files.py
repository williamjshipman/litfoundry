"""Tests for project file management."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
from uuid import uuid4

import pytest

from litfoundry.project_files import StagedProvisioning, WriteOnceFileHelper


class TestWriteOnceFileHelper:
    """Tests for write-once file semantics."""

    def test_write_bytes(self, tmp_path):
        """Test writing bytes to a file."""
        target = tmp_path / "test.txt"
        data = b"Hello, World!"

        WriteOnceFileHelper.write_bytes(target, data)

        assert target.exists()
        assert target.read_bytes() == data

    def test_write_text(self, tmp_path):
        """Test writing text to a file."""
        target = tmp_path / "test.txt"
        text = "Hello, World!"

        WriteOnceFileHelper.write_text(target, text)

        assert target.exists()
        assert target.read_text() == text

    def test_write_bytes_creates_parent_dirs(self, tmp_path):
        """Test that write creates parent directories."""
        target = tmp_path / "deep" / "nested" / "path" / "file.txt"
        data = b"content"

        WriteOnceFileHelper.write_bytes(target, data)

        assert target.exists()
        assert target.read_bytes() == data

    def test_write_bytes_no_temp_file_on_success(self, tmp_path):
        """Test that no .tmp file is left on successful write."""
        target = tmp_path / "test.txt"
        data = b"content"

        WriteOnceFileHelper.write_bytes(target, data)

        # Check no .tmp files exist
        tmp_files = list(tmp_path.glob("**/.tmp-*"))
        assert len(tmp_files) == 0

    def test_write_file_from_stream(self, tmp_path):
        """Test writing from a stream."""
        source_data = b"Test data from stream"
        source_file = tmp_path / "source.txt"
        source_file.write_bytes(source_data)

        target = tmp_path / "target.txt"

        with open(source_file, "rb") as stream:
            bytes_written = WriteOnceFileHelper.write_file_from_stream(target, stream)

        assert bytes_written == len(source_data)
        assert target.read_bytes() == source_data

    @pytest.mark.parametrize("mode", ["bytes", "text", "stream"])
    @pytest.mark.parametrize("project_temp", [False, True])
    def test_duplicate_write_preserves_original_and_removes_temp(
        self, tmp_path, mode, project_temp
    ):
        """A second write cannot modify the persistent artifact."""
        project = tmp_path if project_temp else None
        target = tmp_path / "artifacts" / "output.txt"
        WriteOnceFileHelper.write_bytes(target, b"original", project)
        with pytest.raises(FileExistsError):
            if mode == "bytes":
                WriteOnceFileHelper.write_bytes(target, b"replacement", project)
            elif mode == "text":
                WriteOnceFileHelper.write_text(target, "replacement", project_path=project)
            else:
                WriteOnceFileHelper.write_file_from_stream(target, BytesIO(b"replacement"), project)
        assert target.read_bytes() == b"original"
        assert not list(tmp_path.rglob(".tmp-*"))

    @pytest.mark.parametrize("mode", ["bytes", "stream"])
    def test_simultaneous_duplicate_publish_one_winner(self, tmp_path, mode, monkeypatch):
        """Both concurrent writers reach publication; exactly one succeeds."""
        target = tmp_path / "artifacts" / "output.bin"
        rendezvous = Barrier(2)
        publish = WriteOnceFileHelper._publish

        def simultaneous(temp_path, target_path):
            rendezvous.wait(timeout=10)
            publish(temp_path, target_path)

        monkeypatch.setattr(WriteOnceFileHelper, "_publish", staticmethod(simultaneous))

        def write(data):
            try:
                if mode == "bytes":
                    WriteOnceFileHelper.write_bytes(target, data, tmp_path)
                else:
                    WriteOnceFileHelper.write_file_from_stream(target, BytesIO(data), tmp_path)
                return data
            except FileExistsError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, (b"a" * 32768, b"b" * 32768)))
        assert results.count(None) == 1
        assert target.read_bytes() == next(result for result in results if result is not None)
        assert not list(tmp_path.rglob(".tmp-*"))

    def test_interrupted_stream_does_not_publish_partial_file(self, tmp_path):
        """Failure after receiving a chunk does not leave a partial final file."""

        class InterruptedStream(BytesIO):
            def read(self, size=-1):
                if self.tell():
                    raise OSError("stream interrupted")
                return super().read(size)

        target = tmp_path / "nested" / "output.bin"
        with pytest.raises(IOError, match="stream interrupted"):
            WriteOnceFileHelper.write_file_from_stream(target, InterruptedStream(b"partial"))
        assert not target.exists()
        assert not list(tmp_path.rglob(".tmp-*"))


class TestStagedProvisioning:
    """Tests for staged project provisioning."""

    def test_create_staging_folder(self, tmp_path):
        """Test creating a staging folder."""
        project_id = str(uuid4())
        staging_path = StagedProvisioning.create_staging_folder(tmp_path, project_id)

        assert staging_path.exists()
        assert staging_path.name == f".staging-{project_id}"
        assert staging_path.parent == tmp_path / "projects"

    def test_create_staging_folder_already_exists(self, tmp_path):
        """Test error when staging folder already exists."""
        project_id = str(uuid4())

        # Create first staging folder
        StagedProvisioning.create_staging_folder(tmp_path, project_id)

        # Try to create again - should fail
        with pytest.raises(IOError):
            StagedProvisioning.create_staging_folder(tmp_path, project_id)

    def test_commit_staging_folder(self, tmp_path):
        """Test committing a staging folder."""
        project_id = str(uuid4())

        # Create staging folder
        staging_path = StagedProvisioning.create_staging_folder(tmp_path, project_id)

        # Create a test file in staging
        (staging_path / "test.txt").write_text("test")

        # Commit
        final_path = StagedProvisioning.commit_staging_folder(tmp_path, project_id)

        assert final_path.exists()
        assert final_path.name == project_id
        assert (final_path / "test.txt").exists()
        assert not staging_path.exists()

    def test_staging_rename_retries_transient_windows_access_denial(self, tmp_path, monkeypatch):
        """A transient sharing violation does not roll back a valid project."""
        from litfoundry import project_files

        project_id = str(uuid4())
        staging = StagedProvisioning.create_staging_folder(tmp_path, project_id)
        (staging / "test.txt").write_text("preserved")
        original_replace = project_files.os.replace
        calls = []

        def replace(src, dst):
            calls.append(src)
            if len(calls) == 1:
                denied = PermissionError("temporary Windows access denial")
                denied.winerror = 5
                raise denied
            original_replace(src, dst)

        monkeypatch.setattr(project_files.os, "replace", replace)
        monkeypatch.setattr(project_files.time, "sleep", lambda _: None)
        final = StagedProvisioning.commit_staging_folder(tmp_path, project_id)
        assert len(calls) == 2
        assert (final / "test.txt").read_text() == "preserved"
        assert not staging.exists()

    def test_staging_rename_denial_is_bounded_and_preserves_staging(self, tmp_path, monkeypatch):
        """Permanent access denial still fails without moving or deleting staging."""
        from litfoundry import project_files

        project_id = str(uuid4())
        staging = StagedProvisioning.create_staging_folder(tmp_path, project_id)
        calls = []

        def replace(src, dst):
            calls.append(src)
            denied = PermissionError("persistent Windows access denial")
            denied.winerror = 5
            raise denied

        monkeypatch.setattr(project_files.os, "replace", replace)
        monkeypatch.setattr(project_files.time, "sleep", lambda _: None)
        with pytest.raises(OSError, match="Failed to rename staging folder"):
            StagedProvisioning.commit_staging_folder(tmp_path, project_id)
        assert len(calls) == 5
        assert staging.is_dir()
        assert not (staging.parent / project_id).exists()

    def test_cleanup_staging_folder(self, tmp_path):
        """Test cleaning up a staging folder on failure."""
        project_id = str(uuid4())

        # Create staging folder
        staging_path = StagedProvisioning.create_staging_folder(tmp_path, project_id)

        # Cleanup
        StagedProvisioning.cleanup_staging_folder(tmp_path, project_id)

        assert not staging_path.exists()

    def test_cleanup_nonexistent_staging_folder(self, tmp_path):
        """Test that cleanup doesn't fail on nonexistent folder."""
        project_id = str(uuid4())

        # Should not raise
        StagedProvisioning.cleanup_staging_folder(tmp_path, project_id)

    def test_create_project_subdirectories(self, tmp_path):
        """Test creating project subdirectories."""
        project_path = tmp_path / "test_project"
        project_path.mkdir()

        StagedProvisioning.create_project_subdirectories(project_path)

        # Check all subdirectories exist
        expected_dirs = [
            "sources",
            "imports",
            "attachments",
            "figures",
            "reports",
            "exports",
            "temp",
        ]
        for subdir in expected_dirs:
            assert (project_path / subdir).exists()
