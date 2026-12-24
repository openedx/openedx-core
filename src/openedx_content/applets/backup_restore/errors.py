"""
Errors raised while restoring a Learning Package from an archive.

Everything that the restore pipeline raises descends from
:class:`BackupRestoreError`, so callers that don't care about the specifics can
catch a single type. The subclasses exist to give useful debug output and to let
tests assert on a specific failure rather than on message text.

The hierarchy is grouped by the pipeline stage that detects the problem:

* :class:`ArchiveNotReadableError` -- ``archive.py``, we can't open the thing at
  all.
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
