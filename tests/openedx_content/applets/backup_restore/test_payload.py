"""
IMPORTANT: If you are adding new fields/behaviors, they should take the form of
*new* tests on new test data files, and not modifications to existing ones.
Please be very cautious about whether you are breaking backwards compatibility.

This module tests our ability to extract data from the backup archive TOML files
and resources. Most of these test methods examine individual files.
PayloadExtractor takes the filesystem once, at construction, and its methods
take a path, so it should be possible to do simple test calls on TOML files and
dirs without having to mock anything.

These tests are strictly for the payload module, and therefore don't need a
database to run.
"""

import io
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase

from fsspec.implementations.dirfs import DirFileSystem
from fsspec.implementations.zip import ZipFileSystem

from openedx_content.applets.backup_restore import payload
from openedx_content.applets.backup_restore.errors import (
    FieldsNotInTable,
    InvalidTOMLError,
    MissingFileError,
    TableNotFoundError,
    UnsupportedFormatError,
)

TEST_DATA_ROOT = Path(__file__).parent / "payload_test_data"


def dir_fs_with(tmp_path, layout: dict) -> DirFileSystem:
    """
    Build a throwaway directory tree and return a filesystem over it.

    ``layout`` maps relative paths to file contents, as either text or bytes.
    """
    for rel_path, contents in layout.items():
        target = Path(tmp_path) / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, bytes):
            target.write_bytes(contents)
        else:
            target.write_text(contents)
    return DirFileSystem(tmp_path)


def zip_fs_with(names) -> ZipFileSystem:
    """Build an in-memory zip containing ``names``, and return a filesystem over it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zipf:
        for name in names:
            zipf.writestr(name, "[meta]\nformat_version = 1\n")
    buffer.seek(0)
    return ZipFileSystem(fo=buffer, mode="r")


class TempDirTestCase(TestCase):
    """A TestCase that has a temporary directory to build archives in."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = self._tmp.name


class ExtractRootPackageFileTest(TestCase):
    """Tests for reading package.toml."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fs = DirFileSystem(TEST_DATA_ROOT / "root_packages")
        cls.extractor = payload.PayloadExtractor(cls.fs)

    @classmethod
    def tearDownClass(cls):
        del cls.fs
        del cls.extractor
        super().tearDownClass()

    def test_file_not_found(self):
        with self.assertRaises(MissingFileError) as ctx:
            self.extractor.extract_root_package_data("does_not_exist.toml")
        assert ctx.exception.path == "does_not_exist.toml"

    def test_broken_toml(self):
        with self.assertRaises(InvalidTOMLError) as ctx:
            self.extractor.extract_root_package_data("broken.toml")
        assert ctx.exception.path == "broken.toml"

    def test_fields_not_in_table(self):
        with self.assertRaises(FieldsNotInTable) as ctx:
            self.extractor.extract_root_package_data("fields_not_in_table.toml")
        assert ctx.exception.path == "fields_not_in_table.toml"
        assert ctx.exception.fields == ["created_by", "format_version"]
        assert "created_by, format_version" in str(ctx.exception)

    def test_missing_meta_table(self):
        with self.assertRaises(TableNotFoundError) as ctx:
            self.extractor.extract_root_package_data("missing_meta.toml")
        assert ctx.exception.path == "missing_meta.toml"
        assert ctx.exception.table == "meta"
        assert "[meta]" in str(ctx.exception)

    def test_missing_learning_package_table(self):
        with self.assertRaises(TableNotFoundError) as ctx:
            self.extractor.extract_root_package_data("missing_learning_package.toml")
        assert ctx.exception.path == "missing_learning_package.toml"
        assert ctx.exception.table == "learning_package"
        assert "[learning_package]" in str(ctx.exception)

    def test_meta_is_not_a_table(self):
        """
        ``[[meta]]`` is an array of tables, which is not what we need.

        It gets past the check for loose fields, so it has to be caught here
        rather than blowing up when we try to read from it.
        """
        with self.assertRaises(TableNotFoundError) as ctx:
            self.extractor.extract_root_package_data("meta_not_a_table.toml")
        assert ctx.exception.table == "meta"

    def test_unsupported_format_version(self):
        # We don't support format_version=2
        with self.assertRaises(UnsupportedFormatError):
            self.extractor.extract_root_package_data("unsupported_format_version_2.toml")
        # ...and there was never a format_version=0.
        with self.assertRaises(UnsupportedFormatError):
            self.extractor.extract_root_package_data("unsupported_format_version_0.toml")
        # We don't support format_version as anthing other than number
        with self.assertRaises(UnsupportedFormatError):
            self.extractor.extract_root_package_data("unsupported_format_version_b.toml")

        # ...and a boolean is not a number, even though Python's bool is a
        # subclass of int and would otherwise read as version 1.
        with self.assertRaises(UnsupportedFormatError):
            self.extractor.extract_root_package_data("unsupported_format_version_true.toml")

        # We will allow format_version 1.x though, in case we want to extend our
        # format in a fully backwards compatible way.
        root_data = self.extractor.extract_root_package_data("unsupported_format_version_1_1.toml")
        assert root_data["meta"]["format_version"] == 1.1

    def test_missing_format_version(self):
        """No format_version at all is as unreadable as the wrong one."""
        with self.assertRaises(UnsupportedFormatError) as ctx:
            self.extractor.extract_root_package_data("minimal_no_version.toml")
        assert ctx.exception.path == "minimal_no_version.toml"

    def test_ignore_unknown_tables(self):
        """Allow for forwards compatibility."""
        assert "unknown" in self.extractor.extract_root_package_data("unknown_table.toml")

    def test_minimal(self):
        data = self.extractor.extract_root_package_data("minimal.toml")
        assert data == {
            "meta": {
                "format_version": 1,
                "src_path": "minimal.toml",
            },
            "learning_package": {
                "src_path": "minimal.toml",
            },
        }

    def test_normal(self):
        data = self.extractor.extract_root_package_data("normal_ulmo_v1.toml")
        assert data == {
            "meta": {
                "format_version": 1,
                "created_by": "eddy",
                "created_by_email": "eddy@axim.org",
                "created_at": datetime(
                    2026, 3, 11, 19, 20, 20, 394360, tzinfo=timezone.utc
                ),
                "origin_server": "studio.local.openedx.io",
                # Tracked so that validation errors can name the file they came from.
                "src_path": "normal_ulmo_v1.toml",
            },
            "learning_package": {
                "title": "Fun Library",
                "key": "lib:Axim:FunLib",
                "description": "My very fun library! 🐢",
                "created": datetime(
                    2026, 2, 11, 16, 32, 47, 524556, tzinfo=timezone.utc
                ),
                "updated": datetime(
                    2026, 2, 20, 16, 32, 47, 524556, tzinfo=timezone.utc
                ),
                "src_path": "normal_ulmo_v1.toml",
            },
        }


class ExtractCollectionDataTest(TestCase):
    """Tests for reading a single collection TOML file."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fs = DirFileSystem(TEST_DATA_ROOT / "collections")
        cls.extractor = payload.PayloadExtractor(cls.fs)

    @classmethod
    def tearDownClass(cls):
        del cls.fs
        del cls.extractor
        super().tearDownClass()

    def test_broken_toml(self):
        with self.assertRaises(InvalidTOMLError) as ctx:
            self.extractor.extract_collection_data("broken.toml")
        assert ctx.exception.path == "broken.toml"

    def test_fields_not_in_table(self):
        with self.assertRaises(FieldsNotInTable) as ctx:
            self.extractor.extract_collection_data("fields_not_in_table.toml")
        assert ctx.exception.path == "fields_not_in_table.toml"
        assert ctx.exception.fields == ["key", "title"]

    def test_missing_collection_table(self):
        with self.assertRaises(TableNotFoundError) as ctx:
            self.extractor.extract_collection_data("missing_collection_table.toml")
        assert ctx.exception.path == "missing_collection_table.toml"
        assert ctx.exception.table == "collection"
        assert "[collection]" in str(ctx.exception)

    def test_normal(self):
        data = self.extractor.extract_collection_data("normal.toml")
        assert data == {
            "title": "Difficult Problems",
            "key": "difficult-problems",
            "description": "The tricky ones. 🐢",
            "created": datetime(2026, 3, 11, 19, 20, 20, 394360, tzinfo=timezone.utc),
            "entities": [
                "xblock.v1:problem:e1f4b0a2-0000-4000-8000-000000000001",
                "xblock.v1:problem:e1f4b0a2-0000-4000-8000-000000000002",
            ],
            # Tracked so that validation errors can name the file they came from.
            "src_path": "normal.toml",
        }

    def test_dupes_are_not_caught_here(self):
        """
        Duplicate Collection keys are a validation-level problem, not an
        extraction-level one.

        A duplicate is a property of the whole set of files, not of any one of
        them, and reporting it well means naming both of the files involved. So
        we extract both and let validation reject them.
        """
        dupe_1 = self.extractor.extract_collection_data("dupe_1.toml")
        dupe_2 = self.extractor.extract_collection_data("dupe_2.toml")
        assert dupe_1["key"] == dupe_2["key"] == "dupe-collection-key"
        assert dupe_1["src_path"] != dupe_2["src_path"]

    def test_file_paths(self):
        """Only the TOML files directly inside collections/ are Collections."""
        fs = zip_fs_with([
            "package.toml",
            "collections/b.toml",
            "collections/a.toml",
            "collections/notes.txt",
            "collections/nested/c.toml",
            "entities/unit1.toml",
        ])
        extractor = payload.PayloadExtractor(fs)

        assert extractor.get_collection_file_paths() == ["collections/a.toml", "collections/b.toml"]


class NotUnicodeTest(TempDirTestCase):
    """A TOML file has to be UTF-8, and we say so rather than falling over."""

    def test_toml_that_is_not_utf8(self):
        fs = dir_fs_with(self.tmp_path, {
            "package.toml": '[meta]\nformat_version = 1\ncreated_by = "Zo\xeb"\n'.encode("latin-1"),
        })

        with self.assertRaises(InvalidTOMLError) as ctx:
            payload.PayloadExtractor(fs).extract_root_package_data()
        assert ctx.exception.path == "package.toml"


class FindArchiveRootTest(TempDirTestCase):
    """
    Tests for accepting archives that wrap their contents in a single folder.

    People routinely build an archive with ``zip -r MyLib.zip MyLib`` rather than
    compressing the folder's *contents*, and the result is perfectly sensible to
    them. We accept it rather than reporting a missing package.toml.

    Both a zip and a plain directory are covered, because fsspec's ``ls("")``
    behaves differently on each.
    """

    PACKAGE = "[meta]\nformat_version = 1\n"

    def test_package_at_top_level_zip(self):
        fs = zip_fs_with(["package.toml", "entities/unit1.toml"])
        assert payload.PayloadExtractor.find_archive_root(fs) == "/"

    def test_package_at_top_level_dir(self):
        fs = dir_fs_with(self.tmp_path, {"package.toml": self.PACKAGE})
        assert payload.PayloadExtractor.find_archive_root(fs) == "/"

    def test_single_wrapper_folder_zip(self):
        fs = zip_fs_with(["MyLib/package.toml", "MyLib/entities/unit1.toml"])
        assert payload.PayloadExtractor.find_archive_root(fs) == "MyLib"

    def test_single_wrapper_folder_dir(self):
        fs = dir_fs_with(self.tmp_path, {"MyLib/package.toml": self.PACKAGE})
        assert payload.PayloadExtractor.find_archive_root(fs) == "MyLib"

    def test_macos_style_zip(self):
        """
        macOS's "Compress" adds __MACOSX and often .DS_Store beside the folder.

        This is the single most common way a non-technical user produces a zip,
        so a rule that just counted top-level entries would fail on most of them.
        """
        fs = zip_fs_with([
            "MyLib/package.toml",
            "MyLib/entities/unit1.toml",
            "__MACOSX/._MyLib",
            ".DS_Store",
        ])
        assert payload.PayloadExtractor.find_archive_root(fs) == "MyLib"

    def test_wrapper_folder_beside_a_stray_file(self):
        fs = zip_fs_with(["MyLib/package.toml", "README.txt"])
        assert payload.PayloadExtractor.find_archive_root(fs) == "MyLib"

    def test_folder_without_a_package_toml_is_not_a_root(self):
        """
        Requiring package.toml inside the candidate is what makes this safe.

        Without that check, any archive whose top level happened to hold a single
        directory would be re-rooted into it.
        """
        fs = zip_fs_with(["MyLib/entities/unit1.toml"])
        assert payload.PayloadExtractor.find_archive_root(fs) == "/"

    def test_two_candidate_folders_are_ambiguous(self):
        fs = zip_fs_with(["LibA/package.toml", "LibB/package.toml"])
        assert payload.PayloadExtractor.find_archive_root(fs) == "/"

    def test_nested_two_levels_is_not_followed(self):
        """We only look one level down; deeper nesting isn't worth guessing at."""
        fs = zip_fs_with(["Outer/MyLib/package.toml"])
        assert payload.PayloadExtractor.find_archive_root(fs) == "/"

    def test_empty_archive(self):
        fs = dir_fs_with(self.tmp_path, {})
        assert payload.PayloadExtractor.find_archive_root(fs) == "/"


class AlwaysRerootedTest(TempDirTestCase):
    """
    PayloadExtractor always wraps its source filesystem, wrapper or not.

    This is what lets ``fs.path`` be the single answer to "what did we treat as
    the root?", which is why nothing stores that separately. Skipping the wrap
    when no wrapper folder is found would pass every other test in this module
    and quietly leave ``fs.path`` meaning two different things: "" for a zip,
    but an absolute local path for a directory.
    """

    PACKAGE = "[meta]\nformat_version = 1\n"

    def test_flat_zip_is_still_wrapped(self):
        extractor = payload.PayloadExtractor(zip_fs_with(["package.toml"]))

        assert isinstance(extractor.fs, DirFileSystem)
        assert extractor.fs.path == ""

    def test_flat_directory_is_still_wrapped(self):
        source_fs = dir_fs_with(self.tmp_path, {"package.toml": self.PACKAGE})
        extractor = payload.PayloadExtractor(source_fs)

        assert isinstance(extractor.fs, DirFileSystem)
        # Not the absolute local path that source_fs is rooted at.
        assert extractor.fs.path == ""
        assert source_fs.path != ""

    def test_wrapped_archive_records_the_folder(self):
        extractor = payload.PayloadExtractor(zip_fs_with(["MyLib/package.toml"]))

        assert isinstance(extractor.fs, DirFileSystem)
        assert extractor.fs.path == "MyLib"

    def test_the_wrapper_is_a_pass_through_when_there_is_no_root(self):
        """An identity wrap must not disturb any path operation."""
        source_fs = dir_fs_with(self.tmp_path, {
            "package.toml": self.PACKAGE,
            "entities/unit1.toml": "[entity]\nkey = \"unit1\"\n",
        })
        extractor = payload.PayloadExtractor(source_fs)

        assert extractor.fs.exists("package.toml")
        assert extractor.fs.glob("entities/*.toml") == ["entities/unit1.toml"]
        assert extractor.fs.read_text("package.toml") == self.PACKAGE

    def test_files_are_read_from_inside_the_wrapper(self):
        """Paths we report are relative to the root we found, not the archive's."""
        source_fs = dir_fs_with(self.tmp_path, {
            "MyLib/package.toml": '[meta]\nformat_version = 1\n\n[learning_package]\nkey = "lib:A:B"\n',
        })
        data = payload.PayloadExtractor(source_fs).extract_root_package_data()

        assert data["learning_package"] == {"key": "lib:A:B", "src_path": "package.toml"}
