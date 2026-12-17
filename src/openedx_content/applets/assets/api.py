"""
Assets API, for assets shared by multiple entities in the Learning Package.

Please look at the models.py file for more information about the kinds of data
stored in this app.
"""

from __future__ import annotations

import logging
import mimetypes
from datetime import UTC, datetime
from typing import Any

from attrs import asdict, evolve
from django.core.exceptions import ValidationError
from django.db.models import Prefetch, QuerySet
from django.db.transaction import atomic
from django.db.utils import IntegrityError

from openedx_django_lib.validators import PATH_MAX_LENGTH, is_valid_path_value, validate_path_value

from ..media import api as media_api
from ..media.models import Media
from ..publishing import api as publishing_api
from ..publishing.models import LearningPackage, PublishableEntityVersion
from . import signals
from .models import (
    INTERNAL_API,
    Asset,
    AssetPermissions,
    AssetVersion,
    is_valid_legacy_flat_path,
    validate_legacy_flat_path,
)

ASSET_PATH_MAX_LENGTH = PATH_MAX_LENGTH

# How many times to try updating an asset's settings if they're being changed concurrently.
_MAX_UPDATE_ATTEMPTS = 5

# The public API that will be re-exported by openedx_content.api
# is listed in the __all__ entries below. Internal helper functions that are
# private to this module should start with an underscore. If a function does not
# start with an underscore AND it is not in __all__, that function is considered
# to be callable only by other applets in the openedx_content package.
__all__ = [
    "ASSET_PATH_MAX_LENGTH",
    "AssetAlreadyExists",
    "AssetPermissions",
    "LegacyFlatPathAlreadyExists",
    "create_asset",
    "create_asset_and_version",
    "create_next_asset_version",
    "get_asset",
    "get_asset_by_legacy_flat_path",
    "get_asset_by_path",
    "get_assets",
    "get_missing_asset_dependencies",
    "is_valid_asset_path",
    "is_valid_legacy_flat_path",
    "update_asset",
]


log = logging.getLogger(__name__)


def _get_learning_package_id(learning_package: LearningPackage | LearningPackage.ID) -> LearningPackage.ID:
    if isinstance(learning_package, LearningPackage):
        return learning_package.id
    assert isinstance(learning_package, int)
    return learning_package


class AssetAlreadyExists(ValidationError):
    """
    Exception raised when trying to create an asset with a path that already
    exists in the given learning package.
    """

    path: str

    def __init__(self, path: str):
        self.path = path
        super().__init__(f'Asset with path "{path}" already exists.')


class LegacyFlatPathAlreadyExists(ValidationError):
    """
    Exception raised when trying to give an asset a ``legacy_flat_path`` that
    another asset in the same learning package already has, including deleted
    assets.
    """

    legacy_flat_path: str

    def __init__(self, legacy_flat_path: str):
        self.legacy_flat_path = legacy_flat_path
        super().__init__(f'Asset with legacy path "{legacy_flat_path}" already exists.')


def is_valid_asset_path(path: str) -> bool:
    """
    Check if ``path`` is a valid ``Asset.path``, e.g. ``"image.png"`` or
    ``"images/photo.png"``.

    Paths must not be empty or longer than ``ASSET_PATH_MAX_LENGTH``, and must
    not contain control characters, backslashes, ``*``, a leading or trailing
    slash, empty segments (``//``), ``.`` or ``..`` segments, or segments that
    start or end with whitespace.

    Paths must also be unicode normalized, using
    ``openedx_django_lib.validators.normalize_unicode()``
    """
    return is_valid_path_value(path)


def create_asset(
    learning_package: LearningPackage | LearningPackage.ID,
    /,
    path: str,
    created: datetime,
    created_by: int | None,
    *,
    permissions: AssetPermissions | None = None,
    allow_scripts: bool = False,
    legacy_flat_path: str | None = None,
) -> Asset:
    """
    Create a new Asset (a shared file, like an image or a PDF document).

    path: filename, like "images/tomato.jpg". ⚠️ You should always use
        ``openedx_django_lib.validators.normalize_unicode()`` on the path value
        before passing it in to this function, to avoid some Unicode issues.
    permissions: Set permissions to restrict this asset to enrolled or staff
        users. set to ``None`` to use the system default (currently ``PUBLIC``
        but may change in the future).
    allow_scripts: for HTML assets only, set this ``True`` to serve the asset in
        a more permissive sandbox that allows referencing JavaScript files.
    legacy_flat_path: the exact name that the legacy contentstore uses for this
        asset in its ``AssetKey``, e.g. ``"images_tomato.jpg"``, or ``None``.
        See ``Asset.legacy_flat_path``. This is not computed for you.

    Raises AssetAlreadyExists if an Asset exists with the same ``path``, including ones
    which have been deleted. Raises LegacyFlatPathAlreadyExists if a different Asset
    exists with the same ``legacy_flat_path``, including ones which have been deleted.
    """
    learning_package_id = _get_learning_package_id(learning_package)
    # Label this asset with a unique, semi-human-readable reference string.
    # Subject to change. API callers: do *not* assume this entity_ref structure.
    entity_ref = f"openedx-asset:{path}"
    if permissions is None:
        permissions = AssetPermissions.PUBLIC
    # Do some quick checks now in python. These are similar to what `Asset.validate_constraints()`` would run for us,
    # but it wraps each check in a savepoint, so adds a lot of queries. The DB constraints remain as a backstop against
    # things like `Asset.objects.update(...)`, which bypass all other validation.
    validate_path_value(path)
    if legacy_flat_path is not None:
        validate_legacy_flat_path(legacy_flat_path)
    if permissions not in AssetPermissions.values:
        raise RuntimeError("Invalid permissions enum value.")  # This is a coding error, not a user input error
    try:
        with atomic():
            publishable_entity = publishing_api.create_publishable_entity(
                learning_package_id, entity_ref, created, created_by, can_stand_alone=True
            )
            asset = Asset(
                publishable_entity=publishable_entity,
                learning_package_id=learning_package_id,
                path=path,
                permissions=permissions,
                allow_scripts=allow_scripts,
                legacy_flat_path=legacy_flat_path,
            )
            asset.save(force_insert=True, saved_from=INTERNAL_API)
    except IntegrityError as e:
        # The only expected failures here are that an asset with this path or legacy_flat_path already exists
        # (possibly created concurrently; at READ COMMITTED we can see the other transaction's committed row).
        # Check the path first, so that create_asset_and_version() can restore a deleted asset with this path.
        if Asset.objects.filter(learning_package_id=learning_package_id, path=path).exists():
            raise AssetAlreadyExists(path=path) from e
        if (
            legacy_flat_path is not None
            and Asset.objects.filter(
                learning_package_id=learning_package_id, legacy_flat_path=legacy_flat_path
            ).exists()
        ):
            raise LegacyFlatPathAlreadyExists(legacy_flat_path) from e
        raise
    return asset


def create_asset_version(
    asset_id: Asset | Asset.ID,
    /,
    version_num: int,
    created: datetime,
    created_by: int | None,
    *,
    title: str,
    media: Media.ID | Media | bytes,
) -> AssetVersion:
    """
    Create a new AssetVersion. Internal - most should use
    ``create_next_asset_version`` or ``create_asset_and_version``.
    """
    with atomic(savepoint=False):
        asset = get_asset(asset_id)
        publishable_entity_version = publishing_api.create_publishable_entity_version(
            asset.id,
            version_num=version_num,
            title=title,
            created=created,
            created_by=created_by,
        )
        media = _create_version_media(asset.learning_package_id, path=asset.path, media=media, created=created)
        asset_version = AssetVersion.objects.create(
            publishable_entity_version=publishable_entity_version,
            asset_id=asset.id,
            media=media,
        )

    return asset_version


def create_next_asset_version(
    asset_id: Asset | Asset.ID,
    /,
    media: Media.ID | Media | bytes | None,
    created: datetime,
    created_by: int | None,
    *,
    title: str | None = None,
    force_version_num: int | None = None,
) -> AssetVersion:
    """
    Create a new AssetVersion based on the most recent version.

    Pass ``media=None`` to keep the same media, e.g. for renaming the ``title``
    only. For new assets, ``media`` is required.
    """
    # This needs to grab the highest version_num for this Publishable Entity.
    # This will often be the Draft version, but not always. For instance, if
    # an entity was soft-deleted, the draft would be None, but the version_num
    # should pick up from the last edited version. Likewise, a Draft might get
    # reverted to an earlier version, but we want the latest version_num when
    # creating the next version.
    asset = get_asset(asset_id)
    last_version: AssetVersion | None = asset.versioning.latest
    if last_version is None:
        next_version_num = 1
        if title is None:
            title = asset.path
        if media is None:
            raise ValueError(f"Cannot create an initial version of asset ({asset_id=}) without media.")
    else:
        next_version_num = last_version.version_num + 1
        if title is None:
            title = last_version.title
        if media is None:
            media = last_version.media_id

    if force_version_num is not None:
        next_version_num = force_version_num

    return create_asset_version(
        asset, version_num=next_version_num, created=created, created_by=created_by, title=title, media=media
    )


def create_asset_and_version(
    learning_package: LearningPackage | LearningPackage.ID,
    /,
    path: str,
    *,
    title: str | None = None,
    created: datetime | None = None,
    created_by: int | None = None,
    media: Media.ID | Media | bytes,
    permissions: AssetPermissions | None = None,
    allow_scripts: bool = False,
    overwrite_deleted: bool = True,
    legacy_flat_path: str | None = None,
) -> tuple[Asset, AssetVersion]:
    """
    Create an Asset and associated AssetVersion atomically.

    path: filename, like "images/tomato.jpg". ⚠️ You should always use
        ``openedx_django_lib.validators.normalize_unicode()`` on the path value
        before passing it in to this function, to avoid some Unicode issues.
    permissions: Set permissions to restrict this asset to enrolled or staff
        users. Set to ``None`` to use the system default (currently ``PUBLIC``
        but may change in the future). If you set this to ``None`` and overwrite
        a deleted asset, the deleted asset's previous permissions mode will be
        restored.
    allow_scripts: for HTML assets only, set this ``True`` to serve the asset in
        a more permissive sandbox that allows referencing JavaScript files.
    overwrite_deleted: if this asset has the same name as a deleted asset or a
        "placeholder" asset (an asset with no versions at all), then un-delete
        it and create a new version of it. Otherwise, raise AssetAlreadyExists.
    legacy_flat_path: the exact name that the legacy contentstore uses for this
        asset in its ``AssetKey``, e.g. ``"images_tomato.jpg"``, or ``None``.
        See ``Asset.legacy_flat_path``. This is not computed for you. When
        overwriting a deleted or placeholder asset, ``None`` keeps its existing
        ``legacy_flat_path`` (if any), and any other value is set on it if it
        doesn't have one yet, or else must match the existing value.

    Raises LegacyFlatPathAlreadyExists if a different Asset exists with the same
    ``legacy_flat_path``, including ones which have been deleted.
    """
    learning_package_id = _get_learning_package_id(learning_package)
    if created is None:
        created = datetime.now(tz=UTC)
    if title is None:
        title = path
    with atomic():
        try:
            asset = create_asset(
                learning_package_id,
                path,
                created,
                created_by,
                permissions=permissions,
                allow_scripts=allow_scripts,
                legacy_flat_path=legacy_flat_path,
            )
            asset_version = create_asset_version(
                asset, version_num=1, title=title, created=created, created_by=created_by, media=media
            )
        except AssetAlreadyExists:
            if overwrite_deleted:
                asset = Asset.objects.get(learning_package_id=learning_package_id, path=path)
                if asset.versioning.draft is None:
                    # There is a deleted or placeholder asset that we will restore and create a new version of.

                    # Determine the version number now to avoid a race condition (where v1 is deleted and two users
                    # simultaneously upload a new version - we want one to work and one to error, not both to work
                    # and v3 to replace v2 immediately.)
                    next_version = asset.versioning.latest.version_num + 1 if asset.versioning.latest else 1

                    # Reset 'allow_scripts' to False unless specified, and update permissions iff specified.
                    # Set legacy_flat_path if specified and the asset doesn't have one yet (or raise if it differs).
                    update_asset(
                        asset,
                        permissions=permissions,
                        allow_scripts=allow_scripts,
                        legacy_flat_path=legacy_flat_path,
                        updated_by=created_by,
                    )
                    try:
                        asset_version = create_asset_version(
                            asset,
                            version_num=next_version,
                            created=created,
                            created_by=created_by,
                            title=title,
                            media=media,
                        )
                    except IntegrityError as exc:
                        # race condition - someone else is (re-)creating an asset with this path simultaneously
                        raise AssetAlreadyExists(path) from exc
                    asset.refresh_from_db()
                    return (asset, asset_version)
            raise

    return (asset, asset_version)


def _create_version_media(
    learning_package: LearningPackage | LearningPackage.ID,
    path: str,
    media: Media.ID | Media | bytes,
    created: datetime,
) -> Media:
    """
    Internal helper to set the Media for this AssetVersion.

    Only call this when we're first initializing a AssetVersion.

    Media can be specified as ``bytes`` for testing convenience, but you will
    almost always want to create a Media object first in actual app code,
    because that will give you better control over the MIME type and storage
    specifics (file vs. database).
    """
    learning_package_id = _get_learning_package_id(learning_package)

    match media:
        case int():  # MediaID
            media_obj = media_api.get_media(media)
        case Media():
            media_obj = media
        case bytes():
            media_type_str, _encoding = mimetypes.guess_type(path)
            # We use "application/octet-stream" as a generic fallback media type, per
            # RFC 2046: https://datatracker.ietf.org/doc/html/rfc2046
            media_type_str = media_type_str or "application/octet-stream"
            media_type = media_api.get_or_create_media_type(media_type_str)
            media_obj = media_api.get_or_create_file_media(
                learning_package_id,
                media_type.id,
                data=media,
                created=created,
            )
            return media_obj
        case _:
            raise ValueError(f"Invalid object for Asset media: {media!r}")

    if media_obj.learning_package_id != learning_package_id:
        raise ValueError(
            f"Media LearningPackage does not match Asset: "
            f"(Media Learning Package ID {media_obj.learning_package_id!r})"
            f"(Asset Learning Package ID {learning_package_id!r})"
        )
    return media_obj


def update_asset(
    asset_id: Asset | Asset.ID,
    /,
    *,
    permissions: AssetPermissions | None = None,
    allow_scripts: bool | None = None,
    legacy_flat_path: str | None = None,
    updated_by: int | None = None,
) -> Asset:
    """
    Update an asset's settings (its unversioned fields).

    Any fields passed as ``None`` will keep their existing value.

    legacy_flat_path: can only be set on an asset that doesn't have one yet,
        e.g. when the contentstore shim takes over an asset that was created
        without one, or to correct a migration that forgot to set these values.
        Passing the asset's existing value is a no-op; passing a
        different value raises ``ValidationError``. Raises
        ``LegacyFlatPathAlreadyExists`` if another asset in the learning package
        already has this value.
    updated_by: the ID of the user making this change. It's not stored, but is
        included in the ``ASSET_SETTINGS_CHANGED`` event for auditing purposes,
        so please specify it whenever the user is known.

    Emits ``ASSET_SETTINGS_CHANGED`` if any of the values actually changed.
    """
    asset = get_asset(asset_id)

    changes: dict[str, Any] = {}
    if permissions is not None:
        Asset._meta.get_field("permissions").clean(permissions, asset)
        changes["permissions"] = AssetPermissions(permissions).value  # A plain string, for the event data
    if allow_scripts is not None:
        changes["allow_scripts"] = Asset._meta.get_field("allow_scripts").clean(allow_scripts, asset)
    if legacy_flat_path is not None:
        validate_legacy_flat_path(legacy_flat_path)
        changes["legacy_flat_path"] = legacy_flat_path
    if not changes:
        return asset

    _save_asset_settings(asset.id, changes, updated_by=updated_by)

    # Only modify the caller's ``asset`` instance once we know that the update succeeded.
    for field, value in changes.items():
        setattr(asset, field, value)
    return asset


def _save_asset_settings(asset_id: Asset.ID, changes: dict[str, Any], *, updated_by: int | None) -> None:
    """
    Save the given (already validated) changes to an Asset's settings, and emit
    ``ASSET_SETTINGS_CHANGED`` if they made any difference.

    The event needs the exact old values, but the caller's ``Asset`` may be
    stale, and another transaction may change the settings just after we read
    them. So we read the current values and then only update the row if it still
    has those values, or else start over. This avoids locking the row.
    """
    for _attempt in range(_MAX_UPDATE_ATTEMPTS):
        current = Asset.objects.select_related("learning_package").get(pk=asset_id)
        old = signals.AssetSettingsData(
            permissions=current.permissions,
            allow_scripts=current.allow_scripts,
            legacy_flat_path=current.legacy_flat_path,
        )
        new = evolve(old, **changes)
        if new == old:
            return
        if old.legacy_flat_path is not None and new.legacy_flat_path != old.legacy_flat_path:
            raise ValidationError(
                f'Cannot change the legacy path of asset "{current.path}" from "{old.legacy_flat_path}" '
                f'to "{new.legacy_flat_path}".'
            )
        try:
            with atomic():
                updated = Asset.objects.filter(pk=asset_id, **asdict(old)).update(**changes)
        except IntegrityError as e:
            if "legacy_flat_path" in changes:
                raise LegacyFlatPathAlreadyExists(changes["legacy_flat_path"]) from e
            raise
        if updated:
            # .. event_implemented_name: ASSET_SETTINGS_CHANGED
            # .. event_type: org.openedx.content.assets.asset_settings_changed.v1
            signals.ASSET_SETTINGS_CHANGED.send_event(
                learning_package=signals.LearningPackageEventData(
                    id=current.learning_package.id, title=current.learning_package.title
                ),
                changed_by=signals.UserAttributionEventData(user_id=updated_by),
                change=signals.AssetSettingsChangeData(asset_id=asset_id, path=current.path, old=old, new=new),
                send_on_commit=True,
            )
            return
    raise RuntimeError(f"Unable to update asset {asset_id}: its settings keep being changed by something else.")


def get_asset(asset_id: Asset | Asset.ID, /) -> Asset:
    """
    Get an Asset by its primary key.

    This is the same as the PublishableEntity's ID primary key.
    """
    if isinstance(asset_id, Asset):  # This allows us to use get_asset throughout this API to accept either ID or Asset
        return asset_id
    return Asset.with_publishing_relations.get(pk=asset_id)


def get_asset_by_path(
    learning_package: LearningPackage | LearningPackage.ID,
    /,
    path: str,
) -> Asset:
    """
    Get an Asset by its path (filename, e.g. "image.jpg")
    """
    learning_package_id = _get_learning_package_id(learning_package)
    return Asset.with_publishing_relations.get(learning_package_id=learning_package_id, path=path)


def get_asset_by_legacy_flat_path(
    learning_package: LearningPackage | LearningPackage.ID,
    /,
    legacy_flat_path: str,
) -> Asset:
    """
    Get an Asset by its ``legacy_flat_path``, i.e. the name used in its legacy
    ``AssetKey`` (e.g. ``"images_photo.jpg"``). The match is exact and
    case-sensitive; the value is not normalized or computed for you.

    Like ``get_asset_by_path``, this can return deleted or placeholder assets.

    Raises ``Asset.DoesNotExist`` if there's no such asset.
    """
    learning_package_id = _get_learning_package_id(learning_package)
    return Asset.with_publishing_relations.get(
        learning_package_id=learning_package_id, legacy_flat_path=legacy_flat_path
    )


def get_assets(
    learning_package: LearningPackage | LearningPackage.ID,
    /,
    draft: bool | None = None,
    published: bool | None = None,
    used_by_draft_versions: bool = False,
) -> QuerySet[Asset]:
    """
    Fetch a QuerySet of Assets for a LearningPackage using various filters.

    This method will pre-load all the relations that we need in order to get
    info from the Asset's draft and published versions, since we'll be
    referencing these a lot.

    ⚠️ You should always specify either ``draft=True`` or ``published=True`` or
    else you might get deleted assets or "placeholder assets" that have no
    active version.

    Args:
        used_by_draft_versions: Set this true to prefetch a list of all the
            PublishableEntityVersions of any draft entities that depend on the
            returned assets.
    """
    learning_package_id = _get_learning_package_id(learning_package)
    qset = Asset.with_publishing_relations.filter(learning_package_id=learning_package_id).order_by("path")
    if draft is not None:
        qset = qset.filter(publishable_entity__draft__version__isnull=not draft)
    if published is not None:
        qset = qset.filter(publishable_entity__published__version__isnull=not published)
    if used_by_draft_versions:
        qset = qset.prefetch_related(  # type: ignore[no-redef]
            Prefetch(
                "publishable_entity__affects",
                queryset=PublishableEntityVersion.objects.filter(draft__isnull=False).select_related("entity"),
                to_attr="used_by_draft_versions",
            )
        )
    return qset


def get_missing_asset_dependencies(learning_package: LearningPackage | LearningPackage.ID) -> QuerySet[Asset]:
    """
    Get a QuerySet of assets that are dependencies of some draft entity in the
    learning package but which don't have a current draft version.
    """
    learning_package_id = _get_learning_package_id(learning_package)
    qset = (
        Asset.with_publishing_relations
        .filter(learning_package_id=learning_package_id)
        .filter(publishable_entity__draft__version__isnull=True)
        .filter(publishable_entity__publishableentityversiondependency__referring_version__draft__isnull=False)
        .distinct()
        .order_by("path")
    )
    return qset
