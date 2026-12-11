"""
Public API for Pathways.

This module manages the *content* half of a Pathway - its Items and the options that fulfill them. The catalog half
(display name, category, description, enrollment) is managed through ``openedx_catalog.api``.

Nothing here knows what any concrete type of option requires. Options are passed in and read back as instances of
their concrete types, which other applets and plugins define and register; for course runs, see the
``pathway_course_runs`` applet, which also wraps this API in course-run-specific helpers.

Each Pathway implements exactly one Catalog Pathway, and lives in a Learning Package along with its Items. It owns its
Items: each Item belongs to exactly one Pathway, and can only be created once that Pathway exists. What options require,
on the other hand, may be shared: the same course run, for example, may fulfill Items in several Pathways. Building a
Pathway therefore goes:

1. `create_pathway_and_version()` creates the Pathway for a Catalog Pathway, with an empty first version;
2. `create_pathway_item_and_version()` creates each of its Items;
3. `create_next_pathway_version()` lists those Items in the Pathway, in order.

To find the Pathway of a Catalog Pathway, use `get_pathway_for_catalog_pathway()`. To list Pathways, list their Catalog
Pathways through ``openedx_catalog.api``, which is where the org, category and other catalog data live.

Two things this API deliberately does not do:

* It defines no grading, for any type of option.
* It does not evaluate or store fulfillment for a learner. It only defines what fulfills each Item.

None of these functions check permissions; that is up to their callers.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.db.transaction import atomic

from openedx_catalog.models_api import CatalogPathway
from openedx_content import api as content_api
from openedx_content.models_api import LearningPackage, PublishableEntity

from .models import FulfillmentOption, Pathway, PathwayItem, PathwayItemVersion, PathwayVersion, PathwayVersionRow

# `create_pathway`, `create_pathway_version`, `create_pathway_item` and `create_pathway_item_version` are deliberately
# left out: they are low-level building blocks for import/restore flows. See their docstrings.
# `get_fulfillment_options_for_item_version` is left out too, as provisional.
__all__ = [
    "PathwayItemListEntry",
    "create_next_pathway_item_version",
    "create_next_pathway_version",
    "create_pathway_and_version",
    "create_pathway_item_and_version",
    "get_fulfillment_options_for_item",
    "get_items_in_pathway",
    "get_pathway",
    "get_pathway_for_catalog_pathway",
    "get_pathway_item",
    "get_pathway_item_by_code",
    "get_pathway_items_with_fulfillment_options",
    "get_pathways_with_fulfillment_options",
]


def _reset_cached_draft(entity: PublishableEntity) -> None:
    """
    Drop a cached ``draft`` relation after creating a new version.

    Without this, a caller that holds the model instance it passed in would keep reading the previous draft. Mirrors
    what the containers API does.
    """
    if PublishableEntity.draft.is_cached(entity):  # type: ignore # pylint: disable=no-member
        PublishableEntity.draft.related.delete_cached_value(entity)  # type: ignore # pylint: disable=no-member


def _created_or_now(created: datetime | None) -> datetime:
    """
    Resolve an optional ``created`` argument, defaulting to the current time.

    Resolve it once per call and pass the result down, so that every row a single call creates shares one timestamp.
    """
    return created if created is not None else datetime.now(tz=UTC)


@dataclass(frozen=True)
class PathwayItemListEntry:
    """
    One Item's place in a Pathway, resolved to a specific version of that Item.
    """

    pathway_item_version: PathwayItemVersion
    order_num: int

    @property
    def pathway_item(self) -> PathwayItem:
        return self.pathway_item_version.pathway_item


def _copy_fulfillment_options(options: Iterable[FulfillmentOption]) -> list[FulfillmentOption]:
    """
    Copy ``options`` for a new Item version, and validate the copies of each concrete type together.

    Copying leaves the caller's instances alone, whether they are new or were read from another version.

    Raises `TypeError` for an option whose type isn't registered, and `ValidationError` for options that a concrete type
    rejects together, such as a course run listed twice.
    """
    copies = [option.unsaved_copy() for option in options]
    by_type: dict[type[FulfillmentOption], list[FulfillmentOption]] = {}
    for copy in copies:
        by_type.setdefault(type(copy), []).append(copy)
    for sub_type, options_of_type in by_type.items():
        sub_type.validate_options(options_of_type)
    return copies


def get_fulfillment_options_for_item_version(item_version: PathwayItemVersion) -> list[FulfillmentOption]:
    """
    Get the options of ``item_version`` in priority order, each as its concrete type.

    Provisional: for the applets that define concrete types, so it is left out of ``__all__`` for now. Everyone else
    should use `get_fulfillment_options_for_item()`.

    ⚠️ Does not check permissions.
    """
    # Fetch every concrete type along with the generic half, so that `get_concrete_option()` costs no further queries,
    # and what each type refers to, so that reading it doesn't either.
    rows = item_version.fulfillment_options.select_related(  # type: ignore
        *FulfillmentOption.select_related_paths(),
    )
    return [row.get_concrete_option() for row in rows]


def _create_package_for(catalog_pathway: CatalogPathway, created: datetime) -> LearningPackage:
    """
    Create a new Learning Package for the Pathway that will implement ``catalog_pathway``.

    The ``package_ref`` includes the Catalog Pathway's key so that the package is easy to recognize, plus a random
    suffix, so that it is unique even if an earlier package with that key is still around, and so that nothing comes to
    rely on finding a Pathway's package by its key. Find it through ``pathway.publishable_entity`` instead.
    """
    return content_api.create_learning_package(
        package_ref=f"{catalog_pathway.key_str}:{uuid4().hex[:8]}",
        title=catalog_pathway.title,
        created=created,
    )


def create_pathway(
    learning_package_id: LearningPackage.ID,
    /,
    catalog_pathway: CatalogPathway,
    created: datetime,
    created_by: int | None,
    *,
    can_stand_alone: bool = True,
) -> Pathway:
    """
    Create a new `Pathway` implementing ``catalog_pathway``, with no versions yet.

    This is a low-level building block for import/restore flows, which recreate an entity and then replay its version
    history with the original version numbers and timestamps. It is not part of the public API, because a Pathway with
    no versions is incomplete; use `create_pathway_and_version()` instead.

    ``catalog_pathway`` must not be implemented by another Pathway; the database enforces that. The package may hold
    other Pathways. The ``entity_ref`` is conventionally ``"pathway:{org_code}:{pathway_code}"``, so that it is unique
    within the package, although callers should not assume that this will always be true.

    ⚠️ Does not check permissions.
    """
    entity_ref = f"pathway:{catalog_pathway.org_code}:{catalog_pathway.pathway_code}"
    with atomic():
        publishable_entity = content_api.create_publishable_entity(
            learning_package_id,
            entity_ref,
            created,
            created_by,
            can_stand_alone=can_stand_alone,
        )
        pathway = Pathway.objects.create(
            publishable_entity=publishable_entity,
            catalog_pathway=catalog_pathway,
        )
    return pathway


def create_pathway_version(
    pathway_id: Pathway.ID,
    /,
    version_num: int,
    *,
    title: str,
    items: Iterable[PathwayItem] = (),
    created: datetime,
    created_by: int | None = None,
) -> PathwayVersion:
    """
    Create a new version of a `Pathway`, with an explicit version number.

    This is a low-level building block for import/restore flows, and is not part of the public API. Use
    `create_next_pathway_version()` instead, which numbers the version and carries unchanged fields forward.

    Args:
        pathway_id: The Pathway to create a version of.
        version_num: The version number, starting at 1.
        title: The Pathway's authoring-side title.
        items: The Pathway's Items, in the order learners see them. Each must belong to this Pathway.
        created: The creation date.
        created_by: The ID of the user who created this version.

    The Items are referenced unpinned and are declared as dependencies of this version, so that publishing a change to
    an Item registers as a change to the Pathway that contains it.

    Raises `ValidationError` if any of the Items belongs to a different Pathway.

    ⚠️ Does not check permissions.
    """
    item_list = list(items)
    foreign_items = [item for item in item_list if item.pathway_id != pathway_id]  # type: ignore
    if foreign_items:
        codes = ", ".join(f'"{item.item_code}"' for item in foreign_items)
        raise ValidationError(f"Pathway Items {codes} belong to a different Pathway and can't be listed in this one.")

    with atomic():
        publishable_entity_version = content_api.create_publishable_entity_version(
            pathway_id,
            version_num=version_num,
            title=title,
            created=created,
            created_by=created_by,
            dependencies=[item.id for item in item_list],
        )
        pathway_version = PathwayVersion.objects.create(
            publishable_entity_version=publishable_entity_version,
            pathway_id=pathway_id,
        )
        PathwayVersionRow.objects.bulk_create(
            PathwayVersionRow(
                pathway_version=pathway_version,
                pathway_item=item,
                order_num=order_num,
            )
            for order_num, item in enumerate(item_list)
        )
    return pathway_version


def create_pathway_and_version(
    *,
    catalog_pathway: CatalogPathway,
    title: str,
    learning_package_id: LearningPackage.ID | None = None,
    created: datetime | None = None,
    created_by: int | None = None,
    can_stand_alone: bool = True,
) -> tuple[Pathway, PathwayVersion]:
    """
    Create the `Pathway` implementing ``catalog_pathway``, with a first `PathwayVersion` that lists no Items yet.

    Items belong to their Pathway, so they can only be created once it exists: create them with
    `create_pathway_item_and_version()`, then list them with `create_next_pathway_version()`.

    Args:
        catalog_pathway: The learner-facing Catalog Pathway this Pathway implements, for its whole life.
        title: The Pathway's authoring-side title.
        learning_package_id: The Learning Package to create the Pathway and, later, its Items in. It may hold other
            Pathways. By default, a new package is created for this Pathway, named after ``catalog_pathway``.
        created: Defaults to now.
        created_by: The ID of the user creating the Pathway.

    Raises `IntegrityError` if ``catalog_pathway`` is already implemented by a Pathway.

    ⚠️ Does not check permissions.
    """
    created = _created_or_now(created)
    with atomic():
        if learning_package_id is None:
            learning_package_id = _create_package_for(catalog_pathway, created).id
        pathway = create_pathway(
            learning_package_id,
            catalog_pathway,
            created,
            created_by,
            can_stand_alone=can_stand_alone,
        )
        pathway_version = create_pathway_version(
            pathway.id,
            1,
            title=title,
            created=created,
            created_by=created_by,
        )
    return pathway, pathway_version


def create_next_pathway_version(
    pathway: Pathway | Pathway.ID,
    /,
    *,
    title: str | None = None,
    items: Iterable[PathwayItem] | None = None,
    created: datetime | None = None,
    created_by: int | None = None,
) -> PathwayVersion:
    """
    Create the next version of a `Pathway`.

    Pass `None` for ``title`` or ``items`` to keep it as-is. ``created`` defaults to now.

    A new version is what records a change to the *definition*: an Item added, removed, or reordered, or the Pathway's
    own metadata changed. Editing the catalog copy never comes through here, and which Catalog Pathway the Pathway
    implements can't change at all.

    Raises `ValidationError` if any of the Items belongs to a different Pathway.

    ⚠️ Does not check permissions.
    """
    created = _created_or_now(created)
    with atomic():
        if isinstance(pathway, int):
            pathway = get_pathway(pathway)
        last_version = pathway.versioning.latest
        if last_version is None:
            raise PathwayVersion.DoesNotExist(f"{pathway} has no versions yet; use create_pathway_version().")
        assert isinstance(last_version, PathwayVersion)

        if items is None:
            items = [row.pathway_item for row in last_version.item_rows.all()]  # type: ignore

        next_version = create_pathway_version(
            pathway.id,
            last_version.version_num + 1,
            title=title if title is not None else last_version.title,
            items=items,
            created=created,
            created_by=created_by,
        )

    _reset_cached_draft(pathway.publishable_entity)
    return next_version


def get_pathway(pathway_id: Pathway.ID, /) -> Pathway:
    """
    Get a `Pathway` by its ID.

    ⚠️ Does not check permissions.
    """
    return Pathway.objects.get(pk=pathway_id)


def get_pathway_for_catalog_pathway(catalog_pathway: CatalogPathway | CatalogPathway.ID, /) -> Pathway | None:
    """
    Get the `Pathway` implementing ``catalog_pathway``, or `None` if there isn't one yet.

    The link isn't versioned, so this doesn't depend on what has been published: a Pathway implements its Catalog
    Pathway from the moment it's created, even while it has no published version, and even if it has been
    soft-deleted. Check ``pathway.versioning`` for that.

    ⚠️ Does not check permissions.
    """
    catalog_pathway_id = catalog_pathway.id if isinstance(catalog_pathway, CatalogPathway) else catalog_pathway
    try:
        return Pathway.objects.get(catalog_pathway_id=catalog_pathway_id)
    except Pathway.DoesNotExist:
        return None


def create_pathway_item(
    pathway: Pathway | Pathway.ID,
    /,
    item_code: str,
    created: datetime,
    created_by: int | None,
    *,
    can_stand_alone: bool = False,
) -> PathwayItem:
    """
    Create a new `PathwayItem` of ``pathway``, with no versions yet.

    This is a low-level building block for import/restore flows, and is not part of the public API, because an Item
    with no versions is incomplete. Use `create_pathway_item_and_version()` instead.

    The Item is created in the Pathway's Learning Package. Its ``entity_ref`` is conventionally the Pathway's, followed
    by ``":item:{item_code}"``, so that it is unique within a package that holds several Pathways, although callers
    should not assume that this will always be true.

    ``can_stand_alone`` defaults to `False` because an Item only makes sense as part of its Pathway.

    ⚠️ Does not check permissions.
    """
    if isinstance(pathway, int):
        pathway = get_pathway(pathway)
    pathway_entity = pathway.publishable_entity
    entity_ref = f"{pathway_entity.entity_ref}:item:{item_code}"
    with atomic():
        publishable_entity = content_api.create_publishable_entity(
            pathway_entity.learning_package_id,
            entity_ref,
            created,
            created_by,
            can_stand_alone=can_stand_alone,
        )
        pathway_item = PathwayItem.objects.create(
            publishable_entity=publishable_entity,
            pathway=pathway,
            item_code=item_code,
        )
    return pathway_item


def create_pathway_item_version(
    pathway_item_id: PathwayItem.ID,
    /,
    version_num: int,
    *,
    title: str,
    fulfillment_options: Iterable[FulfillmentOption] = (),
    created: datetime,
    created_by: int | None = None,
) -> PathwayItemVersion:
    """
    Create a new version of a `PathwayItem`, with an explicit version number.

    This is a low-level building block for import/restore flows, and is not part of the public API. Use
    `create_next_pathway_item_version()` instead, which numbers the version and carries unchanged fields forward.

    Args:
        pathway_item_id: The Item to create a version of.
        version_num: The version number, starting at 1.
        title: The Item's title, as shown to learners and authors.
        fulfillment_options: The options that fulfill this Item, highest priority first, as instances of registered
            concrete types of `FulfillmentOption`. They may be unsaved, or read from another version; either way, this
            version gets copies of its own, and the instances passed in are left alone. Priority decides which option a
            learner starts on or is shown; every option fulfills the Item regardless of its position.
        created: The creation date.
        created_by: The ID of the user who created this version.

    Raises `TypeError` for an option whose type isn't registered, and `ValidationError` for options that their type
    rejects together, such as a course run listed twice.

    ⚠️ Does not check permissions.
    """
    options = _copy_fulfillment_options(fulfillment_options)

    with atomic():
        publishable_entity_version = content_api.create_publishable_entity_version(
            pathway_item_id,
            version_num=version_num,
            title=title,
            created=created,
            created_by=created_by,
        )
        item_version = PathwayItemVersion.objects.create(
            publishable_entity_version=publishable_entity_version,
            pathway_item_id=pathway_item_id,
        )
        for order_num, option in enumerate(options):
            option.pathway_item_version = item_version
            option.order_num = order_num
            option.save()
    return item_version


def create_pathway_item_and_version(
    pathway: Pathway | Pathway.ID,
    /,
    item_code: str,
    *,
    title: str,
    fulfillment_options: Iterable[FulfillmentOption] = (),
    created: datetime | None = None,
    created_by: int | None = None,
    can_stand_alone: bool = False,
) -> tuple[PathwayItem, PathwayItemVersion]:
    """
    Create a new `PathwayItem` of ``pathway`` and its first `PathwayItemVersion` together.

    The Item belongs to ``pathway`` for good, but creating it doesn't list it in the Pathway yet; do that with
    `create_next_pathway_version()`. ``created`` defaults to now. See `create_pathway_item_version()` for
    ``fulfillment_options``.

    ⚠️ Does not check permissions.
    """
    created = _created_or_now(created)
    with atomic():
        pathway_item = create_pathway_item(
            pathway,
            item_code,
            created,
            created_by,
            can_stand_alone=can_stand_alone,
        )
        item_version = create_pathway_item_version(
            pathway_item.id,
            1,
            title=title,
            fulfillment_options=fulfillment_options,
            created=created,
            created_by=created_by,
        )
    return pathway_item, item_version


def create_next_pathway_item_version(
    pathway_item: PathwayItem | PathwayItem.ID,
    /,
    *,
    title: str | None = None,
    fulfillment_options: Iterable[FulfillmentOption] | None = None,
    created: datetime | None = None,
    created_by: int | None = None,
) -> PathwayItemVersion:
    """
    Create the next version of a `PathwayItem`.

    Pass `None` for ``title`` or ``fulfillment_options`` to keep it as-is. ``created`` defaults to now. To reorder,
    drop or add options, pass the whole new list: options read with `get_fulfillment_options_for_item()` can be passed
    back, and are copied. See `create_pathway_item_version()` for ``fulfillment_options``.

    Dropping an option only changes what fulfills the Item from now on. What that means for learners who had already
    fulfilled the Item through it is up to fulfillment evaluation, not to this function.

    Raises `TypeError` if an option, including one kept because ``fulfillment_options`` is `None`, is of a type that
    isn't registered, rather than silently leaving it out of the new version.

    ⚠️ Does not check permissions.
    """
    created = _created_or_now(created)
    with atomic():
        if isinstance(pathway_item, int):
            pathway_item = get_pathway_item(pathway_item)
        last_version = pathway_item.versioning.latest
        if last_version is None:
            raise PathwayItemVersion.DoesNotExist(
                f'Pathway Item "{pathway_item.item_code}" has no versions yet; use create_pathway_item_version().'
            )
        assert isinstance(last_version, PathwayItemVersion)

        if fulfillment_options is None:
            fulfillment_options = get_fulfillment_options_for_item_version(last_version)

        next_version = create_pathway_item_version(
            pathway_item.id,
            last_version.version_num + 1,
            title=title if title is not None else last_version.title,
            fulfillment_options=fulfillment_options,
            created=created,
            created_by=created_by,
        )

    _reset_cached_draft(pathway_item.publishable_entity)
    return next_version


def get_pathway_item(pathway_item_id: PathwayItem.ID, /) -> PathwayItem:
    """
    Get a `PathwayItem` by its ID.

    ⚠️ Does not check permissions.
    """
    return PathwayItem.objects.get(pk=pathway_item_id)


def get_pathway_item_by_code(pathway: Pathway | Pathway.ID, /, item_code: str) -> PathwayItem:
    """
    Get a `PathwayItem` by its code, within the Pathway it belongs to.

    ⚠️ Does not check permissions.
    """
    pathway_id = pathway.id if isinstance(pathway, Pathway) else pathway
    return PathwayItem.objects.get(pathway_id=pathway_id, item_code=item_code)


def get_items_in_pathway(pathway: Pathway, *, published: bool) -> list[PathwayItemListEntry]:
    """
    Get the Items in the draft or published version of a `Pathway`, in order.

    Items are referenced unpinned, so each Item is resolved to its own draft or published version, matching the
    ``published`` argument. Items that have no version in that state - never published, or soft-deleted - are skipped,
    so the returned list can be shorter than the Pathway's list of Items.

    Raises `PathwayVersion.DoesNotExist` if the Pathway itself has no version in the requested state.

    ⚠️ Does not check permissions.
    """
    pathway_version = pathway.versioning.published if published else pathway.versioning.draft
    if pathway_version is None:
        raise PathwayVersion.DoesNotExist(f"{pathway} has no {'published' if published else 'draft'} version.")
    assert isinstance(pathway_version, PathwayVersion)

    entries = []
    # Down to each Item's version of the requested state, and the Item that `PathwayItemListEntry` reads from it, so
    # that the list costs one query however many Items there are.
    state = "published" if published else "draft"
    rows = pathway_version.item_rows.select_related(  # type: ignore
        f"pathway_item__publishable_entity__{state}__version__pathwayitemversion__pathway_item",
    )
    for row in rows:
        item_version = row.pathway_item.versioning.published if published else row.pathway_item.versioning.draft
        if item_version is None:
            continue
        assert isinstance(item_version, PathwayItemVersion)
        entries.append(PathwayItemListEntry(pathway_item_version=item_version, order_num=row.order_num))
    return entries


def get_fulfillment_options_for_item(pathway_item: PathwayItem, *, published: bool) -> list[FulfillmentOption]:
    """
    Get the options that fulfill the draft or published version of an Item, highest priority first.

    Each option comes as its concrete type, e.g. ``CourseRunFulfillmentOption``, so check the type before reading what
    it requires: don't assume that every option is of one type. Fulfilling any one of them fulfills the Item, whatever
    its priority. Returns an empty list if the Item has no version in the requested state.

    ⚠️ Does not check permissions.
    """
    item_version = pathway_item.versioning.published if published else pathway_item.versioning.draft
    if item_version is None:
        return []
    assert isinstance(item_version, PathwayItemVersion)
    return get_fulfillment_options_for_item_version(item_version)


def get_pathway_items_with_fulfillment_options(
    options: QuerySet[FulfillmentOption],
    *,
    published: bool,
) -> QuerySet[PathwayItem]:
    """
    Get the Items whose draft or published version lists any of ``options``.

    ``options`` is a query of options of any concrete type, e.g. the options requiring one particular course run. This
    is the building block for "which Items does this count towards", which each concrete type answers for itself. It
    answers for the whole site; narrowing to one learner's Pathways is the caller's job.

    Only each Item's version in the requested state counts, so options of older versions of an Item match nothing.

    ⚠️ Does not check permissions.
    """
    state = "published" if published else "draft"
    return PathwayItem.objects.filter(
        **{f"publishable_entity__{state}__version__pathwayitemversion__fulfillment_options__in": options.values("pk")}
    ).distinct()


def get_pathways_with_fulfillment_options(
    options: QuerySet[FulfillmentOption],
    *,
    published: bool,
) -> QuerySet[Pathway]:
    """
    Get the Pathways whose draft or published definition lists any of ``options`` in one of its Items.

    Items are never shared between Pathways, but what options require can be: the same course run, for example, may
    count towards several Pathways through different Items.

    Both the Pathway and its Items are resolved in the requested state, so an Item that is no longer listed in the
    Pathway's version, or whose version no longer lists the option, doesn't count, even though the Item still belongs to
    the Pathway.

    ⚠️ Does not check permissions.
    """
    state = "published" if published else "draft"
    return Pathway.objects.filter(
        **{
            f"publishable_entity__{state}__version__pathwayversion__item_rows__pathway_item__"
            f"publishable_entity__{state}__version__pathwayitemversion__fulfillment_options__in": options.values("pk"),
        }
    ).distinct()
