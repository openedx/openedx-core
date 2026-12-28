"""
This module works with the actual files in our backup archive. It is agnostic to
the archive container format that the files are bundled in, e.g. a local file
system directory, a zip file archive, or something more exotic down the line.

The error checking here is for the file format itself, i.e. extracting values
from the TOML files and static assets and assembling them for validation.
"""

from __future__ import annotations

import posixpath  # Paths inside of an fsspec filesystem always use "/".
import tomllib

import attrs
from fsspec import AbstractFileSystem
from fsspec.implementations.dirfs import DirFileSystem

from .errors import (
    ExtractionError,
    FieldsNotInTable,
    InvalidTOMLError,
    MalformedEntityRefError,
    MissingFileError,
    TableNotFoundError,
    TooManyEntitiesError,
    UnsupportedFormatError,
)


@attrs.define(frozen=True)
class UnvalidatedLearningPackageInput:
    """
    Everything we could pull out of an archive, before validation.

    ``raw_data`` is the assembled document we hand to validation. Its shape is
      that of the ``CompletePackageInputData`` model: "meta", "learning_package",
      "entities" and "collections". The first two are missing if we couldn't
      read them.
    ``errors`` holds anything that stopped us assembling part of it.
    """
    raw_data: dict
    errors: list[ExtractionError]

    # Every path in raw_data and errors is relative to this fs, but the fs
    # itself might be mounted from a subdirectory of the archive. For example,
    # say we have library.zip with a directory tree like:
    #
    #   my-great-library/package.toml
    #   my-great-library/entities
    #   my-great-library/collections
    #
    # In this case:
    #   - Nothing in raw_data or errors has "my-great-library" in it.
    #   - fs operations never use the prefix, e.g. fs.exists("package.toml")
    #   - fs.path == "my-great-library", so we can use this value if needed to
    #     know exactly where the file really came from.
    #
    # In the normal case where package.toml is at the root of the archive,
    # fs.path == "".
    fs: DirFileSystem


class PayloadExtractor:
    """
    Extracts files from a file system and generates unvalidated input.

    We scan through the archive and compile a Python dictionary that can be
    validated against the models in ``schema.py``. This mostly involves reading
    a bunch of TOML-serialized files and copying their contents, with some minor
    data transformations where idiomatic TOML doesn't really give the structure
    we want in our final model.

    The purpose of this abstraction is to later allow different ways to assemble
    the data that we want to do our validation on. By default, this is a bunch
    of TOML files, but folks who have specialized authoring needs may prefer a
    different set of conventions. For instance, the MIT Disciplinary Experts in
    Learning Technology and Applications team prefers to author in a way that
    encodes large parts of the hierarchy (Section -> Subsection -> Unit) in a
    single file, with pointers to certain Components in different files. We are
    not making this fully pluggable yet, but by keeping the payload extraction
    separated from the archive container type (archive.py) on one side, and the
    schema validation rules (validation.py) on the other side, we have the
    flexbility to make the payload handling pluggable later on.

    Errors can happen at this layer, but they are errors related to the
    consistency of the archive payload format itself. So errors that need to be
    checked here are things like:

    * Missing critical files, like package.toml
    * Files that are not valid TOML
    * Files that are missing the table that holds everything we want from them

    Things like missing fields and incorrect field values will be handled at the
    validation step which happens after this. In other words, the only things
    that are errors here are the things that prevent us from handing a part of
    the archive on to validation at all.

    Note that a duplicated entity or collection key is not an error here. Each
    one records the file it came from, and they're kept in lists rather than
    being collapsed into dicts, so a redefinition survives this stage intact for
    validation to reject.
    """
    ROOT_PACKAGE_PATH = "package.toml"

    # The most entities we're willing to read from one archive. This is here to
    # put a bound on the work that a malformed or hostile archive can make us
    # do, and is meant to be far more than any real library or course needs.
    MAX_ENTITIES = 100_000

    def __init__(self, source_fs: AbstractFileSystem):
        """
        Initialize PayloadExtractor and auto-detect the root.

        We expect the top level directory to have a ``package.toml`` file, an
        ``entities`` directory, and a ``collections`` directory. A common error
        when creating an archive is to zip up the parent directory instead. This
        gives us a root that looks like::

          some-folder-name/package.toml
          some-folder-name/entities
          some-folder-name/collections

        This is simple to check for and handle, so we just accept this kind of
        input by wrapping the original source filesystem with a
        ``DirFileSystem`` initialized with whatever the root path should be.

        We wrap unconditionally, even when the archive is laid out correctly, so
        that ``self.fs.path`` is a consistent answer to "what did we treat as
        the root?" -- and so that we don't have to store that answer separately.
        This still works even if ``source_fs`` is another ``DirFileSystem``.
        """
        # Note: We can't pass path="" because of how DirFileSystem is
        # implemented (it will become ``None``, and that will raise errors).
        # Instead, we pass path="/" when things are where they should be at the
        # top level. Confusingly, DirFileSystem will normalize this to "", so
        # if you later query for it, expect self.fs.path == "" for this case.
        self.fs = DirFileSystem(
            path=self.find_archive_root(source_fs), fs=source_fs
        )

    @classmethod
    def find_archive_root(cls, source_fs: AbstractFileSystem) -> str:
        """
        Find the folder to treat as the archive root.

        Returns "/" if the archive's contents are already at the top level, i.e.
        there's no wrapper folder to descend into.

        People often build an archive by compressing a folder rather than that
        folder's contents, e.g. ``zip -r MyLib.zip MyLib/``. The result has a
        single top-level directory with everything (including package.toml)
        inside it. That is a reasonable thing to hand us, so we accept it.

        We only look one level down, and we require that the candidate directory
        actually contains a ``ROOT_PACKAGE_PATH``.

        This function never raises. An archive with no package.toml anywhere
        returns "/", and the missing file is reported later as an extraction
        error, which is where that error belongs. Note that both DirFileSystem
        and ZipFileSystem normalize "/" to "", which makes the wrapper a
        pass-through.
        """
        if source_fs.exists(cls.ROOT_PACKAGE_PATH):
            return "/"

        candidates = [
            entry
            for entry in source_fs.ls("/", detail=False)
            if source_fs.isdir(entry) and source_fs.exists(f"{entry}/{cls.ROOT_PACKAGE_PATH}")
        ]

        # More than one candidate is ambiguous, and guessing would be worse than
        # saying we couldn't find the file.
        if len(candidates) == 1:
            return candidates[0]

        # If we get here, the archive is broken, but we return the top-level
        # anyway and let other error-handling code flag that package.toml is
        # missing.
        return "/"

    def extract(self) -> UnvalidatedLearningPackageInput:
        """
        Read the whole archive, gathering errors rather than raising them.

        The general philosophy here is to always march on and get as much as
        possible, even if we know the upload is doomed. It's better to see all
        the errors for an archive at once, than to see only one error and have
        to go through the upload cycle to see the next issue.
        """
        # The ``unvalidated`` dict will eventually be used to load a
        # ``CompletePackageInputData``, so it needs to match its fields:
        # ``meta``, ``learning_package``, ``entities``, and ``collections``.
        unvalidated: dict = {"entities": [], "collections": []}
        errors: list[ExtractionError] = []

        # Root Package Metadata
        try:
            # We only take the two tables that we know about. If we merged in
            # everything that package.toml has, then a table in it that happened
            # to be called "entities" or "collections" would replace ours.
            root_package_data = self.extract_root_package_data()
            unvalidated["meta"] = root_package_data["meta"]
            unvalidated["learning_package"] = root_package_data["learning_package"]
        except UnsupportedFormatError as err:
            # This is the exception to marching on. If the archive is in a
            # format we don't know, then we don't know how to read the rest of
            # it either, and anything more we said about it would be noise.
            return UnvalidatedLearningPackageInput(raw_data=unvalidated, errors=[err], fs=self.fs)
        except ExtractionError as err:
            errors.append(err)

        # PublishableEntities & versions (components, units, sections, subsections)
        entity_file_paths = self.get_entity_file_paths()
        if len(entity_file_paths) > self.MAX_ENTITIES:
            errors.append(
                TooManyEntitiesError(
                    f"This archive has {len(entity_file_paths)} entities, "
                    f"and the most we can restore is {self.MAX_ENTITIES}."
                )
            )
        else:
            entities_data, entities_errors = self.extract_entities_data(entity_file_paths)
            unvalidated["entities"] = entities_data
            errors.extend(entities_errors)

        # Collections
        for collection_file_path in self.get_collection_file_paths():
            try:
                unvalidated["collections"].append(self.extract_collection_data(collection_file_path))
            except ExtractionError as err:
                errors.append(err)

        return UnvalidatedLearningPackageInput(
            raw_data=unvalidated,
            errors=errors,
            fs=self.fs,
        )

    def extract_root_package_data(self, path: str | None = None) -> dict:
        """
        Extract the "meta" and "learning_package" from the TOML file at path.

        This is a straightforward extraction because we don't have to transform
        the actual fields in the data. We expect to see a TOML file that looks
        something like this:

            [meta]
            format_version = 1
            created_by = "eddy"
            created_by_email = "eddy@axim.org"
            created_at = 2026-03-11T19:20:20.394360Z
            origin_server = "studio.local.openedx.io"

            [learning_package]
            title = "Fun Library"
            key = "lib:Axim:FunLib"
            description = "My very fun library! 🐢"
            created = 2026-02-11T16:32:47.524556Z
            updated = 2026-02-20T16:32:47.524556Z

        The output should look like:

            {
                'meta': {
                    'format_version': 1,
                    'created_by': 'eddy',
                    'created_by_email': 'eddy@axim.org',
                    'created_at': datetime(2026, 3, 11, 19, 20, 20, 394360, tzinfo=timezone.utc),
                    'origin_server': 'studio.local.openedx.io',
                    'src_path': 'package.toml',
                },
                'learning_package': {
                    'title': 'Fun Library',
                    'key': 'lib:Axim:FunLib',
                    'description': 'My very fun library! 🐢',
                    'created': datetime(2026, 2, 11, 16, 32, 47, 524556, tzinfo=timezone.utc),
                    'updated': datetime(2026, 2, 20, 16, 32, 47, 524556, tzinfo=timezone.utc),
                    'src_path': 'package.toml',
                }
            }

        We need to return a Python dict that we get from parsing this. The one
        thing we add is a "src_path" on each of the two tables, recording the
        file they came from, so that validation can name it in an error message.

        Most of this method is error handling. The error checking at this layer
        is minimal, and is mostly focused on making sure that the file exists,
        is parseable, has the two tables we expect it to have, and is in a
        version of the format that we know how to read.

        Note that in any real world usage, we're just reading the default
        ``ROOT_PACKAGE_PATH``. Passing the ``path`` explicitly just makes it
        easier to have test package files with descriptive names for debugging.
        """
        file_description = "Root Package"
        if path is None:
            path = self.ROOT_PACKAGE_PATH

        # Check: Root Package file exists at all.
        if not self.fs.exists(path):
            raise MissingFileError(file_description, path=path)

        root_package_dict = self._load_toml(path, file_description)

        # Check: Don't allow top-level fields outside a [table]
        self._check_all_fields_in_tables(root_package_dict, file_description, path)

        # Check: The "[meta]" and "[learning_package]" tables are mandatory
        meta = self._get_table(root_package_dict, "meta", file_description, path)
        learning_package = self._get_table(root_package_dict, "learning_package", file_description, path)

        # Check: We only support format_version 1, and don't know what to do
        # with anything higher. This leaves us some wiggle-room to declare a 1.x
        # version that is backwards compatible, i.e. it will reject 2 and
        # higher, but accept 1.1, 1.2, etc.
        #
        # This is the one place that decides which versions we can read. That's
        # deliberate: it is this class that knows how to read them.
        format_version = meta.get("format_version")
        if (
            # A bool is not a number, even though Python thinks that it is.
            isinstance(format_version, bool)
            or not isinstance(format_version, (int, float))
            or not 1 <= format_version < 2
        ):
            raise UnsupportedFormatError(
                f"Format version {format_version} is unsupported (only 1 is supported).",
                path=path,
            )

        meta["src_path"] = path
        learning_package["src_path"] = path

        return root_package_dict

    def get_entity_file_paths(self) -> list[str]:
        """
        Find all the PublishableEntity TOML file paths in our archive.

        We expect our entity TOML files to be in the entities directory, but we
        have two categories right now:

        * Component TOML: entities/xblock.v1/{component_type}/{component_code}
        * Container TOML: entities/{entity_ref}

        This method looks for TOML files in entities/ or any of its subdirs. We
        only exclude matches inside the component_version data, to make sure
        that we don't accidentally match media files in the unlikely event where
        people have TOML files as static assets.
        """
        paths = [
            path
            for path in self.fs.glob("entities/**/*.toml")
            # Filter out TOML files that are in component media, e.g. static assets:
            if "/component_versions/" not in path
        ]
        return sorted(paths)  # Make the ordering deterministic.

    def extract_entities_data(self, paths: list[str]) -> tuple[list[dict], list[ExtractionError]]:
        """
        Extract every entity file, collecting errors instead of raising them.

        Returns an ``(entities_data, errors)`` tuple, where entities_data is a
        list in the same order as ``paths``.
        """
        entities_data: list[dict] = []
        errors: list[ExtractionError] = []
        for entity_file_path in paths:
            try:
                entities_data.append(self.extract_entity_data(entity_file_path))
            except ExtractionError as err:
                errors.append(err)

        return entities_data, errors

    def extract_entity_data(self, path: str) -> dict:
        """
        This extracts raw entity data from an Entity TOML file.

        PublishableEntities can be both Components (XBlock problems, videos,
        etc.), as well as Containers like Units, Subsections, and Sections. Some
        sample TOML:

            [entity]
            can_stand_alone = true
            key = "section-9-ac4b9f"
            created = 2026-04-08T15:22:12.780012Z

            [entity.draft]
            version_num = 2

            [entity.published]
            version_num = 1

            [entity.container.section]

            # ### Versions

            [[version]]
            title = "Section 9"
            version_num = 2

            [version.container]
            children = ["week-7-e73782", "subsection-001-e4bbe5"]

            [[version]]
            title = "Section 9"
            version_num = 1

            [version.container]
            children = ["week-7-e73782"]

        We return a dict that would look like:

        {
            'key': 'section-9-ac4b9f',
            'src_path': 'entities/section-9-ac4b9f.toml',
            'can_stand_alone': True,
            'created': datetime(2026, 4, 8, 15, 22, 12, 780012, tzinfo=timezone.utc),
            'draft': {
                'version_num': 2
            },
            'published': {
                'version_num': 1
            },
            'container': {
                'section': {}
            },
            'versions': [
                {
                    'title': 'Section 9',
                    'version_num': 2,
                    'container': {
                        'children': [
                            'week-7-e73782',
                            'subsection-001-e4bbe5'
                        ]
                    }
                },
                {
                    'title': 'Section 9',
                    'version_num': 1,
                    'container': {
                        'children': [
                            'week-7-e73782'
                        ]
                    }
                }
            ]
        }

        Note some key differences:

        1. The "entity" table elements have been popped out to the top level.
        2. The "version" list has been renamed to "versions" to feel more
           natural.
        3. A "src_path" has been added, recording the file this came from, so
           that validation can name it in an error message.

        A Component gets two more things that are not in its TOML file:

        4. A "component" entry that says what type of Component it is. See
           ``_add_component_identity()``.
        5. A "component" entry in each of its versions, holding the media that
           we found for that version. See ``_add_component_version_media()``.
        """
        file_description = "Entity"

        entity_root_dict = self._load_toml(path, file_description)

        # Check: Don't allow top-level fields outside a [table]
        self._check_all_fields_in_tables(entity_root_dict, file_description, path)

        # Check: Does it define a top level "[entity]" table? Note that this can
        # pass if they define a sub-table like "[entity.draft]", since the
        # existence of "[entity]" is implicit in that case. If we get that far,
        # rely on catching it at the validation step (i.e. after payload
        # extraction).
        entity = self._get_table(entity_root_dict, "entity", file_description, path)

        # Note that we don't check for a missing "key" here. It's a required
        # field on EntityInputData, so validation reports it, in the same way it
        # does for a Collection with no key.
        entity["src_path"] = path

        self._add_component_identity(entity, path)

        # Note case difference: we're renaming "version" in the TOML to
        # "versions" in the data dict we're assembling.
        versions = entity_root_dict.get("version", [])
        entity["versions"] = versions

        # If this isn't a list of tables, then someone wrote something like
        # [version] where they meant [[version]]. Validation will say so. All we
        # have to do here is to not trip over it.
        if isinstance(versions, list):
            for version in versions:
                if isinstance(version, dict):
                    self._add_component_version_media(version, path)

        return entity

    def get_collection_file_paths(self) -> list[str]:
        """
        Find all the Collection TOML file paths in our archive.
        """
        return sorted(self.fs.glob("collections/*.toml"))

    def extract_collection_data(self, path: str) -> dict:
        """
        Extract the contents of a single Collection TOML file.

        We record the source path on the way out, so that validation can name
        the file in an error message.
        """
        file_description = "Collection"

        collection_root_dict = self._load_toml(path, file_description)

        self._check_all_fields_in_tables(collection_root_dict, file_description, path)

        collection_data = self._get_table(collection_root_dict, "collection", file_description, path)
        collection_data["src_path"] = path

        return collection_data

    @staticmethod
    def _add_component_identity(entity: dict, path: str) -> None:
        """
        Work out whether an entity is a Component, and of what type.

        A v1 archive only says so indirectly. A Container has an
        "[entity.container.{type}]" table, and anything without one is a
        Component, whose type is the first two parts of its key. For example, a
        key of "xblock.v1:problem:my_example" is a Component with the code
        "my_example", of the type that has the namespace "xblock.v1" and the
        name "problem".

        It is safe to assume that the key of every Component in a v1 archive can
        be taken apart like this, but please do not rely on that anywhere else.
        The format of an entity's key is only a convention, and a later version
        of the archive format will state the type outright. That is why this
        knowledge is kept here, and why everything after this stage is handed
        the answer rather than the key to work it out from.
        """
        if "container" in entity or "component" in entity:
            return

        key = entity.get("key")
        if not isinstance(key, str):
            return  # Validation will report that the key is missing.

        key_parts = key.split(":")
        if len(key_parts) != 3:
            raise MalformedEntityRefError(
                f'Cannot tell what kind of entity "{key}" is. A container has to declare its type, '
                'e.g. [entity.container.unit], and a component has to have a key of the form '
                '"{namespace}:{type}:{code}".',
                path=path,
            )

        namespace, type_name, component_code = key_parts
        entity["component"] = {
            "namespace": namespace,
            "type_name": type_name,
            "component_code": component_code,
        }

    def _add_component_version_media(self, version: dict, entity_path: str) -> None:
        """
        Attach a Component version's media, if this version has any on disk.

        The media for a version of the Component defined in "some/place.toml" is
        every file under "some/place/component_versions/v{version_num}/". We
        record each one under its path relative to that directory, e.g.
        "block.xml" or "static/figure1.png", as one of:

        * ``{"text": "<problem>..."}``, with the text itself, or
        * ``{"file": "some/place/component_versions/v2/static/figure1.png"}``,
          a pointer back into the archive, so that we don't hold binary files in
          memory.

        Anything under "static/" is a pointer, and we don't read it here.
        Anything else is text if it can be, since that's where a Component keeps
        the things that define it, like the OLX of an XBlock.

        Do our best to put together entity version data (and component version
        data), but don't worry about validating the results (that can happen
        during the validation step).
        """
        version_num = version.get("version_num")

        # We're about to put version_num into a path, so make sure that it's
        # nothing but a number first. Validation will report anything else.
        if isinstance(version_num, bool) or not isinstance(version_num, int):
            return

        comp_ver_dir = posixpath.join(
            posixpath.splitext(entity_path)[0],
            "component_versions",
            f"v{version_num}",
        )
        if not self.fs.isdir(comp_ver_dir):
            return

        media = {}
        for media_path in sorted(self.fs.find(comp_ver_dir)):
            rel_path = posixpath.relpath(media_path, comp_ver_dir)
            if rel_path.startswith("static/"):
                media[rel_path] = {"file": media_path}
            else:
                media[rel_path] = self._read_inline_media(media_path)

        version["component"] = {"media": media}

    def _read_inline_media(self, media_path: str) -> dict:
        """
        Read a media file as text, or point to it if it isn't text.

        We decode the bytes ourselves instead of opening the file in text mode,
        because text mode would use whatever encoding this machine defaults to
        and would rewrite the line endings.
        """
        try:
            return {"text": self.fs.read_bytes(media_path).decode("utf-8")}
        except UnicodeDecodeError:
            return {"file": media_path}

    def _load_toml(self, path: str, file_description: str) -> dict:
        """
        Parse the TOML file at ``path``, or raise InvalidTOMLError.
        """
        with self.fs.open(path, "rb") as toml_file:
            try:
                return tomllib.load(toml_file)
            except (tomllib.TOMLDecodeError, UnicodeDecodeError) as dec_err:
                raise InvalidTOMLError(
                    file_description, details=str(dec_err), path=path
                ) from dec_err

    @staticmethod
    def _get_table(data: dict, table: str, file_description: str, path: str) -> dict:
        """
        Return the top-level ``table`` of a parsed file, or raise an error.

        It has to actually be a table. A file can also get past the check for
        loose fields by declaring an array of tables with the name we're looking
        for, which is an easy mistake to make: ``[[meta]]`` instead of
        ``[meta]``.
        """
        table_data = data.get(table)
        if not isinstance(table_data, dict):
            raise TableNotFoundError(file_description, table=table, path=path)
        return table_data

    @staticmethod
    def _check_all_fields_in_tables(data: dict, file_description: str, path: str):
        """
        Raise an error if fields are declared outside of a table.

        The convention for our TOML files is that keys are always in a table, so if
        it's *not* in a table, that's likely an omission/error that might otherwise
        be difficult to catch because they'd be "missing" from the place they're
        supposed to be in the parsed data structure, but that wouldn't be obvious to
        someone editing the files by hand.
        """
        fields_outside_of_tables = [
            field
            for field, val in data.items()
            if not isinstance(val, dict) and not isinstance(val, list)
        ]
        if fields_outside_of_tables:
            raise FieldsNotInTable(
                file_description, fields=fields_outside_of_tables, path=path
            )
