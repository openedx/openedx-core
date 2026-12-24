"""
Tests for turning extracted archive data into a validated model.

The contract this module has to hold up:

* ``validate`` never raises. Everything it finds goes onto ``.errors``, so that
  someone repairing an archive by hand sees every problem in one pass.
* Errors name the archive file they came from.
* One broken file doesn't stop the others from being checked.
* Every cross-reference that ``loading.py`` relies on is checked here, so that a
  broken archive produces a readable error instead of a traceback from the
  middle of a database write.

These tests are strictly for the validation module, and therefore don't need a
database to run.
"""
from datetime import datetime, timezone
from pathlib import Path
from unittest import TestCase

from fsspec.implementations.dirfs import DirFileSystem

from openedx_content.applets.backup_restore import validation
from openedx_content.applets.backup_restore.errors import (
    ConsistencyError,
    ContainerCycleError,
    DuplicateEntityVersionError,
    DuplicateKeyError,
    InvalidTOMLError,
    MissingEntityVersionError,
    MissingFileError,
    SchemaError,
    UnknownContainerTypeError,
    UnresolvedChildError,
    UnresolvedCollectionMemberError,
)
from openedx_content.applets.backup_restore.payload import PayloadExtractor, UnvalidatedLearningPackageInput
from openedx_content.applets.backup_restore.schema import CompletePackageInputData

FIXTURES_ROOT = Path(__file__).parent / "fixtures"
CREATED = datetime(2026, 4, 8, 15, 22, 12, 780012, tzinfo=timezone.utc)


def component(key: str, **overrides) -> dict:
    """
    Raw data for a Component entity, the way that PayloadExtractor would give it.

    Each entity carries its own key and source file, the same way collections
    do, which is what lets validation report duplicates and attribute errors to
    a file.
    """
    namespace, type_name, component_code = key.split(":")
    return {
        "key": key,
        "src_path": f"entities/{component_code}.toml",
        "can_stand_alone": True,
        "created": CREATED,
        "component": {"namespace": namespace, "type_name": type_name, "component_code": component_code},
        "versions": [],
        **overrides,
    }


def container(key: str, kind: str, **overrides) -> dict:
    """Raw data for a Container entity of the given kind."""
    return {
        "key": key,
        "src_path": f"entities/{key}.toml",
        "can_stand_alone": True,
        "created": CREATED,
        "container": {kind: {}},
        "versions": [],
        **overrides,
    }


def version(version_num: int, children=None, **overrides) -> dict:
    raw = {"version_num": version_num, "title": f"v{version_num}", **overrides}
    if children is not None:
        raw["container"] = {"children": children}
    return raw


def collection(key: str, entities=(), **overrides) -> dict:
    """Raw data for a Collection."""
    return {
        "key": key,
        "title": key.title(),
        "src_path": f"collections/{key}.toml",
        "entities": list(entities),
        **overrides,
    }


def unvalidated(entities=None, collections=None, errors=None, **overrides):
    """Build an UnvalidatedLearningPackageInput without going through files."""
    raw_data = {
        "meta": {"format_version": 1, "src_path": "package.toml"},
        "learning_package": {"key": "lib:Axim:FunLib", "src_path": "package.toml"},
        "entities": entities if entities is not None else [],
        "collections": collections if collections is not None else [],
        **overrides,
    }
    return UnvalidatedLearningPackageInput(
        raw_data=raw_data,
        errors=errors or [],
        # Built the way PayloadExtractor builds it: always a DirFileSystem, whose
        # .path is the wrapper folder inside the archive (or "" if there is none).
        fs=DirFileSystem(path="/", fs=DirFileSystem(FIXTURES_ROOT)),
    )


def validate(*args, **kwargs):
    """Validate the input that ``unvalidated()`` builds from these arguments."""
    return validation.validate(unvalidated(*args, **kwargs))


class ValidateSuccessTest(TestCase):
    """Archives that validate cleanly."""

    def test_minimal_package(self):
        result = validate()

        assert result.errors == []
        assert isinstance(result.data, CompletePackageInputData)
        assert result.data.learning_package.key == "lib:Axim:FunLib"
        assert result.data.meta.format_version == 1
        assert result.data.entities == []
        assert result.data.collections == []

    def test_fs_is_passed_through(self):
        """The loader needs the filesystem later, to read static assets."""
        source = unvalidated()
        result = validation.validate(source)
        assert result.fs is source.fs

    def test_well_formed_container_tree(self):
        result = validate(
            entities=[
                container("section-1", "section", versions=[version(1, ["subsection-1"])]),
                container("subsection-1", "subsection", versions=[version(1, ["unit-1"])]),
                container("unit-1", "unit", versions=[version(1, ["xblock.v1:html:abc"])]),
                component("xblock.v1:html:abc", versions=[version(1)], draft={"version_num": 1}),
            ],
            collections=[collection("everything", ["unit-1", "xblock.v1:html:abc"])],
        )

        assert result.errors == []
        assert [entity.key for entity in result.data.entities] == [
            "section-1", "subsection-1", "unit-1", "xblock.v1:html:abc",
        ]
        assert result.data.collections[0].entities == ["unit-1", "xblock.v1:html:abc"]

    def test_real_archive(self):
        """What comes out of our own extractor validates, with nothing left out."""
        extracted = PayloadExtractor(DirFileSystem(FIXTURES_ROOT / "library_backup")).extract()
        result = validation.validate(extracted)

        assert result.errors == []
        assert len(result.data.entities) == 10
        assert len(result.data.collections) == 1
        assert result.data.learning_package.key == "lib:WGU:LIB_C001"


class ExtractionErrorsCarryThroughTest(TestCase):
    """
    Extraction errors are already BackupRestoreErrors, so they come through as
    themselves -- not flattened into some other error record.
    """

    def test_error_type_and_path_are_preserved(self):
        extraction_error = InvalidTOMLError(
            "Entity", details="bad token", path="entities/broken.toml"
        )
        result = validate(errors=[extraction_error])

        assert result.errors == [extraction_error]
        assert result.errors[0].path == "entities/broken.toml"
        # The rest of the input was fine, but that doesn't make it loadable.
        assert result.data is None

    def test_extraction_errors_are_reported_alongside_schema_errors(self):
        extraction_error = InvalidTOMLError("Entity", details="bad token", path="entities/broken.toml")
        result = validate(
            errors=[extraction_error],
            learning_package={"src_path": "package.toml"},  # also missing its key
        )

        assert [type(err) for err in result.errors] == [InvalidTOMLError, SchemaError]

    def test_unreadable_package_toml_is_reported_once(self):
        """
        If extraction couldn't read package.toml, it has already said so.

        The two parts that come from that file are missing as a result, and
        pointing that out as well would only be noise.
        """
        missing_file = MissingFileError("Root Package", path="package.toml")
        source = UnvalidatedLearningPackageInput(
            raw_data={"entities": [], "collections": []},
            errors=[missing_file],
            fs=DirFileSystem(path="/", fs=DirFileSystem(FIXTURES_ROOT)),
        )
        result = validation.validate(source)

        assert result.errors == [missing_file]
        assert result.data is None

    def test_missing_parts_are_an_error_if_nobody_else_said_so(self):
        """
        We must never report success for input that has no package data.

        Our own extractor always reports a problem when it can't supply these,
        but validation shouldn't depend on that being true of every extractor.
        """
        source = UnvalidatedLearningPackageInput(
            raw_data={"entities": [], "collections": []},
            errors=[],
            fs=DirFileSystem(path="/", fs=DirFileSystem(FIXTURES_ROOT)),
        )
        result = validation.validate(source)

        assert [(type(err), err.location, err.message) for err in result.errors] == [
            (SchemaError, ("meta",), "Field required"),
            (SchemaError, ("learning_package",), "Field required"),
        ]
        assert result.data is None


class SchemaErrorSourceTest(TestCase):
    """
    Schema errors are reported against the file that the data came from.
    """

    def test_learning_package_errors_point_at_package_toml(self):
        result = validate(learning_package={"src_path": "package.toml"})

        assert len(result.errors) == 1
        error = result.errors[0]
        assert isinstance(error, SchemaError)
        assert error.path == "package.toml"
        assert error.location == ("learning_package", "key")

    def test_meta_errors_point_at_package_toml(self):
        result = validate(meta={"format_version": "one", "src_path": "package.toml"})

        assert {(err.path, err.location[:2]) for err in result.errors} == {
            ("package.toml", ("meta", "format_version")),
        }

    def test_entity_errors_point_at_the_entity_file(self):
        result = validate(entities=[
            component("xblock.v1:html:abc", versions=[{"version_num": 1}]),  # no title
        ])

        assert len(result.errors) == 1
        error = result.errors[0]
        assert error.path == "entities/abc.toml"
        # The location is where to look within that file.
        assert error.location == ("versions", 0, "title")

    def test_collection_errors_point_at_the_collection_file(self):
        result = validate(collections=[
            {"key": "has spaces", "title": "Bad Key", "src_path": "collections/bad.toml"},
        ])

        assert len(result.errors) == 1
        assert result.errors[0].path == "collections/bad.toml"
        assert result.errors[0].location == ("key",)

    def test_every_problem_in_a_file_is_reported(self):
        result = validate(entities=[
            component("xblock.v1:html:abc", created="yesterday", versions=[version(0), version(-1)]),
        ])

        assert {err.location for err in result.errors} == {
            ("created",),
            ("versions", 0, "version_num"),
            ("versions", 1, "version_num"),
        }
        assert {err.path for err in result.errors} == {"entities/abc.toml"}

    def test_error_message_includes_path_and_location(self):
        result = validate(learning_package={"src_path": "package.toml"})

        assert str(result.errors[0]) == "package.toml: learning_package.key: Field required"

    def test_errors_from_our_own_validators_read_cleanly(self):
        """
        Pydantic puts "Value error, " in front of these, and we take it off.

        There's no field to point at for this one, so there is no location.
        """
        mystery = component("xblock.v1:html:abc")
        del mystery["component"]
        result = validate(entities=[mystery])

        assert [str(err) for err in result.errors] == [
            "entities/abc.toml: An entity must be either a component or a container",
        ]
        assert result.errors[0].location == ()

    def test_entity_with_no_src_path(self):
        """We do without the path, rather than failing to report the problem."""
        result = validate(entities=[{"key": "xblock.v1:html:abc"}])

        assert result.errors
        assert {err.path for err in result.errors} == {None}
        assert "created: Field required" in [str(err) for err in result.errors]

    def test_src_path_that_is_not_a_string(self):
        result = validate(entities=[component("xblock.v1:html:abc", src_path=5)])

        assert [(err.path, err.location) for err in result.errors] == [(None, ("src_path",))]

    def test_entity_that_is_not_a_table(self):
        result = validate(entities=["just a string"])

        assert len(result.errors) == 1
        assert isinstance(result.errors[0], SchemaError)
        assert result.errors[0].path is None

    def test_entities_that_are_not_a_list(self):
        result = validate(entities={"xblock.v1:html:abc": component("xblock.v1:html:abc")})

        assert [(type(err), err.location) for err in result.errors] == [(SchemaError, ("entities",))]
        assert str(result.errors[0]) == "entities: Input should be a valid list"


class OneBrokenFileTest(TestCase):
    """
    A file that fails schema validation doesn't hide what's wrong elsewhere.

    This is the reason that we validate each part of the input on its own. If
    we validated all of it at once, then a single invalid entity would leave us
    with no model at all, and so with nothing to run the consistency checks on.
    """

    BROKEN = component("xblock.v1:html:broken", versions=[{"version_num": 1}])  # no title

    def test_consistency_checks_still_run_on_the_rest(self):
        result = validate(entities=[
            self.BROKEN,
            container("unit-1", "unit", versions=[version(1, ["xblock.v1:html:missing"])]),
        ])

        assert [type(err) for err in result.errors] == [SchemaError, UnresolvedChildError]
        assert result.data is None

    def test_a_child_that_is_broken_is_not_reported_as_missing(self):
        """
        The broken file is in the archive, so nothing that points to it dangles.

        Saying that it did would send the user looking for a second problem
        that will go away by itself when they fix the first one.
        """
        result = validate(
            entities=[
                self.BROKEN,
                container("unit-1", "unit", versions=[version(1, ["xblock.v1:html:broken"])]),
            ],
            collections=[collection("favorites", ["xblock.v1:html:broken"])],
        )

        assert [type(err) for err in result.errors] == [SchemaError]

    def test_keys_are_compared_the_way_the_schema_reads_them(self):
        """Whitespace around a key is stripped, including on the broken entity."""
        broken = {**self.BROKEN, "key": "  xblock.v1:html:broken\n"}
        result = validate(entities=[
            broken,
            container("unit-1", "unit", versions=[version(1, [" xblock.v1:html:broken "])]),
        ])

        assert [type(err) for err in result.errors] == [SchemaError]

    def test_a_broken_collection_does_not_stop_the_others(self):
        result = validate(collections=[
            {"key": "no-title", "src_path": "collections/no-title.toml"},
            collection("favorites", ["xblock.v1:html:missing"]),
        ])

        assert [type(err) for err in result.errors] == [SchemaError, UnresolvedCollectionMemberError]


class ConsistencyCheckTest(TestCase):
    """
    Cross-references that pydantic can't check, because they span the document.
    """

    def test_unresolved_child(self):
        result = validate(entities=[
            container("unit-1", "unit", versions=[version(1, ["xblock.v1:html:missing"])]),
        ])

        assert len(result.errors) == 1
        error = result.errors[0]
        assert isinstance(error, UnresolvedChildError)
        assert error.path == "entities/unit-1.toml"
        assert "xblock.v1:html:missing" in error.message
        assert result.data is None

    def test_draft_pointing_at_a_missing_version(self):
        result = validate(entities=[
            component("xblock.v1:html:abc", versions=[version(1)], draft={"version_num": 2}),
        ])

        assert len(result.errors) == 1
        assert isinstance(result.errors[0], MissingEntityVersionError)
        assert "[entity.draft]" in result.errors[0].message

    def test_published_pointing_at_a_missing_version(self):
        result = validate(entities=[
            component("xblock.v1:html:abc", versions=[version(1)], published={"version_num": 7}),
        ])

        assert len(result.errors) == 1
        assert isinstance(result.errors[0], MissingEntityVersionError)
        assert "[entity.published]" in result.errors[0].message

    def test_draft_and_published_may_be_absent(self):
        """An entity that was created, never published, and then deleted."""
        result = validate(entities=[component("xblock.v1:html:abc", versions=[version(1)])])
        assert result.errors == []

    def test_entity_with_no_versions(self):
        result = validate(entities=[component("xblock.v1:html:abc")])
        assert result.errors == []

    def test_duplicate_version_num(self):
        result = validate(entities=[
            component("xblock.v1:html:abc", versions=[version(1), version(1), version(2)]),
        ])

        assert len(result.errors) == 1
        assert isinstance(result.errors[0], DuplicateEntityVersionError)
        assert "version 1 more than once" in result.errors[0].message

    def test_installed_container_types(self):
        result = validate(entities=[
            container("unit-1", "unit"),
            container("subsection-1", "subsection"),
            container("section-1", "section"),
        ])
        assert result.errors == []

    def test_unknown_container_type(self):
        result = validate(entities=[container("mystery-1", "chapter")])

        assert len(result.errors) == 1
        error = result.errors[0]
        assert isinstance(error, UnknownContainerTypeError)
        assert error.path == "entities/mystery-1.toml"
        assert '"chapter"' in error.message

    def test_duplicate_entity_keys(self):
        """
        The error is reported against the file that redefines the key.

        ...and it names the file that got there first, so that someone can
        compare the two.
        """
        result = validate(entities=[
            component("xblock.v1:html:abc", src_path="entities/first.toml"),
            component("xblock.v1:html:other"),
            component("xblock.v1:html:abc", src_path="entities/second.toml"),
            component("xblock.v1:html:abc", src_path="entities/third.toml"),
        ])

        assert [(type(err), err.path) for err in result.errors] == [
            (DuplicateKeyError, "entities/second.toml"),
            (DuplicateKeyError, "entities/third.toml"),
        ]
        assert str(result.errors[0]) == (
            'entities/second.toml: Entity "xblock.v1:html:abc" is already defined in entities/first.toml'
        )

    def test_duplicate_collection_keys(self):
        result = validate(collections=[
            collection("favorites", src_path="collections/a.toml"),
            collection("favorites", src_path="collections/b.toml"),
        ])

        assert [str(err) for err in result.errors] == [
            'collections/b.toml: Collection "favorites" is already defined in collections/a.toml',
        ]

    def test_an_entity_and_a_collection_can_share_a_key(self):
        """They are different kinds of thing, and each has its own keys."""
        result = validate(
            entities=[container("unit-1", "unit")],
            collections=[collection("unit-1")],
        )
        assert result.errors == []

    def test_unresolved_collection_member(self):
        result = validate(
            entities=[component("xblock.v1:html:abc")],
            collections=[collection("favorites", ["xblock.v1:html:abc", "xblock.v1:html:missing"])],
        )

        assert len(result.errors) == 1
        error = result.errors[0]
        assert isinstance(error, UnresolvedCollectionMemberError)
        assert error.path == "collections/favorites.toml"
        assert '"xblock.v1:html:missing"' in error.message

    def test_all_problems_are_reported_together(self):
        """Someone repairing an archive should see everything in one pass."""
        result = validate(
            entities=[
                container("mystery-1", "chapter"),
                container("unit-1", "unit", versions=[version(1, ["xblock.v1:html:missing"])]),
                component("xblock.v1:html:abc", versions=[version(1), version(1)], draft={"version_num": 9}),
                component("xblock.v1:html:abc", src_path="entities/copy.toml"),
            ],
            collections=[collection("favorites", ["nowhere"])],
        )

        assert {type(err) for err in result.errors} == {
            DuplicateKeyError,
            UnknownContainerTypeError,
            DuplicateEntityVersionError,
            MissingEntityVersionError,
            UnresolvedChildError,
            UnresolvedCollectionMemberError,
        }
        assert all(isinstance(err, ConsistencyError) for err in result.errors)
        assert result.data is None


class ContainerCycleTest(TestCase):
    """
    A Container can't contain itself, directly or through its children.

    The loader has to create children before their parents, and it would have no
    order to do that in.
    """

    def test_container_that_lists_itself(self):
        result = validate(entities=[
            container("unit-1", "unit", versions=[version(1, ["unit-1"])]),
        ])

        assert [type(err) for err in result.errors] == [ContainerCycleError]
        assert str(result.errors[0]) == 'entities/unit-1.toml: Entity "unit-1" contains itself: unit-1 > unit-1'

    def test_loop_through_several_containers(self):
        result = validate(entities=[
            container("a", "section", versions=[version(1, ["b"])]),
            container("b", "subsection", versions=[version(1, ["c"])]),
            container("c", "unit", versions=[version(1, ["a"])]),
        ])

        assert [type(err) for err in result.errors] == [ContainerCycleError]
        assert result.errors[0].message == 'Entity "a" contains itself: a > b > c > a'

    def test_loop_that_only_exists_across_versions(self):
        """
        No single version has to go around in a loop for there to be one.

        We create every version that's in the archive, so it's enough that one
        version of "a" holds "b" and a different version of "b" holds "a".
        """
        result = validate(entities=[
            container("a", "unit", versions=[version(1, []), version(2, ["b"])]),
            container("b", "unit", versions=[version(1, ["a"]), version(2, [])]),
        ])

        assert [type(err) for err in result.errors] == [ContainerCycleError]

    def test_containers_above_a_loop_are_not_blamed(self):
        """Only the loop itself is named, not everything that holds it."""
        result = validate(entities=[
            container("top", "section", versions=[version(1, ["x"])]),
            container("x", "subsection", versions=[version(1, ["y"])]),
            container("y", "subsection", versions=[version(1, ["x", "xblock.v1:html:abc"])]),
            component("xblock.v1:html:abc"),
        ])

        assert [err.message for err in result.errors] == ['Entity "x" contains itself: x > y > x']
        assert result.errors[0].path == "entities/x.toml"

    def test_shared_children_are_not_a_loop(self):
        """Two Containers holding the same child is a diamond, and that's fine."""
        result = validate(entities=[
            container("top", "section", versions=[version(1, ["left", "right"])]),
            container("left", "subsection", versions=[version(1, ["shared"])]),
            container("right", "subsection", versions=[version(1, ["shared"])]),
            container("shared", "unit", versions=[version(1, ["xblock.v1:html:abc"])]),
            component("xblock.v1:html:abc"),
        ])
        assert result.errors == []

    def test_one_loop_is_reported_at_a_time(self):
        result = validate(entities=[
            container("a", "unit", versions=[version(1, ["a"])]),
            container("b", "unit", versions=[version(1, ["b"])]),
        ])

        assert [err.message for err in result.errors] == ['Entity "a" contains itself: a > a']

    def test_very_deep_nesting(self):
        """
        Nesting that is thousands of levels deep must not make us fall over.

        Nobody would author content like this, but someone could craft an
        archive like it, and the obvious way of walking the tree would run out
        of stack.
        """
        depth = 5_000
        chain = [
            container(f"level-{num}", "unit", versions=[version(1, [f"level-{num + 1}"])])
            for num in range(depth)
        ]
        bottom = container(f"level-{depth}", "unit", versions=[version(1, [])])

        assert validate(entities=[*chain, bottom]).errors == []

        # Now join the bottom back up to the top.
        bottom = container(f"level-{depth}", "unit", versions=[version(1, ["level-0"])])
        result = validate(entities=[*chain, bottom])

        assert [type(err) for err in result.errors] == [ContainerCycleError]
