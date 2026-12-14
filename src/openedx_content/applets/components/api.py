"""
Components API

These functions are often going to be simple-looking write operations, but there
is bookkeeping logic needed across multiple models to keep state consistent. You
can read from the models directly for various queries if necessary–we do this in
the Django Admin for instance. But you should NEVER mutate this app's models
directly, since there might be other related models that you may not know about.

Please look at the models.py file for more information about the kinds of data
are stored in this app.
"""

from __future__ import annotations

import mimetypes
from datetime import datetime
from enum import StrEnum, auto
from functools import cache
from logging import getLogger
from pathlib import Path
from uuid import UUID

from django.db.models import Q, QuerySet
from django.db.transaction import atomic
from django.http.response import HttpResponse, HttpResponseNotFound

from ..media import api as media_api
from ..media.models import Media
from ..publishing import api as publishing_api
from ..publishing.models import LearningPackage, PublishableEntity
from .models import Component, ComponentType, ComponentVersion, ComponentVersionMedia

# The public API that will be re-exported by openedx_content.api
# is listed in the __all__ entries below. Internal helper functions that are
# private to this module should start with an underscore. If a function does not
# start with an underscore AND it is not in __all__, that function is considered
# to be callable only by other applets in the openedx_content package.
__all__ = [
    "get_or_create_component_type",
    "create_component",
    "create_component_version",
    "create_next_component_version",
    "create_component_and_version",
    "get_component",
    "get_component_by_code",
    "get_component_by_uuid",
    "get_component_version_by_uuid",
    "component_exists_by_code",
    "get_collection_components",
    "get_components",
    "look_up_component_version_media",
    "AssetError",
    "get_redirect_response_for_component_asset",
]


logger = getLogger()


def get_or_create_component_type(namespace: str, name: str) -> ComponentType:
    """
    Get the ID of a ComponentType, and create if missing.

    Caching Warning: Be careful about putting any caching decorator around this
    function (e.g. ``lru_cache``). It's possible that incorrect cache values
    could leak out in the event of a rollback–e.g. new types are introduced in
    a large import transaction which later fails. You can safely cache the
    results that come back from this function with a local dict in your import
    process instead.#
    """
    component_type, _created = ComponentType.objects.get_or_create(
        namespace=namespace,
        name=name,
    )
    return component_type


def create_component(
    learning_package_id: LearningPackage.ID,
    /,
    component_type: ComponentType,
    component_code: str,
    created: datetime,
    created_by: int | None,
    *,
    can_stand_alone: bool = True,
) -> Component:
    """
    Create a new Component (an entity like a Problem or Video).

    The ``entity_ref`` is conventionally derived as
    ``"{namespace}:{type_name}:{component_code}"``, although callers should not assume
    that this will always be true.
    """
    entity_ref = f"{component_type.namespace}:{component_type.name}:{component_code}"
    with atomic():
        publishable_entity = publishing_api.create_publishable_entity(
            learning_package_id,
            entity_ref,
            created,
            created_by,
            can_stand_alone=can_stand_alone
        )
        component = Component.objects.create(
            publishable_entity=publishable_entity,
            learning_package_id=learning_package_id,
            component_type=component_type,
            component_code=component_code,
        )
    return component


def create_component_version(
    component_id: Component.ID,
    /,
    version_num: int,
    title: str,
    created: datetime,
    created_by: int | None,
    *,
    media: dict[str, Media.ID | Media | bytes] | None = None,
    dependencies: list[PublishableEntity.ID] | None = None,
) -> ComponentVersion:
    """
    Create a new ComponentVersion

    The ``media`` parameter is a dict of file paths to Media-like things (a
    Media.ID, Media model object, or simple bytes). This is the Media that we
    want to associate with the new ComponentVersion. This will typically include
    a "block.xml" for the XBlock OLX definition, and possibly some static files
    like "static/diagram.png".

    Media can be specified as ``bytes`` for testing convenience, but you will
    almost always want to create a Media object first in actual app code,
    because that will give you better control over the MIME type and storage
    specifics (file vs. database).
    """
    with atomic():
        publishable_entity_version = publishing_api.create_publishable_entity_version(
            component_id,
            version_num=version_num,
            title=title,
            created=created,
            created_by=created_by,
            dependencies=dependencies,
        )
        component_version = ComponentVersion.objects.create(
            publishable_entity_version=publishable_entity_version,
            component_id=component_id,
        )
        if media:
            _set_component_version_media(component_version, media, created=created)

    return component_version


def create_next_component_version(
    component_id: Component.ID,
    /,
    media_to_replace: dict[str, Media.ID | Media | bytes | None],
    created: datetime,
    title: str | None = None,
    created_by: int | None = None,
    *,
    force_version_num: int | None = None,
    ignore_previous_media: bool = False,
    dependencies: list[PublishableEntity.ID] | None = None,
) -> ComponentVersion:
    """
    Create a new ComponentVersion based on the most recent version.

    Args:
        component_id (int): The primary key of the Component to version.
        media_to_replace (dict): Mapping of file keys to Media IDs,
            None (for deletion), or bytes (for new file media).
        created (datetime): The creation timestamp for the new version.
        title (str, optional): Title for the new version. If None, uses the previous version's title.
        created_by (int, optional): User ID of the creator.
        force_version_num (int, optional): If provided, overrides the automatic version number increment and sets
            this version's number explicitly. Use this if you need to restore or import a version with a specific
            version number, such as during data migration or when synchronizing with external systems.
        ignore_previous_media (bool): If True, do not copy over media from the previous version.
        dependencies (list, optional): The PublishableEntity IDs this version depends on. If None (the default),
            the previous version's dependencies are copied over unchanged. If a list is passed, it replaces the
            previous dependencies entirely; pass ``[]`` to remove all dependencies.

    Returns:
        ComponentVersion: The newly created ComponentVersion instance.

    A very common pattern for making a new ComponentVersion is going to be "make
    it just like the last version, except changing these one or two things".
    Before calling this, you should create any new media via the media
    API or send the media bytes as part of ``media_to_replace`` values.

    The ``media_to_replace`` dict is a mapping of strings representing the
    local path/key for a file, to ``Media.id``, ``Media`` object, or media bytes
    values. Passing media as ``bytes`` is useful for testing purposes, but you
    will almost always want to create a Media object first in actual app code,
    because that will give you better control over the resulting Media's MIME
    type and storage specifics (file vs. database).

    Using `None` for a value in this dict means to delete that key in the next
    version.

    Make sure to wrap the function call on a atomic statement:
    ``with transaction.atomic():``

    It is okay to mark entries for deletion that don't exist. For instance, if a
    version has ``a.txt`` and ``b.txt``, sending a ``media_to_replace`` value
    of ``{"a.txt": None, "c.txt": None}`` will remove ``a.txt`` from the next
    version, leave ``b.txt`` alone, and will not error–even though there is no
    ``c.txt`` in the previous version. This is to make it a little more
    convenient to remove paths (e.g. due to deprecation) without having to
    always check for its existence first.

    Why use force_version_num?
        Normally, the version number is incremented automatically from the latest version. If you need to set a specific
        version number (for example, when restoring from backup, importing legacy data, or synchronizing with another
        system), use force_version_num to override the default behavior.

    Why not use create_component_version?
        The main reason is that we want to reuse the logic to create a static file component from a dictionary.

    """
    # This needs to grab the highest version_num for this Publishable Entity.
    # This will often be the Draft version, but not always. For instance, if
    # an entity was soft-deleted, the draft would be None, but the version_num
    # should pick up from the last edited version. Likewise, a Draft might get
    # reverted to an earlier version, but we want the latest version_num when
    # creating the next version.
    component = Component.objects.get(pk=component_id)
    last_version = component.versioning.latest
    if last_version is None:
        next_version_num = 1
        title = title or ""
    else:
        next_version_num = last_version.version_num + 1
        if title is None:
            title = last_version.title

    if force_version_num is not None:
        next_version_num = force_version_num

    with atomic():
        if dependencies is None and last_version is not None:
            # Carry over the previous version's dependencies unchanged. (Pass
            # an explicit list, e.g. [], to override or clear them.)
            dependencies = list(
                last_version.publishable_entity_version.dependencies.values_list("id", flat=True)
            )

        publishable_entity_version = publishing_api.create_publishable_entity_version(
            component_id,
            version_num=next_version_num,
            title=title,
            created=created,
            created_by=created_by,
            dependencies=dependencies,
        )
        # Pass the Component we already loaded (rather than just its ID), so
        # that setting the media doesn't have to fetch it again.
        component_version = ComponentVersion.objects.create(
            publishable_entity_version=publishable_entity_version,
            component=component,
        )

        if ignore_previous_media or last_version is None:
            paths_to_media = {
                path: media
                for path, media in media_to_replace.items()
                if media is not None  # Ignore deletion entries in this case.
            }
        else:
            # Most of the time, we're adding our media changes as a delta on top
            # of the last version's media.
            previous_media = {
                cvm.path: cvm.media_id
                for cvm in ComponentVersionMedia.objects.filter(
                    component_version=last_version
                )
            }
            paths_to_media = {
                path: media
                for path, media in (previous_media | media_to_replace).items()
                if media is not None  # "media is None" means "delete this"
            }

        _set_component_version_media(component_version, paths_to_media, created)

    return component_version


def create_component_and_version(  # pylint: disable=too-many-positional-arguments
    learning_package_id: LearningPackage.ID,
    /,
    component_type: ComponentType,
    component_code: str,
    title: str,
    created: datetime,
    created_by: int | None = None,
    *,
    can_stand_alone: bool = True,
    media: dict[str, Media.ID | Media | bytes] | None = None,
    dependencies: list[PublishableEntity.ID] | None = None,
) -> tuple[Component, ComponentVersion]:
    """
    Create a Component and associated ComponentVersion atomically.
    """
    with atomic():
        component = create_component(
            learning_package_id,
            component_type,
            component_code,
            created,
            created_by,
            can_stand_alone=can_stand_alone,
        )
        component_version = create_component_version(
            component.id,
            version_num=1,
            title=title,
            created=created,
            created_by=created_by,
            media=media or {},
            dependencies=dependencies,
        )

    return (component, component_version)


def _set_component_version_media(
    version: ComponentVersion,
    paths_to_media_values: dict[str, Media.ID | Media | bytes],
    created: datetime,
):
    """
    Internal helper to set the Media for this ComponentVersion.

    Only call this when we're first initializing a ComponentVersion.

    Media can be specified as ``bytes`` for testing convenience, but you will
    almost always want to create a Media object first in actual app code,
    because that will give you better control over the MIME type and storage
    specifics (file vs. database).

    Note that unlike create_next_component_version(), we don't accept `None` as
    a media value here. This function does not carry over any Media associations
    from past ComponentVersions, so our "None means Delete" convention doesn't
    apply here.
    """
    @cache  # want to avoid repeated lookups, e.g. a component with ten images
    def cached_media_type(media_type_str):
        return media_api.get_or_create_media_type(media_type_str)

    def valid_path(path):
        """No absolute paths, whitespace, or backslashes (Windows separators)"""
        return path == path.strip().lstrip('/') and '\\' not in path

    # We allow a range of values to be in paths_to_media_values, but we want to
    # normalize to media_ids for our bulk insert later.
    paths_to_media_ids: dict[str, Media.ID] = {}

    cv_learning_package_id = version.component.learning_package_id

    for path, media_value in paths_to_media_values.items():
        if not valid_path(path):
            raise ValueError(f"{path!r} is an invalid media path ({version!r})")

        match media_value:
            case int():  # MediaID
                media_id = media_value
            case Media():
                media_id = media_value.id
                if media_value.learning_package_id != cv_learning_package_id:
                    raise ValueError(
                        f"Media LearningPackage does not match Component: "
                        f"Tried to create ComponentVersion {version!r} "
                        f"(Learning Package ID {cv_learning_package_id!r}) "
                        f"with Media {media_value!r} "
                        f"(Learning Package ID {media_value.learning_package_id!r})"
                    )
            case bytes():
                media_type_str, _encoding = mimetypes.guess_type(path)
                # We use "application/octet-stream" as a generic fallback media type, per
                # RFC 2046: https://datatracker.ietf.org/doc/html/rfc2046
                media_type_str = media_type_str or "application/octet-stream"
                media_type = cached_media_type(media_type_str)
                media = media_api.get_or_create_file_media(
                    cv_learning_package_id,
                    media_type.id,
                    data=media_value,
                    created=created,
                )
                media_id = media.id
            case _:
                raise ValueError(f"Invalid object for paths_to_media Media: {media_value!r}")

        paths_to_media_ids[path] = media_id

    ComponentVersionMedia.objects.bulk_create(
        [
            ComponentVersionMedia(
                component_version=version,
                path=normalized_path,
                media_id=media_id,
            )
            for normalized_path, media_id in paths_to_media_ids.items()
        ]
    )


def get_component(component_id: Component.ID, /) -> Component:
    """
    Get Component by its primary key.

    This is the same as the PublishableEntity's ID primary key.
    """
    return Component.with_publishing_relations.get(pk=component_id)


def get_component_by_code(
    learning_package_id: LearningPackage.ID,
    /,
    namespace: str,
    type_name: str,
    component_code: str,
) -> Component:
    """
    Get a Component by its unique (namespace, type, component_code) tuple.
    """
    return Component.with_publishing_relations \
                    .get(
                        learning_package_id=learning_package_id,
                        component_type__namespace=namespace,
                        component_type__name=type_name,
                        component_code=component_code,
                    )


def get_component_by_uuid(uuid: UUID) -> Component:
    return Component.with_publishing_relations.get(publishable_entity__uuid=uuid)


def get_component_version_by_uuid(uuid: UUID) -> ComponentVersion:
    return (
        ComponentVersion
        .objects
        .select_related(
            "component",
            "component__learning_package",
        )
        .get(publishable_entity_version__uuid=uuid)
    )


def component_exists_by_code(
    learning_package_id: LearningPackage.ID,
    /,
    namespace: str,
    type_name: str,
    component_code: str
) -> bool:
    """
    Return True/False for whether a Component exists.

    Note that a Component still exists even if it's been soft-deleted (there's
    no current Draft version for it), or if it's been unpublished.
    """
    try:
        _component = Component.objects.only('pk', 'component_type').get(
            learning_package_id=learning_package_id,
            component_type__namespace=namespace,
            component_type__name=type_name,
            component_code=component_code,
        )
        return True
    except Component.DoesNotExist:
        return False


def get_components(  # pylint: disable=too-many-positional-arguments
    learning_package_id: LearningPackage.ID,
    /,
    draft: bool | None = None,
    published: bool | None = None,
    namespace: str | None = None,
    type_names: list[str] | None = None,
    draft_title: str | None = None,
    published_title: str | None = None,
) -> QuerySet[Component]:
    """
    Fetch a QuerySet of Components for a LearningPackage using various filters.

    This method will pre-load all the relations that we need in order to get
    info from the Component's draft and published versions, since we'll be
    referencing these a lot.
    """
    qset = Component.with_publishing_relations \
                    .filter(learning_package_id=learning_package_id) \
                    .order_by('pk')

    if draft is not None:
        qset = qset.filter(publishable_entity__draft__version__isnull=not draft)
    if published is not None:
        qset = qset.filter(publishable_entity__published__version__isnull=not published)
    if namespace is not None:
        qset = qset.filter(component_type__namespace=namespace)
    if type_names is not None:
        qset = qset.filter(component_type__name__in=type_names)
    if draft_title is not None:
        qset = qset.filter(
            Q(publishable_entity__draft__version__title__icontains=draft_title) |
            Q(component_code__icontains=draft_title)
        )
    if published_title is not None:
        qset = qset.filter(
            Q(publishable_entity__published__version__title__icontains=published_title) |
            Q(component_code__icontains=published_title)
        )

    return qset


def get_collection_components(
    learning_package_id: LearningPackage.ID,
    collection_code: str,
) -> QuerySet[Component]:
    """
    Returns a QuerySet of Components relating to the PublishableEntities in a Collection.

    Components have a one-to-one relationship with PublishableEntity, but the reverse may not always be true.
    """
    return Component.objects.filter(
        learning_package_id=learning_package_id,
        publishable_entity__collections__collection_code=collection_code,
    ).order_by('pk')


def look_up_component_version_media(
    learning_package_ref: str,
    entity_ref: str,
    version_num: int,
    path: Path,
) -> ComponentVersionMedia:
    """
    Look up ComponentVersionMedia by human readable identifiers.

    Can raise a django.core.exceptions.ObjectDoesNotExist error if there is no
    matching ComponentVersionMedia.

    This API call was only used in our proof-of-concept assets media server, and
    I don't know if we wantto make it a part of the public interface.
    """
    queries = (
        Q(component_version__component__learning_package__package_ref=learning_package_ref)
        & Q(component_version__component__publishable_entity__entity_ref=entity_ref)
        & Q(component_version__publishable_entity_version__version_num=version_num)
        & Q(path=path)
    )
    return ComponentVersionMedia.objects \
                                .select_related(
                                    "media",
                                    "media__media_type",
                                    "component_version",
                                    "component_version__component",
                                    "component_version__component__learning_package",
                                ).get(queries)


class AssetError(StrEnum):
    """Error codes related to fetching ComponentVersion assets."""
    ASSET_PATH_NOT_FOUND_FOR_COMPONENT_VERSION = auto()
    ASSET_HAS_NO_DOWNLOAD_FILE = auto()


def _get_component_version_info_headers(component_version: ComponentVersion) -> dict[str, str]:
    """
    These are the headers we can derive based on a valid ComponentVersion.

    These headers are intended to ease development and debugging, by showing
    where this static asset is coming from. These headers will work even if
    the asset path does not exist for this particular ComponentVersion.
    """
    component = component_version.component
    learning_package = component.learning_package
    return {
        # Component
        "X-Open-edX-Component-Ref": component.publishable_entity.entity_ref,
        "X-Open-edX-Component-Uuid": str(component.uuid),
        # Component Version
        "X-Open-edX-Component-Version-Uuid": str(component_version.uuid),
        "X-Open-edX-Component-Version-Num": str(component_version.version_num),
        # Learning Package
        "X-Open-edX-Learning-Package-Ref": learning_package.package_ref,
        "X-Open-edX-Learning-Package-Uuid": str(learning_package.uuid),
    }


def get_redirect_response_for_component_asset(
    component_version_uuid: UUID,
    asset_path: Path,
    public: bool = False,
) -> HttpResponse:
    """
    ``HttpResponse`` for a reverse-proxy to serve a ``ComponentVersion`` asset.

    :param component_version_uuid: ``UUID`` of the ``ComponentVersion`` that the
        asset is part of.

    :param asset_path: Path to the asset being requested.

    :param public: Is this asset going to be made available without auth checks?
        If ``True``, this will return an ``HttpResponse`` that can be cached in
        a CDN and shared across many clients.

    **Response Codes**

    If the asset exists for this ``ComponentVersion``, this function will return
    an ``HttpResponse`` with a status code of ``200``.

    If the specified asset does not exist for this ``ComponentVersion``, or if
    the ``ComponentVersion`` itself does not exist, the response code will be
    ``404``.

    This function does not do auth checking of any sort. It will never return
    a ``401`` or ``403`` response code. That is by design. Figuring out who is
    making the request and whether they have permission to do so is the
    responsiblity of whatever is calling this function.

    **Metadata Headers**

    The ``HttpResponse`` returned by this function will have headers describing
    the asset and the ``ComponentVersion`` it belongs to (if it exists):

    * ``Content-Type``
    * ``Etag`` (this will be the asset's hash digest)
    * ``X-Open-edX-Component-Key``
    * ``X-Open-edX-Component-Uuid``
    * ``X-Open-edX-Component-Version-Uuid``
    * ``X-Open-edX-Component-Version-Num``
    * ``X-Open-edX-Learning-Package-Key``
    * ``X-Open-edX-Learning-Package-Uuid``

    **Asset Redirection**

    For performance reasons, the ``HttpResponse`` object returned by this
    function does not contain the actual media data of the asset. It requires
    an appropriately configured reverse proxy server that handles the
    ``X-Accel-Redirect`` header (both Caddy and Nginx support this).

    .. warning::
        If you add any headers here, you may need to add them in the "media"
        service container's reverse proxy configuration. In Tutor, this is a
        Caddyfile. All non-standard HTTP headers should be prefixed with
        ``X-Open-edX-``.
    """
    # Helper to generate error header messages.
    def _error_header(error: AssetError) -> dict[str, str]:
        return {"X-Open-edX-Error": str(error)}

    # Check: Does the ComponentVersion exist?
    try:
        component_version = (
            ComponentVersion
            .objects
            .select_related("component", "component__learning_package")
            .get(publishable_entity_version__uuid=component_version_uuid)
        )
    except ComponentVersion.DoesNotExist:
        # No need to add headers here, because no ComponentVersion was found.
        logger.error(f"Asset Not Found: No ComponentVersion with UUID {component_version_uuid}")
        return HttpResponseNotFound()

    # At this point we know that the ComponentVersion exists, so we can build
    # those headers...
    info_headers = _get_component_version_info_headers(component_version)

    # Check: Does the ComponentVersion have the requested asset (Media)?
    try:
        cv_media = component_version.componentversionmedia_set.get(path=asset_path)
    except ComponentVersionMedia.DoesNotExist:
        logger.error(f"ComponentVersion {component_version_uuid} has no asset {asset_path}")
        info_headers.update(
            _error_header(AssetError.ASSET_PATH_NOT_FOUND_FOR_COMPONENT_VERSION)
        )
        return HttpResponseNotFound(headers=info_headers)

    # Check: Does the Media have a downloadable file, instead of just inline
    # text? It's easy for us to grab this media and stream it to the user
    # anyway, but we're explicitly not doing so because streaming large text
    # fields from the database is less scalable, and we don't want to encourage
    # that usage pattern.
    media = cv_media.media
    if not media.has_file:
        logger.error(
           f"ComponentVersion {component_version_uuid} has asset {asset_path}, "
           "but it is not downloadable (has_file=False)."
        )
        info_headers.update(
            _error_header(AssetError.ASSET_HAS_NO_DOWNLOAD_FILE)
        )
        return HttpResponseNotFound(headers=info_headers)

    # At this point, we know that there is valid Media that we want to send.
    # This adds Media-level headers, like the hash/etag and content type.
    info_headers.update(media_api.get_media_info_headers(media))

    # Recompute redirect headers (reminder: this should never be cached).
    redirect_headers = media_api.get_redirect_headers(media.path, public)
    logger.info(
        "Asset redirect (uncached metadata): "
        f"{component_version_uuid}/{asset_path} -> {redirect_headers}"
    )

    return HttpResponse(headers={**info_headers, **redirect_headers})
