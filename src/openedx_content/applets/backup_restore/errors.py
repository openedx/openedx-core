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
