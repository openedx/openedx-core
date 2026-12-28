"""
Tests for loading validated input into the database.

These run the whole pipeline -- archive, payload, validation, loading -- from a
directory or a zip file on disk, since the point of the loader is what it does
with real input. What they check is what ended up in the database.

The ``library_backup`` fixture is the workhorse here. It is a real archive
produced by the backup side, and several of its quirks are deliberate:

* ``unit1`` has a blank version title, because untitled units are common in
  content imported from courses.
* ``section1-extra-8ca126.toml`` and ``...-extra.toml`` have filenames that don't
  match the entity key inside them, because the backup side hashes filenames to
  avoid collisions.
* Its entities cover every draft/published combination we care about.

The tests for particular situations build small archives of their own.
"""
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.transaction import atomic
from django.test import TestCase

from openedx_content.applets.backup_restore import archive, validation
from openedx_content.applets.backup_restore.errors import LoadError
from openedx_content.applets.backup_restore.loading import Loader
from openedx_content.applets.backup_restore.payload import PayloadExtractor
from openedx_content.applets.backup_restore.results import ArchiveInfo, LoadResult
from openedx_content.applets.backup_restore.schema import CompletePackageInputData, EntityInputData
from openedx_content.applets.backup_restore.validation import ValidatedLearningPackageInput
from openedx_content.applets.collections import api as collections_api
from openedx_content.applets.components import api as components_api
from openedx_content.applets.containers import api as containers_api
from openedx_content.applets.publishing import api as publishing_api
from openedx_content.models_api import (
    ComponentVersionMedia,
    DraftChangeLog,
    LearningPackage,
    PublishableEntity,
    PublishableEntityVersion,
    Published,
    PublishLog,
)
from test_utils.zip_file_utils import folder_to_zip_path

from .helpers import (
    collection_toml,
    component_path,
    component_toml,
    container_toml,
    media_path,
    snapshot_of,
    write_archive,
)

User = get_user_model()

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")
LIBRARY_BACKUP_DIR = os.path.join(FIXTURES_DIR, "library_backup")

LOADED_AT = datetime(2026, 12, 24, 10, 30, tzinfo=timezone.utc)
ENTITY_CREATED = datetime(2026, 4, 8, 15, 22, 12, 780012, tzinfo=timezone.utc)


class LoadingTestCase(TestCase):
    """Base test case for the loading tests."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="lp_user", password="12345")
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self._num_loads = 0

    def new_dir(self) -> Path:
        """A fresh, empty directory to build an archive in."""
        return Path(tempfile.mkdtemp(dir=self.tmp_path))

    def validated(self, archive_path: str) -> ValidatedLearningPackageInput:
        """
        Read and validate an archive, which has to be a directory.

        A directory never needs closing, so what this returns stays usable.
        """
        with archive.open_archive(archive_path) as fs:
            validated_input = validation.validate(PayloadExtractor(fs).extract())
        assert validated_input.errors == []
        return validated_input

    def load(self, archive_path: str, package_ref: str | None = None) -> LoadResult:
        """
        Run an archive (a directory or a zip file) through the whole pipeline.
        """
        self._num_loads += 1
        package_ref = package_ref or f"lib:Restored:Load{self._num_loads}"

        with archive.open_archive(archive_path) as fs:
            validated_input = validation.validate(PayloadExtractor(fs).extract())
            assert validated_input.errors == []
            loader = Loader(validated_input)

            # Whoever calls the loader is expected to create the package and
            # the load in one transaction, so that a failure leaves nothing.
            with atomic():
                learning_package = publishing_api.create_learning_package(package_ref, "Restored")
                target = Loader.Target(
                    learning_package=learning_package,
                    user_id=self.user.id,
                    loaded_at=LOADED_AT,
                )
                return loader.load_into(target)

    def load_files(self, files: dict) -> LoadResult:
        """Build a small archive from ``files`` and load it."""
        return self.load(write_archive(self.new_dir(), files))

    def entity(self, result: LoadResult, entity_ref: str) -> PublishableEntity:
        return publishing_api.get_publishable_entities(result.learning_package.id).get(entity_ref=entity_ref)

    def version_nums(self, entity: PublishableEntity) -> tuple[int | None, int | None]:
        """The (draft, published) version numbers of an entity."""
        draft = publishing_api.get_draft_version(entity)
        published = publishing_api.get_published_version(entity)
        return (
            draft.version_num if draft else None,
            published.version_num if published else None,
        )

    def media_of(self, entity: PublishableEntity, version_num: int) -> dict:
        """The media of one version of a Component, as {path: Media}."""
        version = PublishableEntityVersion.objects.get(entity=entity, version_num=version_num)
        return {
            cvm.path: cvm.media
            for cvm in ComponentVersionMedia.objects.filter(component_version=version.componentversion)
        }


class LoadResultTest(LoadingTestCase):
    """What the loader reports back."""

    def test_result(self):
        result = self.load(LIBRARY_BACKUP_DIR, package_ref="lib-xx:WGU:LIB_C001")

        assert result.learning_package == LearningPackage.objects.get(package_ref="lib-xx:WGU:LIB_C001")
        assert result.num_components == 7
        assert result.num_collections == 1
        assert result.num_containers_by_type == {"section": 1, "subsection": 1, "unit": 1}
        assert result.num_containers == 3

    def test_archive_info(self):
        result = self.load(LIBRARY_BACKUP_DIR)

        assert result.archive == ArchiveInfo(
            # The ref that the archive claims, not the one we loaded it under.
            package_ref="lib:WGU:LIB_C001",
            format_version=1,
            created_at=datetime(2025, 10, 5, 18, 23, 45, 180535, tzinfo=timezone.utc),
            created_by="lp_user",
            created_by_email="lp_user@example.com",
            origin_server="cms.test",
        )

    def test_container_types_that_are_not_there_are_left_out(self):
        result = self.load_files({
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: []}),
        })

        assert result.num_containers_by_type == {"unit": 1}
        assert result.num_components == 0
        assert result.num_collections == 0

    def test_empty_archive(self):
        """A package.toml and nothing else is a perfectly good empty library."""
        result = self.load_files({})

        assert result.num_containers == 0
        assert snapshot_of(result.learning_package.id) == {"entities": {}, "collections": {}}


class LoadLibraryBackupTest(LoadingTestCase):
    """Verifies what actually landed in the database for a real archive."""

    def setUp(self):
        super().setUp()
        self.result = self.load(LIBRARY_BACKUP_DIR)
        self.lp = self.result.learning_package

    def test_containers(self):
        """Verify the containers and their versions were restored correctly."""
        container_qs = containers_api.get_containers(learning_package_id=self.lp.id)
        expected = {
            # entity_ref: (type, draft version, published version)
            "unit1-b7eafb": ("unit", 2, 2),
            "subsection1-48afa3": ("subsection", 2, None),
            "section1-8ca126": ("section", 2, None),
        }
        assert {c.entity_ref for c in container_qs} == set(expected)

        for container in container_qs:
            container_type, draft_num, published_num = expected[container.entity_ref]
            assert containers_api.get_container_type_code_of(container) == container_type
            assert container.created_by == self.user
            assert self.version_nums(container.publishable_entity) == (draft_num, published_num)

    def test_components(self):
        """
        Verify the components and their versions were restored correctly.

        The version numbers here are the interesting part: they cover draft ==
        published, draft ahead of published, and never-published.
        """
        expected = {
            # entity_ref: (component type, draft version, published version)
            "xblock.v1:drag-and-drop-v2:4d1b2fac-8b30-42fb-872d-6b10ab580b27":
                ("drag-and-drop-v2", 2, None),
            "xblock.v1:html:e32d5479-9492-41f6-9222-550a7346bc37": ("html", 5, 4),
            "xblock.v1:openassessment:1ee38208-a585-4455-a27e-4930aa541f53":
                ("openassessment", 2, None),
            "xblock.v1:problem:256739e8-c2df-4ced-bd10-8156f6cfa90b": ("problem", 2, None),
            "xblock.v1:survey:6681da3f-b056-4c6e-a8f9-040967907471": ("survey", 1, None),
            "xblock.v1:video:22601ebd-9da8-430b-9778-cfe059a98568": ("video", 3, None),
            "xblock.v1:html:c22b9f97-f1e9-4e8f-87f0-d5a3c26083e2": ("html", 2, 2),
        }
        component_qs = components_api.get_components(self.lp.id)
        assert {c.entity_ref for c in component_qs} == set(expected)

        for component in component_qs:
            type_name, draft_num, published_num = expected[component.entity_ref]
            assert component.component_type.name == type_name
            assert component.component_type.namespace == "xblock.v1"
            assert component.created_by == self.user
            assert self.version_nums(component.publishable_entity) == (draft_num, published_num)

            draft = publishing_api.get_draft_version(component.publishable_entity)
            assert draft.created_by == self.user

    def test_block_xml_becomes_text_media(self):
        entity = self.entity(
            self.result, "xblock.v1:drag-and-drop-v2:4d1b2fac-8b30-42fb-872d-6b10ab580b27"
        )
        media = self.media_of(entity, 2)

        assert set(media) == {"block.xml"}
        block_xml = media["block.xml"]
        assert "<drag-and-drop-v2" in block_xml.text
        assert not block_xml.has_file
        assert str(block_xml.media_type) == (
            "application/vnd.openedx.xblock.v1.drag-and-drop-v2+xml"
        )

    def test_static_assets_become_file_media(self):
        """
        Static files are carried across as real file-backed Media.

        The html component's v4 and v5 both reference the same static image, so
        this also covers a static asset appearing in more than one version.
        """
        entity = self.entity(self.result, "xblock.v1:html:e32d5479-9492-41f6-9222-550a7346bc37")

        for version_num in (4, 5):
            media = self.media_of(entity, version_num)
            assert set(media) == {"block.xml", "static/me.png"}
            assert media["static/me.png"].has_file
            assert str(media["static/me.png"].media_type) == "image/png"
            assert not media["block.xml"].has_file

        fixture_image = Path(
            LIBRARY_BACKUP_DIR,
            "entities/xblock.v1/html/e32d5479-9492-41f6-9222-550a7346bc37/component_versions/v5/static/me.png",
        )
        assert self.media_of(entity, 5)["static/me.png"].read_file().read() == fixture_image.read_bytes()
        # The two versions share one piece of Media, since the file is the same.
        assert self.media_of(entity, 4)["static/me.png"] == self.media_of(entity, 5)["static/me.png"]

    def test_collections(self):
        """Verify the collections were restored correctly."""
        collections = collections_api.get_collections(self.lp.id)
        assert collections.count() == 1

        collection = collections.first()
        assert collection.title == "Collection test1"
        assert collection.collection_code == "collection-test"
        assert collection.description == ""
        assert collection.created_by == self.user

        assert {entity.entity_ref for entity in collection.entities.all()} == {
            "xblock.v1:html:e32d5479-9492-41f6-9222-550a7346bc37",
            "xblock.v1:problem:256739e8-c2df-4ced-bd10-8156f6cfa90b",
        }

    def test_blank_container_title(self):
        """
        Loading should succeed when a container version has a blank title.

        Blank titles are legal and common -- content imported from courses
        (e.g. via the modulestore migrator) frequently has untitled units, and
        such content can be backed up. Restoring that same archive must work.

        The ``library_backup`` fixture's ``unit1`` deliberately has a blank
        title to exercise this path.
        """
        draft_version = publishing_api.get_draft_version(self.entity(self.result, "unit1-b7eafb"))
        assert draft_version.title == ""

    def test_entity_key_need_not_match_filename(self):
        """
        The key inside the file wins, not the filename.

        The backup side hashes filenames to keep them unique and filesystem-safe,
        so the two routinely differ. Two fixture files are named to make sure we
        don't accidentally start trusting the filename.
        """
        entity_refs = set(
            publishing_api.get_publishable_entities(self.lp.id).values_list("entity_ref", flat=True)
        )
        assert "section1-8ca126" in entity_refs
        assert "section1-extra-8ca126" not in entity_refs
        assert "xblock.v1:html:c22b9f97-f1e9-4e8f-87f0-d5a3c26083e2" in entity_refs

    def test_change_logs(self):
        """
        A load is recorded as two sets of draft changes around one publish.

        The first set creates everything and leaves the drafts at what's about
        to be published. The second moves the drafts to where they belong, and
        is dated a moment later so that the history reads in the right order.
        """
        draft_logs = list(DraftChangeLog.objects.filter(learning_package=self.lp).order_by("changed_at"))
        publish_log = PublishLog.objects.get(learning_package=self.lp)

        assert [log.changed_at for log in draft_logs] == [LOADED_AT, LOADED_AT + timedelta(seconds=1)]
        assert [log.changed_by for log in draft_logs] == [self.user, self.user]
        assert publish_log.published_at == LOADED_AT
        assert publish_log.published_by == self.user
        assert publish_log.message == "Restore from backup."

        # Only the three things that had a published version were published.
        assert publish_log.records.count() == 3


class ArchiveKindTest(LoadingTestCase):
    """
    What gets loaded must not depend on how the archive was packaged.
    """

    def setUp(self):
        super().setUp()
        self.from_dir = snapshot_of(self.load(LIBRARY_BACKUP_DIR).learning_package.id)
        assert len(self.from_dir["entities"]) == 10

    def test_zip_file(self):
        """This is what people actually upload, so it had better be the same."""
        zip_path = folder_to_zip_path(LIBRARY_BACKUP_DIR, str(self.new_dir()))

        assert snapshot_of(self.load(zip_path).learning_package.id) == self.from_dir

    def test_wrapper_folder_in_a_zip_file(self):
        """
        ``zip -r MyLib.zip MyLib`` compresses the folder rather than its contents.

        This also covers static files. The paths that point to them were
        written relative to the folder we found package.toml in, so if the
        loader were handed the filesystem for the whole archive instead, the
        images would be missing from archives like this one and no others.
        """
        zip_path = folder_to_zip_path(LIBRARY_BACKUP_DIR, str(self.new_dir()), prefix="MyLib/")

        assert snapshot_of(self.load(zip_path).learning_package.id) == self.from_dir

    def test_wrapper_folder_in_a_directory(self):
        wrapper_dir = self.new_dir()
        shutil.copytree(LIBRARY_BACKUP_DIR, wrapper_dir / "MyLib")

        assert snapshot_of(self.load(str(wrapper_dir)).learning_package.id) == self.from_dir

    def test_macos_style_zip(self):
        """A zip made with Finder's "Compress" carries __MACOSX and .DS_Store."""
        zip_path = folder_to_zip_path(
            LIBRARY_BACKUP_DIR,
            str(self.new_dir()),
            prefix="MyLib/",
            extra_names=("__MACOSX/._MyLib", ".DS_Store"),
        )

        assert snapshot_of(self.load(zip_path).learning_package.id) == self.from_dir


class EntityFieldsTest(LoadingTestCase):
    """The fields of an entity come from the archive."""

    def test_can_stand_alone(self):
        result = self.load_files({
            component_path("alone"): component_toml("alone"),
            component_path("not-alone"): component_toml("not-alone", can_stand_alone=False),
            "entities/unit-alone.toml": container_toml("unit-alone", "unit", {1: []}),
            "entities/unit-not-alone.toml": container_toml("unit-not-alone", "unit", {1: []}, can_stand_alone=False),
        })

        assert self.entity(result, "xblock.v1:html:alone").can_stand_alone is True
        assert self.entity(result, "xblock.v1:html:not-alone").can_stand_alone is False
        assert self.entity(result, "unit-alone").can_stand_alone is True
        assert self.entity(result, "unit-not-alone").can_stand_alone is False

    def test_created(self):
        """
        An entity keeps the creation time that the archive has for it.

        The archive doesn't say when each version was created, so those are
        given the time of the load.
        """
        result = self.load_files({
            component_path("intro"): component_toml("intro", created="2020-02-02T02:02:02Z"),
            "entities/unit-1.toml": container_toml(
                "unit-1", "unit", {1: ["xblock.v1:html:intro"]}, created="2021-03-03T03:03:03Z"
            ),
        })

        component_entity = self.entity(result, "xblock.v1:html:intro")
        unit_entity = self.entity(result, "unit-1")
        assert component_entity.created == datetime(2020, 2, 2, 2, 2, 2, tzinfo=timezone.utc)
        assert unit_entity.created == datetime(2021, 3, 3, 3, 3, 3, tzinfo=timezone.utc)

        for entity in (component_entity, unit_entity):
            assert publishing_api.get_draft_version(entity).created == LOADED_AT

    def test_titles(self):
        result = self.load_files({
            component_path("intro"): component_toml("intro", versions=(2, 1), draft=2, published=1),
        })
        entity = self.entity(result, "xblock.v1:html:intro")

        assert publishing_api.get_draft_version(entity).title == "intro v2"
        assert publishing_api.get_published_version(entity).title == "intro v1"


class DraftAndPublishedTest(LoadingTestCase):
    """
    Every combination of draft and published versions comes back as it was.
    """

    def _load_component(self, **toml_kwargs) -> PublishableEntity:
        result = self.load_files({component_path("intro"): component_toml("intro", **toml_kwargs)})
        return self.entity(result, "xblock.v1:html:intro")

    def test_published_with_no_changes_since(self):
        entity = self._load_component(versions=(1,), draft=1, published=1)
        assert self.version_nums(entity) == (1, 1)

    def test_published_with_changes_since(self):
        entity = self._load_component(versions=(2, 1), draft=2, published=1)
        assert self.version_nums(entity) == (2, 1)

    def test_never_published(self):
        """There must be no record of it ever having been published."""
        entity = self._load_component(versions=(1,), draft=1, published=None)

        assert self.version_nums(entity) == (1, None)
        assert not Published.objects.filter(entity=entity).exists()
        assert not PublishLog.objects.filter(records__entity=entity).exists()

    def test_draft_deleted_after_publishing(self):
        """
        Something that was published, and then deleted, but not published since.

        It's still live for learners, and it has to stay deleted for authors.
        """
        entity = self._load_component(versions=(1,), draft=None, published=1)
        assert self.version_nums(entity) == (None, 1)

    def test_created_and_deleted_without_publishing(self):
        entity = self._load_component(versions=(1,), draft=None, published=None)

        assert self.version_nums(entity) == (None, None)
        assert PublishableEntityVersion.objects.filter(entity=entity).count() == 1

    def test_draft_behind_published(self):
        """A draft that was reverted to an older version after publishing."""
        entity = self._load_component(versions=(2, 1), draft=1, published=2)
        assert self.version_nums(entity) == (1, 2)

    def test_every_version_in_the_archive_is_loaded(self):
        """
        Not only the ones that the draft and published pointers land on.

        Our own backup only writes those two, but an archive can have more.
        """
        entity = self._load_component(versions=(1, 2, 3, 7), draft=7, published=2)

        assert self.version_nums(entity) == (7, 2)
        assert sorted(
            PublishableEntityVersion.objects.filter(entity=entity).values_list("version_num", flat=True)
        ) == [1, 2, 3, 7]

    def test_entity_with_no_versions(self):
        entity = self._load_component(versions=(), draft=None, published=None)

        assert self.version_nums(entity) == (None, None)
        assert not PublishableEntityVersion.objects.filter(entity=entity).exists()

    def test_containers_too(self):
        result = self.load_files({
            component_path("old"): component_toml("old"),
            component_path("new"): component_toml("new", published=None),
            "entities/unit-1.toml": container_toml(
                "unit-1",
                "unit",
                {1: ["xblock.v1:html:old"], 2: ["xblock.v1:html:old", "xblock.v1:html:new"]},
                draft=2,
                published=1,
            ),
            "entities/unit-2.toml": container_toml("unit-2", "unit", {1: []}, draft=None, published=1),
        })
        snapshot = snapshot_of(result.learning_package.id)["entities"]

        assert (snapshot["unit-1"]["draft"], snapshot["unit-1"]["published"]) == (2, 1)
        assert snapshot["unit-1"]["versions"] == {
            1: {"title": "unit-1 v1", "children": ["xblock.v1:html:old"]},
            2: {"title": "unit-1 v2", "children": ["xblock.v1:html:old", "xblock.v1:html:new"]},
        }
        assert (snapshot["unit-2"]["draft"], snapshot["unit-2"]["published"]) == (None, 1)


class ComponentMediaTest(LoadingTestCase):
    """How the media of a Component version is loaded."""

    def test_each_version_has_exactly_its_own_media(self):
        """
        A file that was removed in a later version must not come back.

        Each version in the archive lists everything that it has. So the
        published v1 here has two static files, and the draft v2 has one.
        """
        result = self.load_files({
            component_path("intro"): component_toml("intro", versions=(2, 1), draft=2, published=1),
            media_path("intro", 1, "block.xml"): "<html>One</html>",
            media_path("intro", 1, "static/kept.txt"): "Kept",
            media_path("intro", 1, "static/removed.txt"): "Removed",
            media_path("intro", 2, "block.xml"): "<html>Two</html>",
            media_path("intro", 2, "static/kept.txt"): "Kept",
        })
        entity = self.entity(result, "xblock.v1:html:intro")

        assert set(self.media_of(entity, 1)) == {"block.xml", "static/kept.txt", "static/removed.txt"}
        assert set(self.media_of(entity, 2)) == {"block.xml", "static/kept.txt"}
        assert self.media_of(entity, 2)["block.xml"].text == "<html>Two</html>"

    def test_version_with_no_media(self):
        result = self.load_files({
            component_path("intro"): component_toml("intro", versions=(2, 1), draft=2, published=1),
            media_path("intro", 1, "block.xml"): "<html>One</html>",
        })
        entity = self.entity(result, "xblock.v1:html:intro")

        assert set(self.media_of(entity, 1)) == {"block.xml"}
        assert self.media_of(entity, 2) == {}

    def test_text_beside_the_olx(self):
        result = self.load_files({
            component_path("intro"): component_toml("intro"),
            media_path("intro", 1, "block.xml"): "<html/>",
            media_path("intro", 1, "notes.txt"): "Olá, 世界\r\n",
        })
        notes = self.media_of(self.entity(result, "xblock.v1:html:intro"), 1)["notes.txt"]

        assert notes.text == "Olá, 世界\r\n"
        assert not notes.has_file
        assert str(notes.media_type) == "text/plain"

    def test_file_that_is_not_text_beside_the_olx(self):
        """This used to be a UnicodeDecodeError. Now it's loaded as a file."""
        png_bytes = b"\x89PNG\r\n\x1a\n\xff\xfe\x00"
        result = self.load_files({
            component_path("intro"): component_toml("intro"),
            media_path("intro", 1, "block.xml"): "<html/>",
            media_path("intro", 1, "thumbnail.png"): png_bytes,
        })
        thumbnail = self.media_of(self.entity(result, "xblock.v1:html:intro"), 1)["thumbnail.png"]

        assert thumbnail.has_file
        assert thumbnail.read_file().read() == png_bytes
        assert str(thumbnail.media_type) == "image/png"

    def test_only_the_block_xml_at_the_top_is_olx(self):
        """A static file that happens to have the same name is just a file."""
        result = self.load_files({
            component_path("quiz", "problem"): component_toml("quiz", "problem"),
            media_path("quiz", 1, "block.xml", "problem"): "<problem/>",
            media_path("quiz", 1, "static/block.xml", "problem"): "<something-else/>",
        })
        media = self.media_of(self.entity(result, "xblock.v1:problem:quiz"), 1)

        assert str(media["block.xml"].media_type) == "application/vnd.openedx.xblock.v1.problem+xml"
        assert str(media["static/block.xml"].media_type) in ("application/xml", "text/xml")

    def test_mime_types(self):
        assert Loader.mime_type_for("block.xml", "video") == "application/vnd.openedx.xblock.v1.video+xml"
        assert Loader.mime_type_for("static/figure 1.PNG", "html") == "image/png"
        assert Loader.mime_type_for("static/data.unknown-kind", "html") == "application/octet-stream"
        assert Loader.mime_type_for("static/no_extension", "html") == "application/octet-stream"


class ContainerTest(LoadingTestCase):
    """How Containers and their children are loaded."""

    def test_order_does_not_depend_on_types_or_names(self):
        """
        Children are created before parents, whatever they happen to be called.

        Sorting by key would put this Section first, and its Subsection would
        not be there yet.
        """
        result = self.load_files({
            "entities/aaa-section.toml": container_toml("aaa-section", "section", {1: ["mmm-subsection"]}),
            "entities/mmm-subsection.toml": container_toml("mmm-subsection", "subsection", {1: ["zzz-unit"]}),
            "entities/zzz-unit.toml": container_toml("zzz-unit", "unit", {1: ["xblock.v1:html:intro"]}),
            component_path("intro"): component_toml("intro"),
        })
        snapshot = snapshot_of(result.learning_package.id)["entities"]

        assert snapshot["aaa-section"]["kind"] == "container section"
        assert snapshot["aaa-section"]["versions"][1]["children"] == ["mmm-subsection"]
        assert snapshot["mmm-subsection"]["versions"][1]["children"] == ["zzz-unit"]
        assert snapshot["zzz-unit"]["versions"][1]["children"] == ["xblock.v1:html:intro"]

    def test_child_shared_by_two_containers(self):
        result = self.load_files({
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: ["xblock.v1:html:shared"]}),
            "entities/unit-2.toml": container_toml("unit-2", "unit", {1: ["xblock.v1:html:shared"]}),
            component_path("shared"): component_toml("shared"),
        })
        snapshot = snapshot_of(result.learning_package.id)["entities"]

        assert snapshot["unit-1"]["versions"][1]["children"] == ["xblock.v1:html:shared"]
        assert snapshot["unit-2"]["versions"][1]["children"] == ["xblock.v1:html:shared"]

    def test_children_keep_their_order(self):
        children = [f"xblock.v1:html:{code}" for code in ("c", "a", "d", "b")]
        result = self.load_files({
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: children}),
            **{component_path(code): component_toml(code) for code in ("a", "b", "c", "d")},
        })

        assert snapshot_of(result.learning_package.id)["entities"]["unit-1"]["versions"][1]["children"] == children

    def test_child_that_was_never_published(self):
        """
        A published Container can list a child that has no published version.

        That happens when the child is added to the draft of the Container, and
        the archive holds both the published version and the draft.
        """
        result = self.load_files({
            "entities/unit-1.toml": container_toml(
                "unit-1", "unit", {1: [], 2: ["xblock.v1:html:new"]}, draft=2, published=1
            ),
            component_path("new"): component_toml("new", published=None),
        })

        assert self.version_nums(self.entity(result, "unit-1")) == (2, 1)
        assert self.version_nums(self.entity(result, "xblock.v1:html:new")) == (1, None)


class CollectionTest(LoadingTestCase):
    """How Collections are loaded."""

    def test_members_of_every_kind(self):
        result = self.load_files({
            component_path("intro"): component_toml("intro"),
            component_path("other"): component_toml("other"),
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: ["xblock.v1:html:intro"]}),
            "collections/favorites.toml": collection_toml(
                "favorites", ["unit-1", "xblock.v1:html:intro"], title="My Favorites", description="The best ones."
            ),
            "collections/empty.toml": collection_toml("empty", []),
        })

        assert snapshot_of(result.learning_package.id)["collections"] == {
            "favorites": {
                "title": "My Favorites",
                "description": "The best ones.",
                "entities": ["unit-1", "xblock.v1:html:intro"],
            },
            "empty": {"title": "Empty", "description": "", "entities": []},
        }

    def test_same_collection_code_in_another_package(self):
        """Codes only have to be unique within a Learning Package."""
        files = {"collections/favorites.toml": collection_toml("favorites", [])}

        first = self.load_files(files)
        second = self.load_files(files)

        assert collections_api.get_collection(first.learning_package.id, "favorites")
        assert collections_api.get_collection(second.learning_package.id, "favorites")


class RefusedInputTest(LoadingTestCase):
    """
    Input that validates, and is then refused on its way into the database.

    Validation can't check everything, because some rules are written against
    the models. When one of those turns something away, we want an error that
    says which file is at fault, and nothing left behind.
    """

    def test_child_of_the_wrong_type(self):
        """A Unit can only hold Components, and it's the Unit model that says so."""
        archive_path = write_archive(self.new_dir(), {
            "entities/subsection-1.toml": container_toml("subsection-1", "subsection", {1: []}),
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: ["subsection-1"]}),
            component_path("intro"): component_toml("intro"),
        })

        with self.assertRaises(LoadError) as ctx:
            self.load(archive_path, package_ref="lib:Refused:One")

        assert ctx.exception.path == "entities/unit-1.toml"
        assert ctx.exception.message == (
            'Could not load entity "unit-1": '
            'The entity "subsection-1" cannot be added to a "unit" container.'
        )

        # Everything went back, including the things that loaded without a
        # problem before we got to the Unit.
        assert not LearningPackage.objects.filter(package_ref="lib:Refused:One").exists()
        assert not PublishableEntity.objects.filter(entity_ref="xblock.v1:html:intro").exists()

    def test_component_that_is_refused(self):
        """
        Whatever the reason, the error names the file that the entity came from.

        Validation should leave nothing about a Component for the database to
        object to, so we have to make it object.
        """
        archive_path = write_archive(self.new_dir(), {component_path("intro"): component_toml("intro")})

        with patch.object(components_api, "create_component", side_effect=IntegrityError("Duplicate entry")):
            with self.assertRaises(LoadError) as ctx:
                self.load(archive_path, package_ref="lib:Refused:Two")

        assert ctx.exception.path == "entities/xblock.v1/html/intro.toml"
        assert ctx.exception.message == 'Could not load entity "xblock.v1:html:intro": Duplicate entry'
        assert not LearningPackage.objects.filter(package_ref="lib:Refused:Two").exists()

    def test_collection_that_is_refused(self):
        archive_path = write_archive(self.new_dir(), {
            component_path("intro"): component_toml("intro"),
            "collections/favorites.toml": collection_toml("favorites", ["xblock.v1:html:intro"]),
        })

        refusal = ValidationError(["Not a good title.", "Not a good code."])
        with patch.object(collections_api, "create_collection", side_effect=refusal):
            with self.assertRaises(LoadError) as ctx:
                self.load(archive_path, package_ref="lib:Refused:Three")

        assert ctx.exception.path == "collections/favorites.toml"
        assert ctx.exception.message == 'Could not load collection "favorites": Not a good title. Not a good code.'
        # The Component had been loaded and published by then, and it's gone too.
        assert not LearningPackage.objects.filter(package_ref="lib:Refused:Three").exists()
        assert not PublishableEntity.objects.filter(entity_ref="xblock.v1:html:intro").exists()

    def test_the_database_is_still_usable_afterwards(self):
        """A refused load must not poison the transaction that it was called in."""
        archive_path = write_archive(self.new_dir(), {
            "entities/subsection-1.toml": container_toml("subsection-1", "subsection", {1: []}),
            "entities/unit-1.toml": container_toml("unit-1", "unit", {1: ["subsection-1"]}),
        })
        with self.assertRaises(LoadError):
            self.load(archive_path)

        result = self.load(LIBRARY_BACKUP_DIR)
        assert result.num_components == 7


class LoaderReuseTest(LoadingTestCase):
    """
    One Loader can load its input into more than one Learning Package.

    That's what the target is passed to load_into() for, instead of being given
    to the Loader when it's made.
    """

    def test_two_targets(self):
        """Both copies come out the same, and each in its own package."""
        loader = Loader(self.validated(LIBRARY_BACKUP_DIR))

        snapshots = []
        for package_ref in ("lib:Copy:One", "lib:Copy:Two"):
            learning_package = publishing_api.create_learning_package(package_ref, "Copy")
            target = Loader.Target(learning_package=learning_package, user_id=None, loaded_at=LOADED_AT)
            result = loader.load_into(target)

            assert result.learning_package == learning_package
            snapshots.append(snapshot_of(learning_package.id))

        assert snapshots[0] == snapshots[1]
        assert len(snapshots[0]["entities"]) == 10

    def test_no_user(self):
        """Loads that nobody in particular asked for are recorded that way."""
        loader = Loader(self.validated(LIBRARY_BACKUP_DIR))
        learning_package = publishing_api.create_learning_package("lib:No:User", "No User")
        loader.load_into(Loader.Target(learning_package=learning_package, user_id=None, loaded_at=LOADED_AT))

        for entity in publishing_api.get_publishable_entities(learning_package.id):
            assert entity.created_by is None
        assert PublishLog.objects.get(learning_package=learning_package).published_by is None


class LoaderGuardTest(TestCase):
    """
    The loader's guard rails.

    None of these should be reachable through the public API, because
    validation rejects the input first. They exist so that a future caller who
    skips validation fails loudly, and before anything is written.
    """

    CREATED = datetime(2026, 4, 8, 15, 22, 12, 780012, tzinfo=timezone.utc)

    def _validated(self, entities):
        """Input that claims to have been validated, with no filesystem behind it."""
        data = CompletePackageInputData.model_validate({
            "meta": {"format_version": 1},
            "learning_package": {"key": "lib:Axim:FunLib"},
            "entities": entities,
            "collections": [],
        })
        return ValidatedLearningPackageInput(data=data, fs=None, errors=[])

    def _container(self, key, kind, children):
        return {
            "key": key,
            "created": self.CREATED,
            "container": {kind: {}},
            "versions": [{"version_num": 1, "title": key, "container": {"children": children}}],
        }

    def test_refuses_input_that_failed_validation(self):
        with self.assertRaises(ValueError):
            Loader(ValidatedLearningPackageInput(data=None, fs=None, errors=[]))

    def test_refuses_an_unrecognized_container_type(self):
        with self.assertRaises(containers_api.ContainerImplementationMissingError):
            Loader(self._validated([self._container("chapter-1", "chapter", [])]))

    def test_refuses_containers_that_contain_themselves(self):
        with self.assertRaises(ValueError) as ctx:
            Loader(self._validated([
                self._container("unit-1", "unit", ["unit-2"]),
                self._container("unit-2", "unit", ["unit-1"]),
            ]))
        assert "unit-1, unit-2" in str(ctx.exception)

    def test_entities_are_sorted(self):
        """So that we create things in the same order every time."""
        entities = [
            EntityInputData.model_validate({
                "key": f"xblock.v1:html:{code}",
                "created": self.CREATED,
                "component": {"namespace": "xblock.v1", "type_name": "html", "component_code": code},
            })
            for code in ("b", "c", "a")
        ]
        loader = Loader(self._validated(entities))

        assert [entity.key for entity in loader.component_inputs] == [
            "xblock.v1:html:a", "xblock.v1:html:b", "xblock.v1:html:c",
        ]
