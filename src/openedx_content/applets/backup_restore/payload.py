"""
This module works with the actual files in our backup archive. It is agnostic to
the archive container format that the files are bundled in, e.g. a local file
system directory, a zip file archive, or something more exotic down the line.

The error checking here is for the file format itself, i.e. extracting values
from the TOML files and static assets and assembling them for validation.
"""

from __future__ import annotations

import tomllib

from fsspec import AbstractFileSystem
from fsspec.implementations.dirfs import DirFileSystem

from .errors import FieldsNotInTable, InvalidTOMLError, MissingFileError, TableNotFoundError, UnsupportedFormatError


class PayloadExtractor:
    """
    Extracts files from a file system and generates unvalidated input.

    We scan through the archive and compile Python dictionaries that can be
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
    """
    ROOT_PACKAGE_PATH = "package.toml"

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
