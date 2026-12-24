"""
Tests for the public API for restoring a Learning Package from an archive, and
for the ``lp_load`` management command that's built on it.

What ends up in the database is covered in detail by ``test_loading.py``. The
tests here are about the API itself: what it takes, what it returns, what it
raises, and that it writes nothing when it fails.
"""
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.core.serializers.json import DjangoJSONEncoder
from django.test import TestCase

from openedx_content import api as content_api
from openedx_content.applets.backup_restore import api
from openedx_content.applets.backup_restore.errors import (
    ArchiveNotReadableError,
    BackupRestoreError,
    DuplicateKeyError,
    LoadError,
    MissingFileError,
    RestoreFailedError,
    SchemaError,
    TableNotFoundError,
    UnknownContainerTypeError,
    UnresolvedChildError,
    UnsupportedFormatError,
)
from openedx_content.applets.backup_restore.results import LoadResult
from openedx_content.applets.publishing import api as publishing_api
from openedx_content.models_api import LearningPackage, PublishableEntity
from test_utils.zip_file_utils import folder_to_zip_path

from .helpers import component_path, component_toml, container_toml, write_archive

User = get_user_model()

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
LIBRARY_BACKUP_DIR = os.path.join(FIXTURES_DIR, "library_backup")


def broken_fixture(name: str) -> str:
    return os.path.join(FIXTURES_DIR, "broken", name)


class RestoreTestCase(TestCase):
    """Base test case for restore tests."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="lp_user", password="12345")
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def new_dir(self) -> Path:
        """A fresh, empty directory to build an archive in."""
        return Path(tempfile.mkdtemp(dir=self.tmp_path))

    def as_zip(self, folder: str, **kwargs) -> str:
        """Write a fixture folder out as a real zip file and return its path."""
        return folder_to_zip_path(folder, str(self.new_dir()), **kwargs)


class LoadLearningPackageFromPathTest(RestoreTestCase):
    """Restoring a well-formed archive with load_learning_package_from_path()."""

    def test_restore_with_explicit_package_ref(self):
        result = api.load_learning_package_from_path(
            self.as_zip(LIBRARY_BACKUP_DIR), package_ref="lib-xx:WGU:LIB_C001", user=self.user
        )

        assert isinstance(result, LoadResult)
        assert result.learning_package == LearningPackage.objects.get(package_ref="lib-xx:WGU:LIB_C001")
        assert result.archive.package_ref == "lib:WGU:LIB_C001"
        assert result.num_components == 7
        assert result.num_containers == 3
        assert result.num_collections == 1

    def test_restore_with_staged_package_ref(self):
        """Without an explicit ref we generate one namespaced to the user."""
        result = api.load_learning_package_from_path(self.as_zip(LIBRARY_BACKUP_DIR), user=self.user)

        restored_ref = result.learning_package.package_ref
        assert restored_ref.startswith("lp-restore:lp_user:WGU:LIB_C001:")
        # The ref that the archive asked for is passed along as a suggestion.
        assert result.archive.package_ref == "lib:WGU:LIB_C001"
        assert LearningPackage.objects.filter(package_ref=restored_ref).exists()

    def test_learning_package_fields_come_from_the_archive(self):
        result = api.load_learning_package_from_path(LIBRARY_BACKUP_DIR, user=self.user)

        lp = result.learning_package
        assert lp.title == "Library test"
        assert lp.description == ""
        assert lp.created == datetime(2025, 8, 19, 4, 25, 10, 988166, tzinfo=timezone.utc)

    def test_restore_from_a_directory(self):
        """
        An unzipped archive loads the same as the zip file.

        This is here for testing and debugging. The old implementation only
        accepted zip files.
        """
        from_dir = api.load_learning_package_from_path(LIBRARY_BACKUP_DIR, package_ref="lib:from:dir", user=self.user)
        from_zip = api.load_learning_package_from_path(
            self.as_zip(LIBRARY_BACKUP_DIR), package_ref="lib:from:zip", user=self.user
        )

        assert from_dir.archive == from_zip.archive
        assert from_dir.num_components == from_zip.num_components
        assert from_dir.num_containers_by_type == from_zip.num_containers_by_type

    def test_created_by_user(self):
        result = api.load_learning_package_from_path(LIBRARY_BACKUP_DIR, user=self.user)

        entities = publishing_api.get_publishable_entities(result.learning_package.id)
        assert entities.count() == 10
        assert {entity.created_by for entity in entities} == {self.user}

    def test_no_user(self):
        """It's fine to have no user, as long as we're told what ref to use."""
        result = api.load_learning_package_from_path(LIBRARY_BACKUP_DIR, package_ref="lib:No:User")

        entities = publishing_api.get_publishable_entities(result.learning_package.id)
        assert {entity.created_by for entity in entities} == {None}

    def test_no_user_and_no_package_ref(self):
        """We'd have nobody to namespace the staged ref to."""
        with self.assertRaises(ValueError):
            api.load_learning_package_from_path(LIBRARY_BACKUP_DIR)

        assert not LearningPackage.objects.exists()

    def test_exported_from_the_app_level_api(self):
        """This is where openedx-platform gets it from."""
        assert content_api.load_learning_package_from_path is api.load_learning_package_from_path
        assert content_api.load_learning_package is api.load_learning_package
        assert content_api.BackupRestoreError is BackupRestoreError
        assert content_api.RestoreFailedError is RestoreFailedError
        assert content_api.LoadResult is LoadResult


class RestoreErrorTest(RestoreTestCase):
    """
    Archives we refuse to load.

    In every case, nothing may be written to the database -- a half-restored
    Learning Package is harder to deal with than none at all.
    """

    def assert_refuses(self, archive_path, error_type):
        """Load a broken archive, expecting it to be rejected untouched."""
        with self.assertRaises(RestoreFailedError) as ctx:
            api.load_learning_package_from_path(archive_path, user=self.user)

        assert not LearningPackage.objects.exists(), "A failed restore must not leave anything behind."
        matching = [e for e in ctx.exception.errors if isinstance(e, error_type)]
        assert matching, (
            f"Expected a {error_type.__name__}, got: "
            f"{[type(e).__name__ for e in ctx.exception.errors]}"
        )
        return matching[0]

    def test_missing_package_toml(self):
        error = self.assert_refuses(broken_fixture("empty_archive"), MissingFileError)
        assert error.path == "package.toml"

    def test_missing_learning_package_key(self):
        error = self.assert_refuses(broken_fixture("missing_lp_key"), SchemaError)
        assert error.path == "package.toml"
        assert error.location == ("learning_package", "key")

    def test_missing_meta_table(self):
        error = self.assert_refuses(broken_fixture("missing_meta"), TableNotFoundError)
        assert error.table == "meta"

    def test_unsupported_format_version(self):
        error = self.assert_refuses(broken_fixture("unsupported_format_version"), UnsupportedFormatError)
        assert "2" in error.message

    def test_duplicate_entities(self):
        """Two files declaring the same entity."""
        error = self.assert_refuses(broken_fixture("duplicate_entities"), DuplicateKeyError)

        assert error.path == "entities/second.toml"
        assert "entities/first.toml" in error.message
        assert "unit1-b7eafb" in error.message

    def test_unknown_container_type(self):
        error = self.assert_refuses(broken_fixture("unknown_container"), UnknownContainerTypeError)
        assert "chapter" in error.message

    def test_unresolved_child(self):
        error = self.assert_refuses(broken_fixture("unresolved_child"), UnresolvedChildError)
        assert "xblock.v1:html:does-not-exist" in error.message

    def test_zip_file_is_refused_like_the_directory_is(self):
        error = self.assert_refuses(self.as_zip(broken_fixture("unresolved_child")), UnresolvedChildError)
        assert error.path == "entities/unit1.toml"

    def test_ambiguous_archive_is_refused(self):
        """
        Several candidate folders means we don't guess.

        ``fixtures/broken/`` holds a handful of directories that each contain a
        package.toml, so there is no single obvious root.
        """
        self.assert_refuses(os.path.join(FIXTURES_DIR, "broken"), MissingFileError)

    def test_every_problem_is_reported_at_once(self):
        archive_path = write_archive(self.new_dir(), {
            component_path("no-title"): component_toml("no-title").replace('title = "no-title v1"\n', ""),
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: ["xblock.v1:html:missing"]}),
            "entities/not-toml.toml": "this is not = = toml",
        })

        with self.assertRaises(RestoreFailedError) as ctx:
            api.load_learning_package_from_path(archive_path, user=self.user)

        assert {type(err).__name__ for err in ctx.exception.errors} == {
            "InvalidTOMLError", "SchemaError", "UnresolvedChildError",
        }
        assert str(ctx.exception.args[0]) == "Restore failed with 3 error(s)."

    def test_unreadable_archive(self):
        with self.assertRaises(ArchiveNotReadableError):
            api.load_learning_package_from_path("/no/such/path.zip", user=self.user)

    def test_file_that_is_not_an_archive(self):
        not_a_zip = self.new_dir() / "backup.zip"
        not_a_zip.write_text("This is not a zip file.")

        with self.assertRaises(ArchiveNotReadableError) as ctx:
            api.load_learning_package_from_path(str(not_a_zip), user=self.user)
        assert ctx.exception.path == str(not_a_zip)

    def test_package_ref_that_is_already_taken(self):
        publishing_api.create_learning_package("lib:Already:Here", "Already Here")

        with self.assertRaises(LoadError) as ctx:
            api.load_learning_package_from_path(LIBRARY_BACKUP_DIR, package_ref="lib:Already:Here", user=self.user)

        assert 'Could not create a Learning Package with the ref "lib:Already:Here"' in ctx.exception.message
        assert LearningPackage.objects.count() == 1
        assert not PublishableEntity.objects.exists()

    def test_load_error_rolls_everything_back(self):
        """
        Refused on the way in: a Unit that lists a Subsection as its child.

        By the time the Unit is refused, the Learning Package and several other
        entities have been written. All of that has to go.
        """
        archive_path = write_archive(self.new_dir(), {
            "entities/subsection-1.toml": container_toml("subsection-1", "subsection", {1: []}),
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: ["subsection-1"]}),
            component_path("intro"): component_toml("intro"),
        })

        with self.assertRaises(LoadError) as ctx:
            api.load_learning_package_from_path(archive_path, user=self.user)

        assert ctx.exception.path == "entities/unit-1.toml"
        assert not LearningPackage.objects.exists()
        assert not PublishableEntity.objects.exists()

        # ...and we can carry on using the database in the same transaction.
        result = api.load_learning_package_from_path(LIBRARY_BACKUP_DIR, user=self.user)
        assert result.num_components == 7

    def test_all_errors_can_be_caught_as_one_type(self):
        for archive_path in ("/no/such/path.zip", broken_fixture("missing_lp_key")):
            with self.subTest(archive_path=archive_path):
                with self.assertRaises(BackupRestoreError):
                    api.load_learning_package_from_path(archive_path, user=self.user)


class RestoreFailedErrorTest(RestoreTestCase):
    """How the errors of a failed restore are written out."""

    def test_error_text_lists_every_problem(self):
        with self.assertRaises(RestoreFailedError) as ctx:
            api.load_learning_package_from_path(broken_fixture("missing_lp_key"), user=self.user)

        assert ctx.exception.as_text() == (
            "Errors encountered during restore:\n"
            "package.toml: learning_package.key: Field required\n"
        )

    def test_str_lists_the_individual_errors(self):
        """``str()`` on the aggregate error shows every problem, not a summary."""
        error = RestoreFailedError([
            MissingFileError("Root Package", path="package.toml"),
            UnresolvedChildError('Entity "unit-1" v1 lists child "x"', path="entities/unit-1.toml"),
        ])

        assert str(error) == error.as_text() == (
            "Errors encountered during restore:\n"
            "package.toml: Root Package file not found at expected path\n"
            'entities/unit-1.toml: Entity "unit-1" v1 lists child "x"\n'
        )
        assert error.archive_root is None

    def test_an_error_with_no_path_omits_it(self):
        error = RestoreFailedError([SchemaError("Input should be a valid list", location=("entities",))])

        assert error.as_text() == (
            "Errors encountered during restore:\n"
            "entities: Input should be a valid list\n"
        )

    def test_detected_root_is_reported_in_the_error_text(self):
        """
        When we do re-root, say so -- every path we report is relative to it.
        """
        wrapper_dir = self.new_dir()
        shutil.copytree(broken_fixture("missing_lp_key"), wrapper_dir / "MyLib")

        with self.assertRaises(RestoreFailedError) as ctx:
            api.load_learning_package_from_path(str(wrapper_dir), user=self.user)

        assert ctx.exception.archive_root == "MyLib"
        assert ctx.exception.as_text() == (
            "Errors encountered during restore:\n"
            "Archive root: MyLib/\n"
            "package.toml: learning_package.key: Field required\n"
        )

    def test_no_root_line_when_there_is_no_wrapper(self):
        with self.assertRaises(RestoreFailedError) as ctx:
            api.load_learning_package_from_path(
                self.as_zip(broken_fixture("missing_lp_key")), user=self.user
            )

        assert ctx.exception.archive_root == ""
        assert "Archive root" not in ctx.exception.as_text()


class LoadLearningPackageTest(RestoreTestCase):
    """
    load_learning_package(), the stable interface with the dict results.

    openedx-platform calls this, and stores what it returns as JSON, so the
    shape of the dict has to stay exactly as it is.
    """

    def test_success(self):
        result = api.load_learning_package(
            self.as_zip(LIBRARY_BACKUP_DIR), package_ref="lib-xx:WGU:LIB_C001", user=self.user
        )

        assert result == {
            "status": "success",
            "log_file_error": None,
            "lp_restored_data": {
                "id": LearningPackage.objects.get(package_ref="lib-xx:WGU:LIB_C001").id,
                "package_ref": "lib-xx:WGU:LIB_C001",
                "archive_package_ref": "lib:WGU:LIB_C001",
                "archive_org_code": "WGU",
                "archive_package_code": "LIB_C001",
                "title": "Library test",
                "num_containers": 3,
                "num_sections": 1,
                "num_subsections": 1,
                "num_units": 1,
                "num_components": 7,
                "num_collections": 1,
            },
            "backup_metadata": {
                "format_version": 1,
                "created_at": datetime(2025, 10, 5, 18, 23, 45, 180535, tzinfo=timezone.utc),
                "created_by": "lp_user",
                "created_by_email": "lp_user@example.com",
                "original_server": "cms.test",
            },
        }

    def test_arguments_by_position(self):
        """The order is (path, package_ref, user), and has to stay that way."""
        result = api.load_learning_package(LIBRARY_BACKUP_DIR, "lib-xx:WGU:LIB_C001", self.user)

        assert result["status"] == "success"
        assert result["lp_restored_data"]["package_ref"] == "lib-xx:WGU:LIB_C001"

    def test_staged_package_ref(self):
        """This is how openedx-platform calls it: a path, and a user by name."""
        result = api.load_learning_package(self.as_zip(LIBRARY_BACKUP_DIR), user=self.user)

        assert result["status"] == "success"
        assert result["lp_restored_data"]["package_ref"].startswith("lp-restore:lp_user:WGU:LIB_C001:")
        assert result["lp_restored_data"]["archive_package_ref"] == "lib:WGU:LIB_C001"

    def test_success_can_be_stored_as_json(self):
        """openedx-platform does exactly this with what we return."""
        result = api.load_learning_package(LIBRARY_BACKUP_DIR, user=self.user)

        stored = json.loads(json.dumps(result, cls=DjangoJSONEncoder))
        assert stored["backup_metadata"]["created_at"] == "2025-10-05T18:23:45.180Z"
        assert stored["lp_restored_data"]["num_components"] == 7

    def test_package_ref_that_cannot_be_taken_apart(self):
        """The org and package codes are a courtesy, for refs that have them."""
        archive_path = write_archive(self.new_dir(), {
            "package.toml": (
                '[meta]\nformat_version = 1\n\n[learning_package]\ntitle = "Odd"\nkey = "no-colons-here"\n'
            ),
        })
        result = api.load_learning_package(archive_path, user=self.user)

        assert result["status"] == "success"
        assert result["lp_restored_data"]["archive_package_ref"] == "no-colons-here"
        assert result["lp_restored_data"]["archive_org_code"] is None
        assert result["lp_restored_data"]["archive_package_code"] is None
        assert result["lp_restored_data"]["package_ref"].startswith("lp-restore:lp_user:no-colons-here:")
        # Everything in [meta] but the version is optional.
        assert result["backup_metadata"] == {
            "format_version": 1,
            "created_at": None,
            "created_by": None,
            "created_by_email": None,
            "original_server": None,
        }

    def test_invalid_archive(self):
        result = api.load_learning_package(broken_fixture("missing_lp_key"), user=self.user)

        assert set(result) == {"status", "log_file_error", "lp_restored_data", "backup_metadata"}
        assert result["status"] == "error"
        assert result["lp_restored_data"] is None
        assert result["backup_metadata"] is None
        assert isinstance(result["log_file_error"], StringIO)
        assert result["log_file_error"].getvalue() == (
            "Errors encountered during restore:\n"
            "package.toml: learning_package.key: Field required\n"
        )
        assert not LearningPackage.objects.exists()

    def test_unreadable_archive_is_also_reported_as_a_dict(self):
        result = api.load_learning_package("/no/such/path.zip", user=self.user)

        assert result["status"] == "error"
        assert result["log_file_error"].getvalue() == (
            "Errors encountered during restore:\n"
            "/no/such/path.zip: Expected a directory or a zip file\n"
        )

    def test_load_error_is_also_reported_as_a_dict(self):
        publishing_api.create_learning_package("lib:Already:Here", "Already Here")

        result = api.load_learning_package(LIBRARY_BACKUP_DIR, package_ref="lib:Already:Here", user=self.user)

        assert result["status"] == "error"
        assert "lib:Already:Here" in result["log_file_error"].getvalue()

    def test_no_user_and_no_package_ref(self):
        """A mistake by the caller is raised, not put into the dict."""
        with self.assertRaises(ValueError):
            api.load_learning_package(LIBRARY_BACKUP_DIR)


class LpLoadCommandTest(RestoreTestCase):
    """Tests for the lp_load management command."""

    def test_restore_command_with_zip(self):
        out = StringIO()
        call_command("lp_load", self.as_zip(LIBRARY_BACKUP_DIR), "lp_user", stdout=out)

        lp = LearningPackage.objects.get()
        assert lp.title == "Library test"
        assert lp.package_ref.startswith("lp-restore:lp_user:WGU:LIB_C001:")
        assert f'loaded successfully as "{lp.package_ref}"' in out.getvalue()
        assert publishing_api.get_publishable_entities(lp.id).count() == 10

    def test_restore_command_with_directory(self):
        """The old command rejected anything that wasn't a .zip."""
        out = StringIO()
        call_command("lp_load", LIBRARY_BACKUP_DIR, "lp_user", stdout=out)

        assert "loaded successfully" in out.getvalue()
        assert LearningPackage.objects.count() == 1

    def test_restore_command_with_explicit_package_ref(self):
        call_command(
            "lp_load",
            LIBRARY_BACKUP_DIR,
            "lp_user",
            "--package-ref",
            "lib-xx:WGU:LIB_C001",
            stdout=StringIO(),
        )

        assert LearningPackage.objects.get().package_ref == "lib-xx:WGU:LIB_C001"

    def test_restore_command_reports_archive_errors(self):
        with self.assertRaises(CommandError) as ctx:
            call_command("lp_load", broken_fixture("missing_lp_key"), "lp_user")

        assert "Errors encountered during restore:" in str(ctx.exception)
        assert "package.toml: learning_package.key: Field required" in str(ctx.exception)
        assert not LearningPackage.objects.exists()

    def test_restore_command_with_unreadable_archive(self):
        with self.assertRaises(CommandError) as ctx:
            call_command("lp_load", "/no/such/path.zip", "lp_user")

        assert "Failed to load '/no/such/path.zip'" in str(ctx.exception)

    def test_restore_command_with_unknown_user(self):
        with self.assertRaises(CommandError) as ctx:
            call_command("lp_load", LIBRARY_BACKUP_DIR, "nobody")

        assert "No such user" in str(ctx.exception)
        assert not LearningPackage.objects.exists()


class RestoreUtilitiesTest(TestCase):
    """Tests for utility functions used in the restore process."""

    def test_generate_staged_package_ref(self):
        """Test generating a staged learning package ref."""
        user_mock = type("User", (), {"username": "dan"})
        package_ref = "lib:WGU:LIB_C001"
        staged_key = api.generate_staged_package_ref(package_ref, user_mock)

        assert staged_key.startswith("lp-restore:dan:WGU:LIB_C001:")
        parts = staged_key.split(":")
        assert len(parts) == 5
        timestamp_part = parts[-1]
        assert timestamp_part.isdigit()

    def test_generate_staged_lp_key_non_conventional_format(self):
        """Test that a non-conventional package_ref falls back gracefully."""
        user_mock = type("User", (), {"username": "dan"})
        staged_key = api.generate_staged_package_ref("no-colons-here", user_mock)
        assert staged_key.startswith("lp-restore:dan:no-colons-here:")

    def test_unpack_package_ref(self):
        assert api.unpack_package_ref("lib:WGU:LIB_C001") == ("WGU", "LIB_C001")
        assert api.unpack_package_ref("lp-restore:dan:WGU:LIB_C001:1728575321") == ("dan", "WGU")
        assert api.unpack_package_ref("no-colons-here") == (None, None)
        assert api.unpack_package_ref("only:two") == (None, None)

    def test_helpers_are_not_part_of_the_public_api(self):
        """They're for this applet's own use."""
        assert "generate_staged_package_ref" not in api.__all__
        assert not hasattr(content_api, "generate_staged_package_ref")
        assert not hasattr(content_api, "unpack_package_ref")
