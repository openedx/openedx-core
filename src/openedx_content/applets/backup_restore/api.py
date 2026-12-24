"""
Backup Restore API

This module is responsible for creating a backup archive of a Learning Package,
as well as creating a new Learning Package based on a backup archive file.
"""
import time
from datetime import datetime, timezone
from io import StringIO

from django.contrib.auth.models import User as UserType  # pylint: disable=imported-auth-user
from django.core.exceptions import ValidationError
from django.db.transaction import atomic

from ..publishing import api as publishing_api
from . import archive, loading, payload, validation
from .errors import BackupRestoreError, LoadError, RestoreFailedError
from .results import ArchiveInfo, LoadResult
from .zipper import LearningPackageZipper

# The public API that will be re-exported by openedx_content.api
# is listed in the __all__ entries below. Internal helper functions that are
# private to this module should start with an underscore. If a function does not
# start with an underscore AND it is not in __all__, that function is considered
# to be callable only by other applets in the openedx_content package.
__all__ = [
    "create_zip_file",
    "load_learning_package",
    "load_learning_package_from_path",
    "ArchiveInfo",
    "BackupRestoreError",
    "LoadResult",
    "RestoreFailedError",
]


def create_zip_file(
        package_ref: str, path: str, user: UserType | None = None, origin_server: str | None = None
) -> None:
    """
    Creates a dump zip file for the given learning package key at the given path.
    The zip file contains a TOML representation of the learning package and its contents.

    Can throw a NotFoundError at get_learning_package_by_ref
    """
    learning_package = publishing_api.get_learning_package_by_ref(package_ref)
    LearningPackageZipper(learning_package, user, origin_server).create_zip(path)


def load_learning_package_from_path(
    path: str,
    *,
    package_ref: str | None = None,
    user: UserType | None = None,
) -> LoadResult:
    """
    Create a new Learning Package from the backup archive at ``path``.

    UNSTABLE: This is new, and its arguments and what it returns may still
    change. ``load_learning_package`` does the same thing with a stable (if
    more awkward) interface.

    The ``path`` will usually point to a Zip file archive that holds the backup
    of the Learning Package data. For testing and debugging purposes, you can
    also give the path of the root directory of an unzipped version of the
    archive data.

    The overall pipeline looks like this:

      archive.py: Archive location (path) → FileSystem (fsspec)
      payload.py: FileSystem (fsspec) → UnvalidatedLearningPackageInput
      validation.py: UnvalidatedLearningPackageInput → ValidatedLearningPackageInput
      loading.py: ValidatedLearningPackageInput → LearningPackage

    If ``package_ref`` is not supplied, we generate a staged one namespaced to
    ``user``. We can't just use the ref from the archive, because the archive
    can claim any ref it likes and the user may not be allowed to create it. You
    have to supply at least one of ``package_ref`` and ``user``.

    Whatever we create is recorded as having been created by ``user``, or by
    nobody if there isn't one.

    Either everything in the archive is restored, or nothing is. Errors that can
    be raised:

    * ``ArchiveNotReadableError`` if we can't read the thing at ``path``.
    * ``RestoreFailedError`` if the archive's contents don't validate. Nothing
      is written to the database in that case. Its ``errors`` attribute lists
      every problem that we found.
    * ``LoadError`` if the archive validates but the database won't take
      something in it, for example because there is already a Learning Package
      with that ``package_ref``. Anything that had been written by then is
      rolled back.

    They all descend from ``BackupRestoreError``.
    """
    if package_ref is None and user is None:
        raise ValueError("A user is required to generate a staged package_ref")

    with archive.open_archive(path) as fs:
        unvalidated_input = payload.PayloadExtractor(fs).extract()
        validated_input = validation.validate(unvalidated_input)

        # Bail out before touching the database. We deliberately don't do a partial
        # restore: a half-loaded Learning Package is harder to reason about than no
        # Learning Package at all.
        if validated_input.errors:
            raise RestoreFailedError(validated_input.errors, archive_root=validated_input.fs.path)

        loader = loading.Loader(validated_input)
        archive_lp_input = loader.data.learning_package  # LearningPackageInputData
        if package_ref is None:
            assert user is not None
            package_ref = generate_staged_package_ref(archive_lp_input.key, user)

        now = datetime.now(tz=timezone.utc)

        # This is a real savepoint, unlike the ones inside of the loader. If we
        # have been called from inside of a larger transaction, a failed load
        # then rolls back to here and leaves the rest of that transaction usable.
        with atomic():
            try:
                learning_package = publishing_api.create_learning_package(
                    package_ref,
                    archive_lp_input.title,
                    description=archive_lp_input.description or "",
                    created=archive_lp_input.created or now,
                )
            except ValidationError as exc:
                raise LoadError(
                    f'Could not create a Learning Package with the ref "{package_ref}": '
                    f'{" ".join(exc.messages)}'
                ) from exc

            target = loading.Loader.Target(
                learning_package=learning_package,
                user_id=user.id if user else None,
                loaded_at=now,
            )
            return loader.load_into(target)


def load_learning_package(path: str, package_ref: str | None = None, user: UserType | None = None) -> dict:
    """
    Loads a learning package from a zip file at the given path.
    Restores the learning package and its contents to the database.
    Returns a dictionary with the status of the operation and any errors encountered.

    This is ``load_learning_package_from_path``, for the callers that were
    written before it. It takes the same arguments. What differs is that it
    reports the outcome as a dict rather than by returning a ``LoadResult`` or
    raising a ``BackupRestoreError``. If the restore worked, the dict has a
    "status" of "success", and describes what was restored under
    "lp_restored_data" and "backup_metadata". If not, it has a "status" of
    "error", and "log_file_error" is a ``StringIO`` that holds a line of text
    for each of the problems.
    """
    try:
        result = load_learning_package_from_path(path, package_ref=package_ref, user=user)
    except RestoreFailedError as err:
        return _legacy_error_dict(err.as_text())
    except BackupRestoreError as err:
        return _legacy_error_dict(RestoreFailedError([err]).as_text())

    archive_org_code, archive_package_code = unpack_package_ref(result.archive.package_ref)
    return {
        "status": "success",
        "log_file_error": None,
        "lp_restored_data": {
            "id": result.learning_package.id,
            "package_ref": result.learning_package.package_ref,
            "archive_package_ref": result.archive.package_ref,
            "archive_org_code": archive_org_code,
            "archive_package_code": archive_package_code,
            "title": result.learning_package.title,
            "num_containers": result.num_containers,
            "num_sections": result.num_containers_by_type.get("section", 0),
            "num_subsections": result.num_containers_by_type.get("subsection", 0),
            "num_units": result.num_containers_by_type.get("unit", 0),
            "num_components": result.num_components,
            "num_collections": result.num_collections,
        },
        "backup_metadata": {
            "format_version": result.archive.format_version,
            "created_at": result.archive.created_at,
            "created_by": result.archive.created_by,
            "created_by_email": result.archive.created_by_email,
            "original_server": result.archive.origin_server,
        },
    }


def _legacy_error_dict(error_text: str) -> dict:
    """
    What ``load_learning_package`` returns when the restore didn't work.
    """
    return {
        "status": "error",
        "log_file_error": StringIO(error_text),
        "lp_restored_data": None,
        "backup_metadata": None,
    }


def unpack_package_ref(package_ref: str) -> tuple[str | None, str | None]:
    """
    Try to parse org_code and package_code from a package_ref.

    By convention, package_refs take the form ``"{prefix}:{org_code}:{package_code}"``,
    but this is only a convention — package_ref is opaque and the parse may fail.
    Returns ``(None, None)`` if the ref does not match the expected format.
    """
    parts = package_ref.split(":")
    if len(parts) < 3:
        return None, None
    _, org_code, package_code = parts[:3]
    return org_code, package_code


def generate_staged_package_ref(archive_package_ref: str, user: UserType) -> str:
    """
    Generate a staged learning package ref based on the archive's package_ref.

    We can't trust package_ref from the archive directly, because the archive
    could specify *any* arbitrary package_ref, and the user may or may not be
    permitted to create an Package using that ref. So, instead, this function
    generates a unique and semi-human-readable package_ref which is namespaced
    to the current user and appropriate to provisionally save the package under.
    The package_ref from the archive can then be presented to the user as a
    *suggestion*, which they may or may not choose to use.

    Please note that the ref returned by this function is valid for Packages is
    a generic sense, but it's not a valid Content Library key.  Callers who are
    restoring a Package for Library usage will need to replace this staged
    package_ref before being able to render the Library's content.

    Arguments:
        archive_package_ref (str): The original package_ref from the archive.
        user (UserType | None): The user performing the restore operation.

    Example:
        Input:  "lib:WGU:LIB_C001"
        Output: "lp-restore:dave:WGU:LIB_C001:1728575321"
    """
    username = user.username
    org_code, package_code = unpack_package_ref(archive_package_ref)
    timestamp = int(time.time() * 1000)  # Current time in milliseconds
    if org_code and package_code:
        return f"lp-restore:{username}:{org_code}:{package_code}:{timestamp}"
    # Fallback for non-conventional package_refs
    return f"lp-restore:{username}:{archive_package_ref}:{timestamp}"
