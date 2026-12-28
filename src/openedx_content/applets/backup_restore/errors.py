"""
Errors raised while restoring a Learning Package from an archive.

Everything that the restore pipeline raises descends from
:class:`BackupRestoreError`, so callers that don't care about the specifics can
catch a single type. The subclasses exist to give useful debug output and to let
tests assert on a specific failure rather than on message text.

The hierarchy is grouped by the pipeline stage that detects the problem:

* :class:`ArchiveNotReadableError` -- ``archive.py``, we can't open the thing at
  all.
* :class:`ExtractionError` -- ``payload.py``, the archive's files are malformed
  in a way that stops us assembling the input document (unparseable TOML,
  missing mandatory files or tables, an entity we can't tell the type of).
* :class:`SchemaError` -- ``validation.py``, a field failed pydantic validation.
* :class:`ConsistencyError` -- ``validation.py``, a cross-reference check that
  pydantic can't express (e.g. a container pointing at a child that isn't in the
  archive).
* :class:`LoadError` -- ``loading.py``, the archive passed validation, but
  something in it was refused when we tried to save it.

:class:`RestoreFailedError` is the aggregate that the public API raises when an
archive doesn't validate. It holds all of the individual errors found during a
single restore attempt.
"""
from __future__ import annotations


class BackupRestoreError(Exception):
    """
    Base class for every error the restore pipeline raises.

    Args:
        message: Human-readable description of what went wrong.
        path: Archive-relative path of the file the problem was found in, e.g.
            ``"entities/unit1-b7eafb.toml"``. ``None`` when the error isn't
            attributable to a particular file.
    """

    def __init__(self, message: str, path: str | None = None):
        super().__init__(message)
        self.message = message
        self.path = path

    def __str__(self) -> str:
        return f"{self.path}: {self.message}" if self.path else self.message


class ArchiveNotReadableError(BackupRestoreError):
    """
    We could not read the archive at all.

    Either it isn't something we know how to open (it's neither a directory nor
    a zip file), or it's a zip file that turned out to be corrupt. Here,
    ``path`` is the location of the archive itself, as the caller gave it to us.
    """


# --- Extraction Errors (payload.py) ---


class ExtractionError(BackupRestoreError):
    """
    Any error during the extraction process.

    At the moment, any error is fatal. The point of the different errors is to
    provide useful debug logging and to let us write tests that look for
    specific errors.
    """


class InvalidTOMLError(ExtractionError):
    """A file that should be TOML can't be parsed as TOML."""

    def __init__(self, file_description: str, details: str, path: str):
        message = f"Cannot decode TOML for {file_description}: {details}"
        super().__init__(message, path=path)


class TableNotFoundError(ExtractionError):
    """A file doesn't have a table that we require it to have."""

    def __init__(self, file_description: str, table: str, path: str):
        self.table = table
        message = f"Table [{table}] not found in {file_description}."
        super().__init__(message, path=path)


class FieldsNotInTable(ExtractionError):
    """A file has fields at its top level, where we only expect tables."""

    def __init__(self, file_description: str, fields: list[str], path: str):
        self.fields = sorted(fields)
        message = f"{file_description} has fields not in a table: {', '.join(self.fields)}"
        super().__init__(message, path=path)


class MissingFileError(ExtractionError):
    """
    A file we require is not in the archive.
    """

    def __init__(self, file_description: str, path: str):
        message = f"{file_description} file not found at expected path"
        super().__init__(message, path=path)


class UnsupportedFormatError(ExtractionError):
    """The archive declares a ``format_version`` we don't know how to read."""


class MalformedEntityRefError(ExtractionError):
    """We can't tell what kind of entity this is from its key."""


class TooManyEntitiesError(ExtractionError):
    """The archive holds more entities than we are willing to restore."""


# --- Validation Errors (validation.py) ---


class SchemaError(BackupRestoreError):
    """
    A field failed pydantic validation.

    One of these is created for each entry in a ``pydantic.ValidationError``.

    Args:
        message: pydantic's error message for this entry.
        path: Archive-relative path of the source file, if we know it.
        location: Where the problem is *within* that file, e.g.
            ``("versions", 0, "title")``.
    """

    def __init__(self, message: str, path: str | None = None, location: tuple = ()):
        self.location = tuple(location)
        super().__init__(message, path=path)

    def __str__(self) -> str:
        parts = []
        if self.path:
            parts.append(str(self.path))
        if self.location:
            parts.append(".".join(str(part) for part in self.location))
        parts.append(self.message)
        return ": ".join(parts)


class ConsistencyError(BackupRestoreError):
    """
    A cross-reference in the archive doesn't hold up.

    These are the checks that pydantic can't express, because they involve more
    than one part of the document at once.
    """


class DuplicateKeyError(ConsistencyError):
    """Two entities, or two collections, have the same key."""


class UnknownContainerTypeError(ConsistencyError):
    """The archive declares a container type this version of the code can't load."""


class DuplicateEntityVersionError(ConsistencyError):
    """An entity declares the same ``version_num`` more than once."""


class MissingEntityVersionError(ConsistencyError):
    """An entity's draft or published pointer names a version that isn't in the archive."""


class UnresolvedChildError(ConsistencyError):
    """A container version lists a child that isn't defined in the archive."""


class ContainerCycleError(ConsistencyError):
    """A container contains itself, either directly or through its children."""


class UnresolvedCollectionMemberError(ConsistencyError):
    """A collection lists an entity that isn't defined in the archive."""


# --- Loading Errors (loading.py) ---


class LoadError(BackupRestoreError):
    """
    Something in the archive was refused when we tried to save it.

    Validation is meant to catch everything that it can before we write to the
    database, but some rules can only be checked against the models themselves.
    For instance, each type of Container decides what it may hold, and it makes
    that decision by looking at the child's model. When a rule like that turns
    something away, the whole load is rolled back, and this is what's raised.
    """


# --- Aggregate ---


class RestoreFailedError(BackupRestoreError):
    """
    The archive didn't validate, so nothing was restored. Holds every error.

    We deliberately gather as many problems as we can before raising, so that
    someone fixing up an archive by hand doesn't have to discover their mistakes
    one run at a time.
    """

    def __init__(
        self,
        errors: list[BackupRestoreError],
        archive_root: str | None = None,
    ):
        self.errors = list(errors)
        # The folder inside the archive we treated as the root, when the archive
        # wrapped its contents in one. Every path below is relative to it, so
        # saying so once up front saves a lot of confusion.
        self.archive_root = archive_root
        super().__init__(f"Restore failed with {len(self.errors)} error(s).")

    def __str__(self) -> str:
        return self.as_text()

    def as_text(self) -> str:
        """
        Render every error as a block of text suitable for a log file.

        The format matches what the pre-pydantic implementation wrote out, so
        that existing consumers of the restore log keep working.
        """
        lines = ["Errors encountered during restore:"]
        if self.archive_root:
            lines.append(f"Archive root: {self.archive_root}/")
        lines.extend(str(err) for err in self.errors)
        return "\n".join(lines) + "\n"
