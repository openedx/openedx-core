"""
Models for Pathways: the versioned definition of what a learner must complete.

The model hierarchy is :class:`Pathway` → :class:`PathwayVersion` → :class:`PathwayVersionRow` → :class:`PathwayItem` →
:class:`PathwayItemVersion` → :class:`FulfillmentOption`, whose concrete types, such as course runs, are defined by
other applets (here, ``pathway_course_runs``) and plugins.

A Pathway is split in two (see the ``openedx_learning`` ADR 0007). The catalog half - display name, category,
description, enrollment - lives in ``openedx_catalog`` as :class:`~openedx_catalog.models.CatalogPathway`
and is not versioned. This module is the content half: the *definition* of the Pathway, which is versioned, so that
progress can always be judged against the definition that was in effect at the time.

The one link between the halves is :attr:`Pathway.catalog_pathway`, and it lives here rather than in
``openedx_catalog``, which stays unaware of everything above it (``openedx_catalog`` ADR 0001, decision 2).

The boundary between :class:`Pathway` and :class:`PathwayItem` (ADR 0005) is what keeps the Pathway level stable while
fulfillment evolves: a Pathway holds an ordered list of Items and computes its completion from theirs, and never reaches
into what fulfills each Item. The mapping from an Item to the things that fulfill it (ADR 0006) is deliberately confined
to :class:`FulfillmentOption` and its concrete types, which are the natural extension point for everything post-MVP.
"""

from __future__ import annotations

from typing import ClassVar, NewType, Self, cast

from django.db import models
from django.utils.translation import gettext_lazy as _

from openedx_catalog.models_api import CatalogPathway
from openedx_content.models_api import PublishableEntity, PublishableEntityMixin, PublishableEntityVersionMixin
from openedx_django_lib.fields import TypedBigAutoField, case_sensitive_char_field, code_field, code_field_check

__all__ = [
    "FulfillmentOption",
    "Pathway",
    "PathwayItem",
    "PathwayItemVersion",
    "PathwayVersion",
    "PathwayVersionRow",
]


class Pathway(PublishableEntityMixin):
    """
    The versioned content half of a Pathway: an ordered list of requirements.

    A :class:`Pathway` is 1:1 with a :class:`PublishableEntity` and has matching primary key values, so it is versioned,
    published, and reverted through the ordinary publishing machinery.

    A Pathway is *not* a :class:`~openedx_content.models_api.Container`. The parent-child relation here breaks no new
    ground structurally, but Pathways don't need Container's full complexity - pinning children to specific versions,
    dynamic membership, OLX serialization - so they use their own simple through-model, :class:`PathwayVersionRow`.

    Completion: in the MVP, a Pathway is complete when *all* of its Items are complete. That isn't configurable yet.
    Configurable criteria are expected later, and are meant to be expressed in terms of Item completion rather than
    in terms of what fulfills each Item - so adding them should not require touching :class:`FulfillmentOption`.

    A Pathway owns its Items (:attr:`PathwayItem.pathway`); they are never shared with another Pathway. What Pathways
    do share is course runs: the same run may fulfill Items in several of them.

    A Pathway and its Items live in one Learning Package, reachable as ``pathway.publishable_entity.learning_package``.
    By convention, each Pathway gets a package of its own, but nothing may rely on that: a package can hold several
    Pathways (``openedx_content`` ADR 0012, "no 1:1 assumptions between contexts and packages").

    .. no_pii:
    """

    PathwayID = NewType("PathwayID", PublishableEntity.ID)
    type ID = PathwayID

    catalog_pathway = models.OneToOneField(
        CatalogPathway,
        on_delete=models.PROTECT,
        related_name="+",
        help_text=_("The learner-facing Catalog Pathway that this Pathway implements."),
    )
    """
    One-to-one, so each Catalog Pathway is implemented by at most one Pathway. The link is fixed for the Pathway's whole
    life, which is why it isn't versioned: the Catalog Pathway of any version is ``version.pathway.catalog_pathway``,
    and can't have been anything else when that version was current. ``PROTECT`` because deleting the catalog half out
    from under published content would leave learners enrolled in something with no definition.

    The link lives here, on the content side, because ``openedx_catalog`` must not know about anything above it. A
    :class:`CatalogPathway` therefore cannot tell you which Pathway implements it; ``get_pathway_for_catalog_pathway()``
    looks that up from this side.
    """

    @property
    def id(self) -> ID:
        return cast(Pathway.ID, self.publishable_entity_id)  # type: ignore

    def __str__(self) -> str:
        return f"Pathway for {self.catalog_pathway}"

    class Meta:  # type: ignore
        verbose_name = _("Pathway")
        verbose_name_plural = _("Pathways")


class PathwayVersion(PublishableEntityVersionMixin):
    """
    A specific version of a :class:`Pathway`.

    A new version is created when the *definition* changes: an Item is added, removed, or reordered, or the Pathway's
    own metadata changes. Catalog edits never create one - that's the point of the split. Neither does anything change
    which Catalog Pathway is implemented: that is fixed on the :class:`Pathway`.

    .. no_pii:
    """

    pathway = models.ForeignKey(
        Pathway,
        on_delete=models.CASCADE,
        related_name="versions",
    )

    items: models.ManyToManyField[PathwayItem, PathwayVersionRow] = models.ManyToManyField(
        "PathwayItem",
        through="PathwayVersionRow",
        related_name="pathway_versions",
    )
    """
    The Items in this version of the Pathway, in author-defined order. Use ``pathway_version.item_rows`` to read them in
    order along with their ``order_num``.
    """

    class Meta:  # type: ignore
        verbose_name = _("Pathway Version")
        verbose_name_plural = _("Pathway Versions")


class PathwayVersionRow(models.Model):
    """
    One :class:`PathwayItem`'s place in the ordered list of a :class:`PathwayVersion`.

    The order is author-defined and is the order in which Items are presented to learners. It does **not** currently
    constrain the order of *completion*; enforcing that is planned for a later iteration (ADR 0005, decision 1).

    References to Items are always unpinned - an Item row points at the :class:`PathwayItem`, not at one of its
    versions - so a Pathway always reflects the current state of its Items. Items are declared as dependencies of the
    :class:`PathwayVersion` (see the publishing app's ``set_version_dependencies``) so that changes to an Item still
    register as changes to the Pathway that contains it.

    A version may only list its own Pathway's Items. The database can't enforce that, because it would have to compare
    :attr:`PathwayItem.pathway` with ``pathway_version.pathway`` across tables, so the API does.

    .. no_pii:
    """

    id = models.BigAutoField(primary_key=True)

    pathway_version = models.ForeignKey(
        PathwayVersion,
        on_delete=models.CASCADE,
        related_name="item_rows",
    )
    pathway_item = models.ForeignKey(
        "PathwayItem",
        on_delete=models.RESTRICT,
        related_name="version_rows",
    )
    order_num = models.PositiveIntegerField()
    """
    Position within the Pathway, starting at 0. Immutable for a given :class:`PathwayVersion`: reordering means creating
    a new PathwayVersion.
    """

    def __str__(self) -> str:
        return f"{self.pathway_version} #{self.order_num}: {self.pathway_item}"

    class Meta:
        verbose_name = _("Pathway Version Row")
        verbose_name_plural = _("Pathway Version Rows")
        ordering = ["order_num"]
        constraints = [
            models.UniqueConstraint(
                fields=["pathway_version", "order_num"],
                name="oel_pathways_pvr_uniq_version_order",
            ),
            # An Item appears at most once in a given version of a Pathway. Listing it twice would make "3 of 6 Items
            # complete" ambiguous for no benefit.
            models.UniqueConstraint(
                fields=["pathway_version", "pathway_item"],
                name="oel_pathways_pvr_uniq_version_item",
            ),
        ]


class PathwayItem(PublishableEntityMixin):
    """
    A single requirement within a Pathway, with its own identity and lifecycle.

    An Item may be fulfilled by one thing today - passing a course - and by something else tomorrow - a competency
    attainment, an admin override - without changing its identity, and therefore without changing the Pathway that
    contains it. That stability is the whole reason Items are modeled separately from what fulfills them (ADR 0005,
    decision 2).

    An Item is complete or not; that is the entire contract for now. It can be extended later to carry grades or other
    metadata additively, if Pathway-level criteria or learner-facing displays need it.

    :class:`PathwayItem` is a :class:`PublishableEntity` in its own right, so an author can revise an Item repeatedly in
    draft and have only the published result reach learners.

    .. no_pii:
    """

    PathwayItemID = NewType("PathwayItemID", PublishableEntity.ID)
    type ID = PathwayItemID

    pathway = models.ForeignKey(
        Pathway,
        on_delete=models.CASCADE,
        related_name="items",
    )
    """
    The Pathway this Item belongs to, for its whole life. ``pathway.items`` is therefore every Item the Pathway has ever
    had, including ones its current version no longer lists; for the current list, read the version's ``item_rows``.

    The Item lives in its Pathway's Learning Package.
    """

    item_code = code_field(unicode=True)
    """
    A slug-like identifier that is local to the ``pathway``.
    """

    @property
    def id(self) -> ID:
        return cast(PathwayItem.ID, self.publishable_entity_id)  # type: ignore

    class Meta:  # type: ignore
        verbose_name = _("Pathway Item")
        verbose_name_plural = _("Pathway Items")
        constraints = [
            models.UniqueConstraint(
                fields=["pathway", "item_code"],
                name="oel_pathways_item_uniq_pathway_code",
            ),
            code_field_check("item_code", name="oel_pathways_item_code_regex", unicode=True),
        ]


class PathwayItemVersion(PublishableEntityVersionMixin):
    """
    A specific version of a :class:`PathwayItem`.

    This is where fulfillment is defined: the ways to fulfill the Item, held as :class:`FulfillmentOption` rows in
    ``pathway_item_version.fulfillment_options``. A version has no direct relationship to any concrete type of option,
    such as a course run, so nothing that reads an Item has to assume what fulfills it. Versioning the options here is
    what makes "publishing changes to a Pathway Item" a meaningful event, after which fulfillment may need to be
    re-evaluated.

    .. no_pii:
    """

    pathway_item = models.ForeignKey(
        PathwayItem,
        on_delete=models.CASCADE,
        related_name="versions",
    )

    @property
    def preferred_fulfillment_option(self) -> FulfillmentOption | None:
        """
        The highest-priority option, as its concrete type: for a course run, the one to enroll a learner in when they
        begin this Item.

        ``None`` if the author hasn't listed any options yet, which is possible while an Item is still being drafted.

        To decide what to *show* a learner who is already working on several of the Item's options, take the
        highest-priority option among those rather than this one.
        """
        option = self.fulfillment_options.first()  # type: ignore # pylint: disable=no-member
        return option.get_concrete_option() if option else None

    class Meta:  # type: ignore
        verbose_name = _("Pathway Item Version")
        verbose_name_plural = _("Pathway Item Versions")


_registered_fulfillment_option_types: dict[str, type[FulfillmentOption]] = {}


class FulfillmentOption(models.Model):
    """
    One way to fulfill a :class:`PathwayItemVersion`.

    This is the generic half of an option: the Item version it belongs to, its priority, and its type. What the option
    requires lives in a concrete subclass, through multi-table inheritance - for now only ``CourseRunFulfillmentOption``
    from the ``pathway_course_runs`` applet, with types such as section completion or a nested Pathway expected later.
    Every option has exactly one concrete type, so never create a bare ``FulfillmentOption``; querying this model
    returns the generic half only, and `get_concrete_option()` gets the rest.

    Nothing in this applet knows about any concrete type. A concrete type, defined in another applet or a plugin, sets
    ``type_code`` and is registered with ``@FulfillmentOption.register_subclass``, as
    :class:`~openedx_content.models_api.Container` subtypes are. It may also set ``select_related_fields`` and override
    `validate_options()`. Each option stores its type's code in ``fulfillment_type_code``, so it can still be told
    apart, and counted, if the code that defines the type is uninstalled; it just can't be read as its concrete type
    until that code is back.

    A concrete type must keep everything that defines an option in the fields of its own table, because that is what
    `unsaved_copy()` copies into each new version of an Item. For the same reason, none of those fields can be unique
    on its own: every version of an Item holds a copy of the option.

    Fulfilling *any one* of an Item's options fulfills it. The options are **ordered by priority**, and that order
    matters only outside fulfillment: it picks the option a learner starts on when they begin the Item - for a course
    run, the run to enroll them in - and, for a learner already working on several of them, the one to show on their
    dashboard. Fulfillment itself always considers every option, in no particular order.

    Edge cases are resolved at this layer and never leak upward: several fulfilled options of the same Item just mean
    the Item is fulfilled, and one passed course run listed in several Items means each of those Items is fulfilled
    independently.

    This is the part of the model we expect to iterate on, so these models are likely to change. Future
    fulfillment types plug in as new concrete subclasses, without touching Item identity, Pathway structure, or Pathway
    completion criteria. And because every option has a row here whatever its type, a record of how a learner fulfilled
    an Item can point at the option they took.

    .. no_pii:
    """

    FulfillmentOptionID = NewType("FulfillmentOptionID", int)
    type ID = FulfillmentOptionID

    type_code: ClassVar[str]  # Subclasses must override this, e.g. "course_run".

    select_related_fields: ClassVar[tuple[str, ...]] = ()
    """
    A concrete type's own relations to fetch along with it, e.g. ``("course_run",)``, so that reading what an option
    requires costs no further queries.
    """

    class IDField(TypedBigAutoField[ID]):  # Boilerplate for fully-typed ID field.
        pass

    id = IDField(primary_key=True)

    pathway_item_version = models.ForeignKey(
        PathwayItemVersion,
        on_delete=models.CASCADE,
        related_name="fulfillment_options",
    )
    order_num = models.PositiveIntegerField()
    """
    Priority within the Item's list of options, starting at 0; lower comes first. Priority decides which option a
    learner starts on or is shown, never whether the Item is fulfilled. Reordering means creating a new
    :class:`PathwayItemVersion`, like any other change to a version.
    """

    fulfillment_type_code = case_sensitive_char_field(max_length=100, blank=False, editable=False)
    """
    The ``type_code`` of this option's concrete type, set when the option is saved. It can't change afterwards.
    """

    @staticmethod
    def register_subclass(sub_type: type[FulfillmentOption]) -> type[FulfillmentOption]:
        """
        Register a concrete type of option, by its ``type_code``. Use it as a class decorator.

        Only registered types can be saved, and read back as their concrete type.
        """
        type_code = getattr(sub_type, "type_code", "")
        assert type_code, f"FulfillmentOption subclasses like {sub_type.__name__} must set type_code"
        assert type_code not in _registered_fulfillment_option_types, f'"{type_code}" is already registered'
        _registered_fulfillment_option_types[type_code] = sub_type
        return sub_type

    @staticmethod
    def concrete_type_relations() -> list[str]:
        """
        Get the names of the relations leading from an option to each registered concrete type, e.g.
        ``course_run_option``.

        Pass them to ``select_related()`` to fetch options along with their concrete halves in one query.
        """
        return [_relation_to(sub_type) for sub_type in _registered_fulfillment_option_types.values()]

    @staticmethod
    def select_related_paths() -> list[str]:
        """
        Get everything to pass to ``select_related()`` to fetch options as their concrete types, along with what each
        type refers to, in one query.

        That is `concrete_type_relations()` plus each type's ``select_related_fields``, e.g.
        ``course_run_option__course_run``.
        """
        paths = []
        for sub_type in _registered_fulfillment_option_types.values():
            relation = _relation_to(sub_type)
            paths.append(relation)
            paths.extend(f"{relation}__{field}" for field in sub_type.select_related_fields)
        return paths

    @classmethod
    def validate_options(cls, options: list[Self]) -> None:
        """
        Check the options of this concrete type that one Item version is about to list, all together.

        Override this to enforce what the database can't, such as listing a course run only once per Item version, and
        raise `ValidationError` for options that don't make sense together. The options aren't saved yet, and are in
        priority order. Options of other types aren't included.
        """

    def unsaved_copy(self) -> FulfillmentOption:
        """
        Get a copy of this option, of the same concrete type, that isn't saved or attached to an Item version yet.

        Everything defined by the concrete type's own fields is copied, and nothing of the generic half is. That is how
        the API carries an option into a new version of an Item, which needs options of its own, because versions are
        immutable.

        The generic half of an option is copied as its concrete type, which costs a query unless it was fetched along.

        Raises `TypeError` if this option's type isn't registered, e.g. because the code that defines it was
        uninstalled, so that an option can never be silently lost.
        """
        concrete = self.get_concrete_option()
        if concrete is not self:
            return concrete.unsaved_copy()
        sub_type = type(self)
        if not _is_registered(sub_type):
            type_name = self.fulfillment_type_code or sub_type.__name__
            raise TypeError(f'Fulfillment options of type "{type_name}" can\'t be copied: the type is not registered.')
        copy = sub_type()
        for field in sub_type._meta.concrete_fields:
            if (
                field.model is FulfillmentOption
                or field.primary_key
                or getattr(field.remote_field, "parent_link", False)
            ):
                continue
            setattr(copy, field.attname, getattr(self, field.attname))
            # Carry what a relation already fetched along too, so that reading the copy costs no queries either.
            if field.is_relation and field.is_cached(self):  # type: ignore[attr-defined]
                field.set_cached_value(copy, field.get_cached_value(self))  # type: ignore[attr-defined]
        return copy

    def get_concrete_option(self) -> FulfillmentOption:
        """
        Get this option as an instance of its concrete type, e.g. ``CourseRunFulfillmentOption``.

        Costs a query unless the option was fetched with ``select_related()`` on `concrete_type_relations()`, as
        `get_fulfillment_options_for_item()` does.

        An option whose type isn't registered - because the code that defines it was uninstalled - comes back as it is.
        Callers have to check the type of what they get anyway, and can't do anything with this one.
        """
        if type(self) is not FulfillmentOption:  # pylint: disable=unidiomatic-typecheck
            return self  # Already concrete.
        sub_type = _registered_fulfillment_option_types.get(self.fulfillment_type_code)
        if sub_type is None:
            return self
        return getattr(self, _relation_to(sub_type))

    def save(self, *args, **kwargs) -> None:
        """
        Record the concrete type of a new option.

        Raises `TypeError` for a bare ``FulfillmentOption`` or an unregistered subclass, which could never be read back.
        """
        if not self.fulfillment_type_code:
            sub_type = type(self)
            if not _is_registered(sub_type):
                raise TypeError(f"{sub_type.__name__} is not a registered type of FulfillmentOption.")
            self.fulfillment_type_code = sub_type.type_code
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.pathway_item_version} option #{self.order_num}"

    class Meta:
        verbose_name = _("Fulfillment Option")
        verbose_name_plural = _("Fulfillment Options")
        ordering = ["order_num"]
        constraints = [
            # Priorities are a total order, so no two options may share one.
            models.UniqueConstraint(
                fields=["pathway_item_version", "order_num"],
                name="oel_pathways_fo_uniq_version_order",
            ),
            # Same format as ContainerType.type_code: no whitespace, uppercase, or special characters.
            models.CheckConstraint(
                condition=models.lookups.Regex(models.F("fulfillment_type_code"), r"^[a-z0-9\-_\.]+$"),
                name="oel_pathways_fo_type_code_regex",
            ),
        ]


def _relation_to(sub_type: type[FulfillmentOption]) -> str:
    """
    Get the name of the relation from a `FulfillmentOption` to its half of concrete type ``sub_type``.
    """
    parent_link = sub_type._meta.get_ancestor_link(FulfillmentOption)
    assert parent_link is not None, f"{sub_type.__name__} is not a FulfillmentOption subclass"
    return parent_link.remote_field.get_accessor_name()  # type: ignore


def _is_registered(sub_type: type[FulfillmentOption]) -> bool:
    """
    Whether ``sub_type`` is a registered concrete type of `FulfillmentOption`.
    """
    return _registered_fulfillment_option_types.get(getattr(sub_type, "type_code", "")) is sub_type
