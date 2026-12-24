"""
Tests for resolving an archive location into a filesystem we can read.

These tests are strictly for the archive module, and therefore don't need Django
to run.
"""
import tempfile
import zipfile
from pathlib import Path
from unittest import TestCase

from fsspec.implementations.dirfs import DirFileSystem
from fsspec.implementations.zip import ZipFileSystem

from openedx_content.applets.backup_restore import archive
from openedx_content.applets.backup_restore.errors import ArchiveNotReadableError, BackupRestoreError

PACKAGE_TOML = "[meta]\nformat_version = 1\n"


class OpenArchiveTest(TestCase):
    """Tests for opening a path as a readable filesystem."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def _make_zip(self, name: str) -> Path:
        zip_path = self.tmp_path / name
        with zipfile.ZipFile(zip_path, "w") as zipf:
            zipf.writestr("package.toml", PACKAGE_TOML)
        return zip_path

    def test_directory(self):
        contents_dir = self.tmp_path / "unzipped"
        contents_dir.mkdir()
        (contents_dir / "package.toml").write_text(PACKAGE_TOML)

        with archive.open_archive(str(contents_dir)) as fs:
            assert isinstance(fs, DirFileSystem)
            assert fs.read_text("package.toml") == PACKAGE_TOML

    def test_zip_file(self):
        with archive.open_archive(str(self._make_zip("backup.zip"))) as fs:
            assert isinstance(fs, ZipFileSystem)
            assert fs.read_text("package.toml") == PACKAGE_TOML

    def test_zip_file_under_any_name(self):
        """
        We go by what's in the file, not by what it's called.

        Callers often save an upload under a temporary name before handing it
        to us, so we can't count on a ".zip" suffix.
        """
        with archive.open_archive(str(self._make_zip("upload.tmp"))) as fs:
            assert isinstance(fs, ZipFileSystem)
            assert fs.exists("package.toml")

    def test_zip_file_is_closed_afterwards(self):
        with archive.open_archive(str(self._make_zip("backup.zip"))) as fs:
            assert fs.zip.fp is not None

        assert fs.zip.fp is None  # This is how ZipFile marks itself as closed.

    def test_nonexistent_path(self):
        missing = str(self.tmp_path / "not_here.zip")

        with self.assertRaises(ArchiveNotReadableError) as ctx:
            with archive.open_archive(missing):
                self.fail("We should not have been given a filesystem.")  # pragma: no cover
        assert ctx.exception.path == missing
        assert str(ctx.exception) == f"{missing}: Expected a directory or a zip file"

    def test_file_that_is_not_a_zip(self):
        """A file with the right name and the wrong contents is still refused."""
        not_a_zip = self.tmp_path / "backup.zip"
        not_a_zip.write_text(PACKAGE_TOML)

        with self.assertRaises(ArchiveNotReadableError) as ctx:
            with archive.open_archive(str(not_a_zip)):
                self.fail("We should not have been given a filesystem.")  # pragma: no cover
        assert ctx.exception.path == str(not_a_zip)
        # Callers that catch the base class get this too.
        assert isinstance(ctx.exception, BackupRestoreError)

    def test_corrupt_member(self):
        """
        A Zip file can open cleanly and still be unreadable further in.

        The Zip file's table of contents is at the end of the file, so damage to
        one of its members isn't noticed until we read that member. Whoever is
        reading shouldn't have to know that it's a Zip file to handle that.
        """
        contents = b"A" * 100
        zip_path = self.tmp_path / "corrupt.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zipf:
            zipf.writestr("package.toml", contents)
        # The member is stored uncompressed, so we can damage it in place. Its
        # checksum will no longer match.
        raw_bytes = zip_path.read_bytes()
        assert raw_bytes.count(contents) == 1
        zip_path.write_bytes(raw_bytes.replace(contents, b"B" * 100))

        with self.assertRaises(ArchiveNotReadableError) as ctx:
            with archive.open_archive(str(zip_path)) as fs:
                fs.read_bytes("package.toml")
        assert ctx.exception.path == str(zip_path)
        assert "corrupt" in ctx.exception.message

    def test_other_errors_pass_through(self):
        """We only translate the errors that are about the archive itself."""
        with self.assertRaises(KeyError):
            with archive.open_archive(str(self._make_zip("backup.zip"))):
                raise KeyError("Not our problem")
