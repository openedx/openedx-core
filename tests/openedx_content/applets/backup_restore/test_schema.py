"""
Tests for the pydantic input models.

IMPORTANT: These models define what we will accept from an archive file, which
means loosening them is easy and tightening them breaks backwards compatibility.
Be very cautious about changing an assertion here -- if an archive validated
yesterday, it needs to validate today.

These tests are strictly for the schema module, and therefore don't need a
database to run.
"""
import re
from datetime import datetime, timezone
from unittest import TestCase

from pydantic import ValidationError

from openedx_content.applets.backup_restore.schema import (
    UNICODE_CODE_PATTERN,
    CollectionInputData,
    CompletePackageInputData,
    ComponentInputData,
    ComponentVersionInputData,
    EntityInputData,
    FileMediaInputData,
    LearningPackageInputData,
    MetaInputData,
    TextMediaInputData,
)
from openedx_django_lib.fields import CODE_REGEX_ASCII, CODE_REGEX_UNICODE

CREATED = datetime(2026, 4, 8, 15, 22, 12, 780012, tzinfo=timezone.utc)


def minimal_package(**overrides) -> dict:
    """The smallest input we consider loadable."""
    return {
        "meta": {"format_version": 1},
        "learning_package": {"key": "lib:Axim:FunLib"},
        "entities": [],
        "collections": [],
        **overrides,
    }


def component_entity(**overrides) -> dict:
    """The smallest Component entity we consider loadable."""
    return {
        "key": "xblock.v1:html:intro",
        "created": CREATED,
        "component": {"namespace": "xblock.v1", "type_name": "html", "component_code": "intro"},
        **overrides,
    }


def container_entity(type_code: str = "unit", **overrides) -> dict:
    """The smallest Container entity we consider loadable."""
    return {
        "key": "unit-1",
        "created": CREATED,
        "container": {type_code: {}},
        **overrides,
    }


def messages_of(ctx) -> str:
    """All of the messages in the ValidationError that an assertRaises caught."""
    return " | ".join(err["msg"] for err in ctx.exception.errors())


class EntityKindTest(TestCase):
    """An entity has to be exactly one of a Component and a Container."""

    def test_component(self):
        entity = EntityInputData.model_validate(component_entity())

        assert entity.component == ComponentInputData(
            namespace="xblock.v1", type_name="html", component_code="intro"
        )
        assert entity.container is None
        assert entity.container_type_code is None

    def test_container(self):
        for type_code in ("unit", "subsection", "section"):
            with self.subTest(type_code=type_code):
                entity = EntityInputData.model_validate(container_entity(type_code))

                assert entity.container_type_code == type_code
                assert entity.component is None

    def test_unknown_container_type_is_kept(self):
        """
        The schema doesn't know which types of Container are installed.

        That's for validation.py to check, so a type we've never heard of has to
        come through here intact for it to be able to say so.
        """
        entity = EntityInputData.model_validate(container_entity("chapter"))
        assert entity.container_type_code == "chapter"

    def test_container_settings_are_kept(self):
        """Whatever a Container type wants to say about itself is passed along."""
        entity = EntityInputData.model_validate(
            container_entity(container={"unit": {"some_future_setting": 3}})
        )
        assert entity.container == {"unit": {"some_future_setting": 3}}

    def test_container_with_two_types(self):
        with self.assertRaises(ValidationError) as ctx:
            EntityInputData.model_validate(container_entity(container={"unit": {}, "section": {}}))

        assert [err["loc"] for err in ctx.exception.errors()] == [("container",)]
        assert "exactly one container type (found: section, unit)" in messages_of(ctx)

    def test_container_with_no_type(self):
        with self.assertRaises(ValidationError) as ctx:
            EntityInputData.model_validate(container_entity(container={}))

        assert "exactly one container type (found: none)" in messages_of(ctx)

    def test_neither_component_nor_container(self):
        with self.assertRaises(ValidationError) as ctx:
            EntityInputData.model_validate({"key": "mystery", "created": CREATED})

        assert "must be either a component or a container" in messages_of(ctx)

    def test_both_component_and_container(self):
        with self.assertRaises(ValidationError) as ctx:
            EntityInputData.model_validate(component_entity(container={"unit": {}}))

        assert "cannot be both a component and a container" in messages_of(ctx)

    def test_container_key_has_to_be_a_code(self):
        """
        A Container's key doubles as its code, which is pickier than a ref.
        """
        for bad_key in ("has spaces", "has/slash", "xblock.v1:unit:colons", "x" * 256):
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(ValidationError) as ctx:
                    EntityInputData.model_validate(container_entity(key=bad_key))
                assert "key of a container" in messages_of(ctx)

    def test_container_key_can_use_any_alphabet(self):
        entity = EntityInputData.model_validate(container_entity(key="unité-1_финал.2"))
        assert entity.key == "unité-1_финал.2"

    def test_component_key_has_to_match_its_type_and_code(self):
        """
        We can't give a Component any entity ref but the one made from these.

        If we accepted a different key, everything else in the archive that
        refers to this Component by its key would end up pointing at nothing.
        """
        with self.assertRaises(ValidationError) as ctx:
            EntityInputData.model_validate(component_entity(key="some-opaque-ref"))

        assert (
            'The key of a component must match its type and code ("xblock.v1:html:intro"), '
            'but this one is "some-opaque-ref"'
        ) in messages_of(ctx)

    def test_component_key_is_compared_after_stripping(self):
        """Whitespace is stripped from every part, so it can't cause a mismatch."""
        entity = EntityInputData.model_validate(component_entity(
            key="  xblock.v1:html:intro  ",
            component={"namespace": " xblock.v1", "type_name": "html ", "component_code": " intro "},
        ))
        assert entity.key == "xblock.v1:html:intro"


class ComponentInputDataTest(TestCase):
    """Tests for the fields that identify a Component."""

    def _component(self, **overrides):
        return ComponentInputData.model_validate(
            {"namespace": "xblock.v1", "type_name": "problem", "component_code": "quiz-1", **overrides}
        )

    def test_whitespace_is_stripped(self):
        component = self._component(namespace=" xblock.v1", component_code="quiz-1 ")

        assert component.namespace == "xblock.v1"
        assert component.component_code == "quiz-1"

    def test_code_can_use_any_alphabet(self):
        assert self._component(component_code="問題_1").component_code == "問題_1"

    def test_code_rejects_what_the_database_would(self):
        for bad_code in ("", "has spaces", "has/slash", "has:colon", "x" * 256):
            with self.subTest(bad_code=bad_code):
                with self.assertRaises(ValidationError) as ctx:
                    self._component(component_code=bad_code)
                assert [err["loc"] for err in ctx.exception.errors()] == [("component_code",)]

    def test_namespace_is_required_to_have_something_in_it(self):
        with self.assertRaises(ValidationError):
            self._component(namespace="  ")

    def test_type_name_can_be_blank(self):
        """The database allows a ComponentType with only a namespace."""
        assert self._component(type_name="").type_name == ""

    def test_type_parts_have_a_length_limit(self):
        for field in ("namespace", "type_name"):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError):
                    self._component(**{field: "x" * 101})


class StringConstraintsTest(TestCase):
    """
    The ref/code constraints have to actually be applied.

    These were declared with a trailing comma at one point, which made them
    tuples rather than StringConstraints, and pydantic silently ignored them.
    """

    def test_collection_key_is_stripped(self):
        collection = CollectionInputData.model_validate(
            {"title": "Difficult Problems", "key": "  difficult-problems  "}
        )
        assert collection.key == "difficult-problems"

    def test_collection_key_rejects_spaces(self):
        with self.assertRaises(ValidationError):
            CollectionInputData.model_validate({"title": "T", "key": "has spaces"})

    def test_collection_key_rejects_slashes(self):
        with self.assertRaises(ValidationError):
            CollectionInputData.model_validate({"title": "T", "key": "has/slash"})

    def test_collection_key_rejects_trailing_newline(self):
        with self.assertRaises(ValidationError):
            CollectionInputData.model_validate({"title": "T", "key": "trailing\nnewline"})

    def test_collection_key_is_ascii_only(self):
        """Unlike Component and Container codes, which can use any alphabet."""
        with self.assertRaises(ValidationError):
            CollectionInputData.model_validate({"title": "T", "key": "collección"})

    def test_collection_key_has_a_length_limit(self):
        CollectionInputData.model_validate({"title": "T", "key": "x" * 255})
        with self.assertRaises(ValidationError):
            CollectionInputData.model_validate({"title": "T", "key": "x" * 256})

    def test_learning_package_key_is_stripped(self):
        lp = LearningPackageInputData.model_validate({"key": "  lib:Axim:FunLib  "})
        assert lp.key == "lib:Axim:FunLib"

    def test_refs_have_a_length_limit(self):
        LearningPackageInputData.model_validate({"key": "x" * 500})
        with self.assertRaises(ValidationError):
            LearningPackageInputData.model_validate({"key": "x" * 501})

    def test_refs_cannot_be_blank(self):
        with self.assertRaises(ValidationError):
            LearningPackageInputData.model_validate({"key": "   "})

    def test_code_patterns_match_the_model_fields(self):
        """
        Our patterns have to agree with the ones that the database enforces.

        We can't import the model fields' patterns, because they end with \\Z
        and pydantic can't turn that into JSON Schema. So we check here that
        they differ in that and nothing else.
        """
        assert CODE_REGEX_UNICODE.pattern == UNICODE_CODE_PATTERN.replace("$", r"\Z")
        assert CODE_REGEX_UNICODE.flags & re.UNICODE

        schema = CollectionInputData.model_json_schema()
        ascii_pattern = schema["properties"]["key"]["pattern"]
        assert CODE_REGEX_ASCII.pattern == ascii_pattern.replace("$", r"\Z")


class MetaInputDataTest(TestCase):
    """Tests for the archive provenance metadata."""

    def test_only_format_version_is_required(self):
        """
        Everything else in [meta] is provenance information we can't trust
        anyway, so an archive that omits it is still loadable.
        """
        meta = MetaInputData.model_validate({"format_version": 1})

        assert meta.format_version == 1
        assert meta.created_by is None
        assert meta.created_by_email is None
        assert meta.created_at is None
        assert meta.origin_server is None

    def test_format_version_is_required(self):
        with self.assertRaises(ValidationError):
            MetaInputData.model_validate({})

    def test_format_version_is_a_number(self):
        """
        Whether it's a version we can read is not for the schema to say.

        That was decided by whatever read the archive, before we got here.
        """
        assert MetaInputData.model_validate({"format_version": 1.1}).format_version == 1.1
        assert MetaInputData.model_validate({"format_version": 7}).format_version == 7

        for not_a_number in ("1", True, None):
            with self.subTest(not_a_number=not_a_number):
                with self.assertRaises(ValidationError):
                    MetaInputData.model_validate({"format_version": not_a_number})

    def test_email_is_not_checked(self):
        """
        An odd-looking address must never be what stops a restore.

        Addresses like these are what people have on test and intranet
        instances, and a stricter validator turns them away.
        """
        for email in ("admin@localhost", "staff@studio.local", "edx@tutor.test", "not-an-email"):
            with self.subTest(email=email):
                meta = MetaInputData.model_validate({"format_version": 1, "created_by_email": email})
                assert meta.created_by_email == email


class LearningPackageInputDataTest(TestCase):
    """Tests for the top-level Learning Package fields."""

    def test_key_is_required(self):
        with self.assertRaises(ValidationError) as ctx:
            LearningPackageInputData.model_validate({"title": "Fun Library"})
        assert [err["loc"] for err in ctx.exception.errors()] == [("key",)]

    def test_title_has_a_default(self):
        lp = LearningPackageInputData.model_validate({"key": "lib:Axim:FunLib"})
        assert lp.title == "Untitled Library"

    def test_blank_title_is_rejected(self):
        with self.assertRaises(ValidationError):
            LearningPackageInputData.model_validate({"key": "lib:A:B", "title": ""})

    def test_title_has_a_length_limit(self):
        with self.assertRaises(ValidationError):
            LearningPackageInputData.model_validate({"key": "lib:A:B", "title": "x" * 501})

    def test_dates_are_optional(self):
        lp = LearningPackageInputData.model_validate({"key": "lib:Axim:FunLib"})
        assert lp.created is None
        assert lp.updated is None

    def test_naive_datetimes_are_rejected(self):
        """We store everything in UTC, so an ambiguous timestamp is an error."""
        with self.assertRaises(ValidationError):
            LearningPackageInputData.model_validate(
                {"key": "lib:A:B", "created": datetime(2026, 4, 8, 15, 22, 12)}
            )


class VersionInputDataTest(TestCase):
    """Tests for entity versions and their draft/published pointers."""

    def _entity_with_version(self, **version_overrides):
        version = {"version_num": 1, "title": "Some Title", **version_overrides}
        return EntityInputData.model_validate(component_entity(versions=[version]))

    def test_blank_title_is_allowed(self):
        """
        Blank titles are legal and common -- content imported from courses (e.g.
        via the modulestore migrator) frequently has untitled units, and such
        content can be backed up. Restoring that same archive must work.
        """
        entity = self._entity_with_version(title="")
        assert entity.versions[0].title == ""

    def test_title_has_a_length_limit(self):
        with self.assertRaises(ValidationError):
            self._entity_with_version(title="x" * 501)

    def test_version_num_must_be_positive(self):
        with self.assertRaises(ValidationError):
            self._entity_with_version(version_num=0)

    def test_draft_and_published_default_to_none(self):
        entity = EntityInputData.model_validate(component_entity())
        assert entity.draft.version_num is None
        assert entity.published.version_num is None

    def test_empty_published_table_means_unpublished(self):
        """
        An entity that has never been published exports an empty
        [entity.published] table rather than omitting it.
        """
        entity = EntityInputData.model_validate(
            component_entity(published={}, draft={"version_num": 2})
        )
        assert entity.published.version_num is None
        assert entity.draft.version_num == 2

    def test_can_stand_alone_defaults_to_true(self):
        assert EntityInputData.model_validate(component_entity()).can_stand_alone is True
        assert EntityInputData.model_validate(component_entity(can_stand_alone=False)).can_stand_alone is False

    def test_container_children(self):
        entity = EntityInputData.model_validate(container_entity(versions=[{
            "version_num": 1,
            "title": "Unit 1",
            "container": {"children": ["xblock.v1:html:intro", "  xblock.v1:problem:quiz-1  "]},
        }]))
        assert entity.versions[0].container.children == ["xblock.v1:html:intro", "xblock.v1:problem:quiz-1"]


class MediaInputDataTest(TestCase):
    """
    Tests for the media of a Component version.

    A piece of media is either text that's right there in the data, or a pointer
    to a file in the archive. The two must never be mistaken for each other.
    """

    def _media_for(self, raw_media):
        return ComponentVersionInputData.model_validate({"media": raw_media}).media

    def test_text(self):
        media = self._media_for({"block.xml": {"text": "<html/>"}})
        assert media == {"block.xml": TextMediaInputData(text="<html/>")}

    def test_file(self):
        media = self._media_for({"static/figure1.png": {"file": "entities/some/path/static/figure1.png"}})
        assert media == {
            "static/figure1.png": FileMediaInputData(file="entities/some/path/static/figure1.png")
        }

    def test_empty_text_is_still_text(self):
        assert self._media_for({"empty.txt": {"text": ""}}) == {"empty.txt": TextMediaInputData(text="")}

    def test_media_defaults_to_none_at_all(self):
        assert ComponentVersionInputData.model_validate({}).media == {}

    def test_cannot_be_both(self):
        with self.assertRaises(ValidationError):
            self._media_for({"block.xml": {"text": "<html/>", "file": "entities/x/block.xml"}})

    def test_has_to_be_one_of_them(self):
        for not_media in ({}, {"data_url": "data:,hello"}, "<html/>", None):
            with self.subTest(not_media=not_media):
                with self.assertRaises(ValidationError):
                    self._media_for({"block.xml": not_media})

    def test_file_needs_a_path(self):
        with self.assertRaises(ValidationError):
            self._media_for({"static/figure1.png": {"file": ""}})

    def test_media_paths_are_relative_and_use_forward_slashes(self):
        """
        These are the paths that the media API would refuse part way through
        a load, so we turn them away here instead.
        """
        for bad_path in ("/block.xml", "static\\figure1.png", "", "   ", "x" * 501):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValidationError):
                    self._media_for({bad_path: {"text": "<html/>"}})

    def test_media_paths_can_have_spaces_and_subdirectories(self):
        media = self._media_for({"static/my figures/figure 1.png": {"file": "some/where.png"}})
        assert list(media) == ["static/my figures/figure 1.png"]


class CompletePackageInputDataTest(TestCase):
    """Tests for validating a whole package document at once."""

    def test_minimal_package(self):
        data = CompletePackageInputData.model_validate(minimal_package())

        assert data.learning_package.key == "lib:Axim:FunLib"
        assert data.entities == []
        assert data.collections == []

    def test_entities_and_collections(self):
        data = CompletePackageInputData.model_validate(minimal_package(
            entities=[component_entity(), container_entity()],
            collections=[{"title": "One", "key": "key-one", "entities": ["unit-1"]}],
        ))

        assert [entity.key for entity in data.entities] == ["xblock.v1:html:intro", "unit-1"]
        assert data.collections[0].entities == ["unit-1"]

    def test_collection_entities_default_to_empty(self):
        raw = minimal_package(collections=[{"title": "One", "key": "key-one"}])
        data = CompletePackageInputData.model_validate(raw)
        assert data.collections[0].entities == []

    def test_duplicate_keys_are_not_this_models_problem(self):
        """
        Two entities or collections with the same key both survive.

        A duplicate is something only validation.py can report well, because it
        wants to name both of the files involved. What matters here is that
        neither copy gets lost on the way there, which is why these are lists
        and not dicts.
        """
        data = CompletePackageInputData.model_validate(minimal_package(
            entities=[
                component_entity(src_path="entities/first.toml"),
                component_entity(src_path="entities/second.toml"),
            ],
            collections=[
                {"title": "One", "key": "same-key", "src_path": "collections/a.toml"},
                {"title": "Two", "key": "same-key", "src_path": "collections/b.toml"},
            ],
        ))

        assert [entity.src_path for entity in data.entities] == ["entities/first.toml", "entities/second.toml"]
        assert [coll.src_path for coll in data.collections] == ["collections/a.toml", "collections/b.toml"]

    def test_src_path_is_optional(self):
        """It's only ever used to build error messages."""
        data = CompletePackageInputData.model_validate(minimal_package(entities=[component_entity()]))

        assert data.entities[0].src_path is None
        assert data.meta.src_path is None
        assert data.learning_package.src_path is None

    def test_missing_meta_reports_against_meta(self):
        raw = minimal_package()
        del raw["meta"]

        with self.assertRaises(ValidationError) as ctx:
            CompletePackageInputData.model_validate(raw)
        assert ("meta",) in [err["loc"] for err in ctx.exception.errors()]

    def test_errors_are_reported_together(self):
        """
        Pydantic collects every problem, which is what lets us show someone
        repairing an archive all of their mistakes at once.
        """
        raw = {"meta": {}, "learning_package": {}, "entities": [{"created": CREATED}], "collections": []}

        with self.assertRaises(ValidationError) as ctx:
            CompletePackageInputData.model_validate(raw)

        locations = {err["loc"] for err in ctx.exception.errors()}
        assert ("meta", "format_version") in locations
        assert ("learning_package", "key") in locations
        assert ("entities", 0, "key") in locations

    def test_json_schema(self):
        """
        We can publish what we accept as JSON Schema.

        This is what somebody who writes archives with their own tools would
        work from, so it has to keep generating without errors.
        """
        schema = CompletePackageInputData.model_json_schema()

        assert set(schema["required"]) == {"meta", "learning_package", "entities", "collections"}
        for model_name in ("EntityInputData", "CollectionInputData", "TextMediaInputData", "FileMediaInputData"):
            assert model_name in schema["$defs"]


class ForwardsCompatibilityTest(TestCase):
    """
    Unrecognized fields are kept rather than dropped.

    Older installs need to load newer archives. We keep the unknown values rather
    than ignoring them so that we can eventually warn about fields that look like
    typos of ones we do know.
    """

    def test_unknown_fields_are_retained(self):
        data = CompletePackageInputData.model_validate(
            minimal_package(
                learning_package={"key": "lib:A:B", "some_future_field": "hello"}
            )
        )
        assert data.learning_package.some_future_field == "hello"

    def test_models_are_frozen(self):
        data = CompletePackageInputData.model_validate(minimal_package())
        with self.assertRaises(ValidationError):
            data.learning_package.title = "Changed"


class BlankMetadataTest(TestCase):
    """
    Blank [meta] values are read as "not supplied".

    The backup side writes ``created_by_email`` unconditionally, and Django's
    ``User.email`` defaults to an empty string, so archives with blank
    provenance fields are routinely produced by our own export.
    """

    def test_blank_email(self):
        meta = MetaInputData.model_validate(
            {"format_version": 1, "created_by_email": ""}
        )
        assert meta.created_by_email is None

    def test_blank_created_by(self):
        meta = MetaInputData.model_validate({"format_version": 1, "created_by": "  "})
        assert meta.created_by is None

    def test_blank_origin_server(self):
        meta = MetaInputData.model_validate({"format_version": 1, "origin_server": ""})
        assert meta.origin_server is None

    def test_real_values_still_come_through(self):
        meta = MetaInputData.model_validate({
            "format_version": 1,
            "created_by": "eddy",
            "created_by_email": "eddy@axim.org",
            "origin_server": "studio.local.openedx.io",
        })
        assert meta.created_by == "eddy"
        assert meta.created_by_email == "eddy@axim.org"
        assert meta.origin_server == "studio.local.openedx.io"
