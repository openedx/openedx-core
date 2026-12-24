"""
Tests that compare the new restore pipeline to the one that it replaces.

``load_learning_package()`` used to be ``LearningPackageUnzipper``. These tests
run that and the new pipeline over the same archives, and compare what each of
them leaves in the database. Where the two are meant to differ, there's a test
that says how.

These tests only make sense for as long as both implementations exist. They are
to be deleted together with ``LearningPackageUnzipper``.
"""
import os
import tempfile
import zipfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase

from openedx_content.applets.backup_restore import api
from openedx_content.applets.backup_restore.zipper import LearningPackageUnzipper
from test_utils.zip_file_utils import folder_to_zip_path

from .helpers import (
    build_sample_learning_package,
    component_path,
    component_toml,
    container_toml,
    snapshot_of,
    write_archive,
)

User = get_user_model()

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
LIBRARY_BACKUP_DIR = os.path.join(FIXTURES_DIR, "library_backup")


class OldAndNewRestoreTest(TestCase):
    """Restore the same archive with both implementations."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="lp_user", email="lp_user@example.com", password="12345")
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def restore_with_both(self, zip_path: str) -> tuple[dict, dict]:
        """
        Restore a zip file with the old implementation, and then the new one.

        Returns the dict that each of them reports its results in.
        """
        with zipfile.ZipFile(zip_path, "r") as zipf:
            old_result = LearningPackageUnzipper(zipf, "lib:Parity:Old", self.user).load()
        new_result = api.load_learning_package(zip_path, "lib:Parity:New", self.user)
        return old_result, new_result

    def snapshots(self, old_result: dict, new_result: dict) -> tuple[dict, dict]:
        return (
            snapshot_of(old_result["lp_restored_data"]["id"]),
            snapshot_of(new_result["lp_restored_data"]["id"]),
        )

    def zip_of(self, files: dict) -> str:
        """Build a small archive from ``files``, and zip it."""
        archive_dir = write_archive(self.tmp_path / "unzipped", files)
        return folder_to_zip_path(archive_dir, str(self.tmp_path))

    def test_library_backup_fixture(self):
        """The archive that the old implementation's own tests are built on."""
        old_result, new_result = self.restore_with_both(
            folder_to_zip_path(LIBRARY_BACKUP_DIR, str(self.tmp_path))
        )
        old_snapshot, new_snapshot = self.snapshots(old_result, new_result)

        assert len(old_snapshot["entities"]) == 10
        assert new_snapshot == old_snapshot

    def test_results_are_reported_the_same_way(self):
        old_result, new_result = self.restore_with_both(
            folder_to_zip_path(LIBRARY_BACKUP_DIR, str(self.tmp_path))
        )

        # These two differ because we restored into two Learning Packages.
        for result in (old_result, new_result):
            del result["lp_restored_data"]["id"]
            del result["lp_restored_data"]["package_ref"]
        assert new_result == old_result

    def test_backup_of_a_library(self):
        """
        What our own backup writes, for a library with a bit of everything.

        The two agree on all of it but one entity, which is the next test.
        """
        build_sample_learning_package("lib:Parity:Original", self.user.id)
        zip_path = str(self.tmp_path / "backup.zip")
        api.create_zip_file("lib:Parity:Original", zip_path, user=self.user, origin_server="cms.test")

        old_snapshot, new_snapshot = self.snapshots(*self.restore_with_both(zip_path))

        del old_snapshot["entities"]["xblock.v1:html:deleted"]
        del new_snapshot["entities"]["xblock.v1:html:deleted"]
        assert len(old_snapshot["entities"]) == 8
        assert new_snapshot == old_snapshot

    def test_difference_deleted_draft(self):
        """
        DIFFERENT ON PURPOSE: a draft that was deleted after being published.

        The old implementation brings the draft back, so something that an
        author deleted reappears in Studio. The new one leaves it deleted.
        """
        original = build_sample_learning_package("lib:Parity:Original", self.user.id)
        zip_path = str(self.tmp_path / "backup.zip")
        api.create_zip_file("lib:Parity:Original", zip_path, user=self.user)

        old_snapshot, new_snapshot = self.snapshots(*self.restore_with_both(zip_path))
        original_entity = snapshot_of(original.id)["entities"]["xblock.v1:html:deleted"]
        old_entity = old_snapshot["entities"]["xblock.v1:html:deleted"]
        new_entity = new_snapshot["entities"]["xblock.v1:html:deleted"]

        assert (original_entity["draft"], original_entity["published"]) == (None, 1)
        assert (old_entity["draft"], old_entity["published"]) == (1, 1)
        assert (new_entity["draft"], new_entity["published"]) == (None, 1)
        assert new_entity == original_entity

    def test_difference_versions_that_are_neither_draft_nor_published(self):
        """
        DIFFERENT ON PURPOSE: the old implementation skips these versions.

        Our own backup doesn't write them, so this only shows up in an archive
        that somebody has made some other way.
        """
        zip_path = self.zip_of({
            component_path("intro"): component_toml("intro", versions=(1, 2, 3), draft=3, published=1),
        })
        old_snapshot, new_snapshot = self.snapshots(*self.restore_with_both(zip_path))

        assert sorted(old_snapshot["entities"]["xblock.v1:html:intro"]["versions"]) == [1, 3]
        assert sorted(new_snapshot["entities"]["xblock.v1:html:intro"]["versions"]) == [1, 2, 3]

    def test_difference_child_that_is_not_in_the_archive(self):
        """
        DIFFERENT ON PURPOSE: a Unit that lists a child that the archive lacks.

        The old implementation drops the child and says nothing, which leaves a
        Unit that is quietly missing some of its content. The new one refuses
        the archive and says which file is at fault.
        """
        zip_path = self.zip_of({
            component_path("intro"): component_toml("intro"),
            "entities/unit-1.toml": container_toml(
                "unit-1", "unit", {1: ["xblock.v1:html:intro", "xblock.v1:html:missing"]}
            ),
        })
        old_result, new_result = self.restore_with_both(zip_path)

        assert old_result["status"] == "success"
        old_unit = snapshot_of(old_result["lp_restored_data"]["id"])["entities"]["unit-1"]
        assert old_unit["versions"][1]["children"] == ["xblock.v1:html:intro"]

        assert new_result["status"] == "error"
        assert new_result["log_file_error"].getvalue() == (
            "Errors encountered during restore:\n"
            'entities/unit-1.toml: Entity "unit-1" v1 lists child "xblock.v1:html:missing", '
            "which is not defined in the archive\n"
        )

    def test_difference_wrapper_folder(self):
        """
        DIFFERENT ON PURPOSE: an archive with everything inside of one folder.

        This is what ``zip -r MyLib.zip MyLib`` makes. The old implementation
        can't find package.toml in it. The new one looks one level down.
        """
        zip_path = folder_to_zip_path(LIBRARY_BACKUP_DIR, str(self.tmp_path), prefix="MyLib/")
        old_result, new_result = self.restore_with_both(zip_path)

        assert old_result["status"] == "error"
        assert "Missing learning package file" in old_result["log_file_error"].getvalue()
        assert new_result["status"] == "success"
        assert new_result["lp_restored_data"]["num_components"] == 7
