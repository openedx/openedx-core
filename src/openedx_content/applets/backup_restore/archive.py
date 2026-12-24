"""
This module exists to abstract away the container archive format.

We rely on ``fsspec`` to do all the hard work of abstracting away the filesystem
access. This gives us a tremendous amount of flexibility, but for now we're only
using two types: a Zip archive for normal use, and a Directory-based filesystem
to make testing and debugging simpler.

Note that the Zip file is a departure from the earlier Open edX Platform
practice of using .tar.gz files for course imports. This was done because Zip
files are much easier for users running Windows and macOS to create.

For future consideration: Using LibArchiveFileSystem would allow us to support
tar.gz, zip, 7z, and a bunch of other archiving formats in read-only mode. I'm
not doing it now because I'm not clear on whether the reliance on libarchive
makes things problematic, I don't understand the performance implications, and I
don't want to open the door on "supported archive formats" to include everything
under the sun.

It's worth noting that fsspec has more exotic backends like GithubFileSystem,
which might simplify the workflow for some advanced users. The code for this is
easy enough to write—it's mostly about whether it's worth the overhead of
testing and maintaining over time.
"""
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fsspec import AbstractFileSystem
from fsspec.implementations.dirfs import DirFileSystem
from fsspec.implementations.zip import ZipFileSystem

from .errors import ArchiveNotReadableError


@contextmanager
def open_archive(path_str: str) -> Iterator[AbstractFileSystem]:
    """
    Open the archive at ``path_str`` as a read-only fsspec filesystem.

    If ``path_str`` is a directory, we treat that as the root of the archive to
    be restored. Otherwise, it has to be a Zip file. We go by what the file
    holds rather than by what it's called, because callers often hand us an
    upload that they saved under a temporary name.

    This is a context manager so that the Zip file is closed when you're done
    with it. The filesystem must not be used after the ``with`` block exits.

    Raises ``ArchiveNotReadableError`` if we can't open ``path_str``. It's also
    raised out of the ``with`` block if the Zip file turns out to be corrupt
    part way through reading it, so that callers don't have to know which kind
    of archive they were given in order to handle that.
    """
    path = Path(path_str)
    if path.is_dir():
        # A read-only mode is not available for DirFileSystem.
        yield DirFileSystem(str(path))
        return

    if not path.is_file():
        raise ArchiveNotReadableError("Expected a directory or a zip file", path=path_str)

    # We open the file ourselves, rather than handing ZipFileSystem the path, so
    # that we are the ones who decide when it gets closed.
    with open(path, "rb") as archive_file:
        try:
            # Read-only is the default for ZipFileSystem, but make it explicit.
            zip_fs = ZipFileSystem(archive_file, mode="r")
        except zipfile.BadZipFile as exc:
            raise ArchiveNotReadableError("Expected a directory or a zip file", path=path_str) from exc

        try:
            yield zip_fs
        except zipfile.BadZipFile as exc:
            # The file has the overall structure of a Zip file, but one of its
            # members can't be read, e.g. because the file was truncated.
            raise ArchiveNotReadableError(f"The zip file is corrupt: {exc}", path=path_str) from exc
        finally:
            zip_fs.close()
