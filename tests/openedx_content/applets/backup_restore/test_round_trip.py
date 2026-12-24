"""
Tests that a backup, restored, gives back what was backed up.

The code that writes an archive (``zipper.py`` and ``toml.py``) and the code
that reads one (``payload.py``, ``schema.py`` and the rest of the restore
pipeline) are written separately, and each has its own idea of what the format
is. These tests are what holds them to the same idea. If you change either side
and one of these fails, the two have drifted apart.
"""
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase

from openedx_content.applets.backup_restore import api
from openedx_content.applets.publishing import api as publishing_api

from .helpers import build_sample_learning_package, snapshot_of

User = get_user_model()


class RoundTripTest(TestCase):
    """Back up a Learning Package, restore the backup, and compare the two."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="lp_user", email="lp_user@example.com", password="12345")
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        self.zip_path = str(Path(self._tmp.name) / "backup.zip")

        self.original = build_sample_learning_package("lib:Round:Trip", self.user.id)
        api.create_zip_file("lib:Round:Trip", self.zip_path, user=self.user, origin_server="cms.test")

    def test_the_sample_is_what_we_think_it_is(self):
        """
        Check the sample itself, so that the comparison below means something.

        If the sample didn't really have a deleted draft or a removed file in
        it, then a restore that got those wrong would still match it.
        """
        entities = snapshot_of(self.original.id)["entities"]

        assert {key: (entity["draft"], entity["published"]) for key, entity in entities.items()} == {
            "xblock.v1:html:plain": (1, 1),
            "xblock.v1:html:edited": (2, 1),
            "xblock.v1:html:deleted": (None, 1),
            "xblock.v1:problem:child-only": (1, 1),
            "xblock.v1:problem:unpublished": (1, None),
            "unit-1": (2, 1),
            "unit-2": (1, 1),
            "subsection-1": (1, 1),
            "section-1": (1, 1),
        }
        edited_versions = entities["xblock.v1:html:edited"]["versions"]
        assert set(edited_versions[1]["media"]) == {
            "block.xml", "static/kept.png", "static/removed.png", "static/notes.txt",
        }
        assert set(edited_versions[2]["media"]) == {"block.xml", "static/kept.png", "static/notes.txt"}
        assert {key for key, entity in entities.items() if not entity["can_stand_alone"]} == {
            "xblock.v1:problem:child-only", "unit-2",
        }
        assert len({entity["created"] for entity in entities.values()}) == len(entities)

    def test_restored_content_matches_the_original(self):
        result = api.load_learning_package_from_path(
            self.zip_path, package_ref="lib:Round:TripAgain", user=self.user
        )

        assert snapshot_of(result.learning_package.id) == snapshot_of(self.original.id)

    def test_learning_package_fields(self):
        result = api.load_learning_package_from_path(
            self.zip_path, package_ref="lib:Round:TripAgain", user=self.user
        )

        restored = result.learning_package
        assert restored.title == self.original.title == "Sample Library"
        assert restored.description == self.original.description == "Built by the tests."
        assert restored.created == self.original.created

    def test_what_the_archive_says_about_itself(self):
        result = api.load_learning_package_from_path(
            self.zip_path, package_ref="lib:Round:TripAgain", user=self.user
        )

        assert result.archive.package_ref == "lib:Round:Trip"
        assert result.archive.format_version == 1
        assert result.archive.created_by == "lp_user"
        assert result.archive.created_by_email == "lp_user@example.com"
        assert result.archive.origin_server == "cms.test"
        assert result.archive.created_at is not None

    def test_backup_made_by_nobody_on_no_server(self):
        """
        The backup leaves most of [meta] out when it has nothing to put there.
        """
        api.create_zip_file("lib:Round:Trip", self.zip_path)
        result = api.load_learning_package_from_path(self.zip_path, package_ref="lib:Round:TripAgain")

        assert result.archive.created_by is None
        assert result.archive.created_by_email is None
        assert result.archive.origin_server is None
        assert snapshot_of(result.learning_package.id) == snapshot_of(self.original.id)

    def test_backup_made_by_a_user_with_no_email(self):
        """
        Django's ``User.email`` defaults to "", and the backup writes it as is.
        """
        no_email_user = User.objects.create_user(username="no_email")
        api.create_zip_file("lib:Round:Trip", self.zip_path, user=no_email_user)

        result = api.load_learning_package_from_path(self.zip_path, user=self.user)

        assert result.archive.created_by == "no_email"
        assert result.archive.created_by_email is None

    def test_second_generation(self):
        """A backup of the restored copy restores to the same thing again."""
        first = api.load_learning_package_from_path(self.zip_path, package_ref="lib:Round:Two", user=self.user)

        second_zip_path = str(Path(self._tmp.name) / "second.zip")
        api.create_zip_file("lib:Round:Two", second_zip_path, user=self.user)
        second = api.load_learning_package_from_path(second_zip_path, package_ref="lib:Round:Three", user=self.user)

        assert snapshot_of(second.learning_package.id) == snapshot_of(self.original.id)
        assert publishing_api.get_publishable_entities(first.learning_package.id).count() == 9
