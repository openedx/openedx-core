"""
Tagging app base data models
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from typing import ClassVar, Self, TypeVar, cast

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError, IntegrityError, models, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Concat, Length, Replace, Substr
from django.dispatch import Signal
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from openedx_django_lib.fields import MultiCollationTextField, case_insensitive_char_field, case_sensitive_char_field

from ..data import TagDataQuerySet
from .utils import RESERVED_TAG_CHARS, tag_external_id_candidate

# Maximum depth of tags that can be created. Internally, the system has no depth limits, but for reasonable performance
# guarantees we enforce this depth. Note: depth is zero-indexed so "5" means 6 levels of depth are allowed.
TAXONOMY_MAX_DEPTH = 5

# Ancestry of a given tag; the Tag.value fields of a given tag and its parents, starting from the root.
Lineage = list[str]


class TaxonomyQuerySet(models.QuerySet["Taxonomy"]):
    """
    QuerySet for :class:`Taxonomy` with an opt-in filter for archived rows.

    Plain ``Taxonomy.objects`` still returns archived taxonomies.
    """

    def unarchived(self) -> Self:
        """
        Return only taxonomies whose ``archived`` flag is False.
        """
        return self.filter(archived=False)


class TagQuerySet(models.QuerySet["Tag"]):
    """
    QuerySet for :class:`Tag` with an opt-in filter for archived rows.

    Plain ``Tag.objects`` still returns archived tags.
    """

    def unarchived(self) -> Self:
        """
        Return only tags that are not archived and whose taxonomy is not archived.

        The taxonomy condition is an exclude because the taxonomy is nullable, so tags without one are kept.
        """
        return self.filter(archived=False).exclude(taxonomy__archived=True)

    def in_archived_subtree(self) -> Self:
        """
        Return only tags that are archived or that sit under an archived tag.

        Such a tag still holds its value and external_id, but is no longer part of its taxonomy.
        """
        # Depth is capped, so a fixed number of ancestor joins covers every tag, and the
        # query stays the same size however many tags are archived.
        condition = Q(archived=True)
        for depth in range(1, TAXONOMY_MAX_DEPTH + 1):
            condition |= Q(**{"__".join(["parent"] * depth) + "__archived": True})
        return self.filter(condition)


class ObjectTagQuerySet(models.QuerySet["ObjectTag"]):
    """
    QuerySet for :class:`ObjectTag` with an opt-in filter for archived rows, and a ``delete()`` that archives
    deletion-locked object tags instead of deleting them.

    Plain ``ObjectTag.objects`` still returns archived object tags.
    """

    def unarchived(self) -> Self:
        """
        Return only object tags that are not archived and whose tag and taxonomy are not archived.

        The tag and taxonomy conditions are excludes because both are nullable, so rows without one are kept.
        """
        return (
            self.filter(archived=False)
            .exclude(tag__archived=True)
            .exclude(taxonomy__archived=True)
        )

    def delete(self) -> tuple[int, dict[str, int]]:
        """
        Delete these object tags, except that deletion-locked ones are archived instead.

        A deletion-locked object tag is kept in the database with ``archived=True``, because something outside the
        tagging app depends on it. Archived object tags are counted as deleted in the result.

        :return: Django's ``(total, {model_label: count})`` result, counting archived object tags as deleted.
        """
        _, delete_result = _archive_or_delete_object_tags(self)
        self._result_cache = None
        return delete_result

    # Keeps delete() off the manager, as Django's own does, so `ObjectTag.objects.delete()` can't delete the table.
    # Set through __dict__ because mypy rejects assigning an attribute to a function.
    delete.__dict__["queryset_only"] = True


def _archive_or_delete_object_tags(object_tags: ObjectTagQuerySet) -> tuple[list[int], tuple[int, dict[str, int]]]:
    """
    Archive the deletion-locked object tags in a queryset and delete the others, in one transaction.

    This is a module-level function so that ``ObjectTagQuerySet.delete()`` and ``ObjectTag.delete()`` can share it
    without calling each other's private methods.

    :return: The ids of the archived object tags, and Django's ``(total, {model_label: count})`` delete result with
        archived object tags counted as deleted.
    """
    # A model with a cascading foreign key to ObjectTag makes Django read the rows and then delete them by
    # primary key, so a `deletion_locked=False` filter would only be checked at read time. Locking the rows
    # first makes a concurrent lock_object_tags_for_deletion() call wait, find the row gone, and raise
    # DoesNotExist, instead of locking a row that this transaction then deletes.
    # A constraint can't do this job: the dependency lives outside the tagging app, and Django's cascading
    # delete cannot be made conditional.
    # No test covers this: it would need two concurrent transactions.
    with transaction.atomic():
        # Lock the rows by primary key, in primary key order, which is the order that
        # lock_object_tags_for_deletion() writes its rows in. Locking through the caller's queryset would take
        # the row locks in the order of whichever index its filter uses, and the two calls could then deadlock.
        object_tag_ids = list(object_tags.values_list("pk", flat=True))
        row_locking_queryset = (
            object_tags.model.objects.filter(pk__in=object_tag_ids).order_by("pk").select_for_update()
        )
        # ``deletion_locked`` is a marker that an object tag must be archived instead of deleted. It is not a
        # database lock.
        deletion_locked_by_id = dict(row_locking_queryset.values_list("pk", "deletion_locked"))
        ids_to_archive = []
        ids_to_delete = []
        for object_tag_id, deletion_locked in deletion_locked_by_id.items():
            if deletion_locked:
                ids_to_archive.append(object_tag_id)
            else:
                ids_to_delete.append(object_tag_id)

        archived_count = object_tags.model.objects.filter(pk__in=ids_to_archive).update(archived=True)
        # Call Django's implementation directly, since ObjectTagQuerySet.delete() would otherwise recurse into itself.
        deleted_count, deleted_count_by_model = models.QuerySet.delete(
            object_tags.model.objects.filter(pk__in=ids_to_delete)
        )

    if archived_count:
        model_label = object_tags.model._meta.label
        deleted_count_by_model[model_label] = deleted_count_by_model.get(model_label, 0) + archived_count
    return ids_to_archive, (deleted_count + archived_count, deleted_count_by_model)


class Tag(models.Model):
    """
    Represents a single value in a list or tree of values which can be applied to a particular Open edX object.

    Open edX tags are "name:value" pairs which can be applied to objects like content libraries, units, or people.
    Tag.taxonomy.name provides the "name" and the Tag.value provides the "value".
    (And an ObjectTag links a Tag with an object.)
    """

    id = models.BigAutoField(primary_key=True)
    taxonomy = models.ForeignKey(
        "Taxonomy",
        null=True,
        default=None,
        on_delete=models.CASCADE,
        help_text=_("Namespace and rules for using a given set of tags."),
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        default=None,
        on_delete=models.CASCADE,
        related_name="children",
        help_text=_(
            "Tag that lives one level up from the current tag, forming a hierarchy."
        ),
    )
    value = case_insensitive_char_field(
        max_length=500,
        help_text=_(
            "Content of a given tag, occupying the 'value' part of the key:value pair."
        ),
    )
    external_id = case_insensitive_char_field(
        max_length=255,
        blank=True,
        help_text=_(
            "Used to link an Open edX Tag with a tag in an externally-defined taxonomy."
        ),
    )
    depth = models.IntegerField(
        default=0,
        help_text=_(
            "Number of ancestors this tag has. Zero for root tags, one for their children, and so on."
            " Set automatically by save(); do not set manually."
        ),
    )
    lineage = case_insensitive_char_field(
        max_length=3006,  # (`value` max_length + 1 for tab character) * (TAXONOMY_MAX_DEPTH + 1) = 501 * 6 = 3006
        default="",
        help_text=_(
            "Tab-separated ancestor path including this tag: 'Root\\tParent\\t...\\tThisValue\\t'."
            " Used for depth-first tree ordering and descendant prefix matching."
            " Set automatically by save(); do not set manually."
        ),
    )
    archived = models.BooleanField(
        default=False,
        help_text=_("Hides this tag from active use by default, without removing it."),
    )

    objects = TagQuerySet.as_manager()

    # Set right after the class body, because it has to subclass Tag.DoesNotExist, which Django creates with the class.
    IsArchived: ClassVar[type[ObjectDoesNotExist]]

    class Meta:
        indexes = [
            models.Index(fields=["taxonomy", "value"]),
            models.Index(fields=["taxonomy", "external_id"]),
            models.Index(fields=["lineage"]),
        ]
        unique_together = [
            ["taxonomy", "external_id"],
            ["taxonomy", "value"],
        ]
        constraints = [
            # Enforce that tags with a parent always have a positive `depth`.
            # Note: we intentionally only enforce one direction here; enforcing a stricter condition (that when parent
            # is NULL, depth must be zero) unfortunately causes deletes to fail with an integrity error, when the delete
            # operation pre-sets the child tag's foreign key to NULL before cascading the delete on MySQL.
            models.CheckConstraint(
                condition=models.Q(parent_id__isnull=True) | models.Q(depth__gt=0),
                name="oel_tagging_tag_depth_parent_check",
            ),
            # Enforce that the lineage ends with "{value}\t"
            models.CheckConstraint(
                condition=models.Q(lineage__endswith=Concat(F("value"), Value("\t"))),
                name="oel_tagging_tag_lineage_ends_with_value",
            ),
            # Verify that the lineage column contains exactly [depth + 1] TAB (\t) characters:
            models.CheckConstraint(
                condition=models.Q(
                    depth=Length(F("lineage")) - Length(Replace(F("lineage"), Value("\t"), Value(""))) - 1
                ),
                name="oel_tagging_tag_lineage_tab_count_check",
            ),
        ]

    def __repr__(self):
        """
        Developer-facing representation of a Tag.
        """
        return str(self)

    def __str__(self):
        """
        User-facing string representation of a Tag.
        """
        return f"<{self.__class__.__name__}> ({self.id}) {self.value}"

    def display_str(self):
        """
        String representation of a Tag used on user logs.
        """
        return f"<{self.__class__.__name__}> ({self.external_id} / {self.value})"

    def get_lineage(self) -> Lineage:
        """
        Queries and returns the lineage of the current tag as a list of Tag.value strings.

        The root Tag.value is first, followed by its child.value, and on down to self.value.
        """
        return self.lineage.rstrip("\t").split("\t")

    @cached_property
    def child_count(self) -> int:
        """
        How many unarchived child tags this tag has in the taxonomy.
        """
        if self.taxonomy and not self.taxonomy.allow_free_text:
            return self.taxonomy.tag_set.unarchived().filter(parent=self).count()
        return 0

    @cached_property
    def descendant_count(self) -> int:
        """
        How many unarchived descendant tags this tag has in the taxonomy.
        """
        if self.taxonomy and not self.taxonomy.allow_free_text:
            # depth__gt correctly excludes self; lineage prefix matches all descendants.
            return self.taxonomy.tag_set.unarchived().filter(
                depth__gt=self.depth,
                lineage__startswith=self.lineage,
            ).count()
        return 0

    def save(self, *args, **kwargs) -> None:
        """
        Compute and persist depth and lineage before saving, then cascade any changes to descendants.
        """
        self.clean()
        if not self.external_id:
            assert self.taxonomy is not None
            candidate = tag_external_id_candidate(self.value, 1)
            if self.taxonomy.tag_set.filter(external_id__iexact=candidate).exists():
                # Collision on the first attempt: load all other external_ids in this taxonomy once,
                # and generate further candidates in memory rather than re-querying per attempt.
                existing = {
                    eid.casefold() for eid in
                    self.taxonomy.tag_set.exclude(pk=self.pk).values_list("external_id", flat=True)
                }
                attempt = 2
                candidate = tag_external_id_candidate(self.value, attempt)
                while candidate.casefold() in existing:
                    attempt += 1
                    candidate = tag_external_id_candidate(self.value, attempt)
            self.external_id = candidate
        old_values = (
            Tag.objects.filter(pk=self.pk).values("depth", "lineage").first()
            if self.pk else None
        )
        if self.parent_id is None:
            self.depth = 0
            self.lineage = self.value + "\t"
        else:
            if Tag.parent.is_cached(self):  # pylint: disable=no-member
                parent_depth = self.parent.depth  # type: ignore[union-attr]
                parent_lineage = self.parent.lineage  # type: ignore[union-attr]
            else:
                parent_vals = Tag.objects.values("depth", "lineage").get(pk=self.parent_id)
                parent_depth = parent_vals["depth"]
                parent_lineage = parent_vals["lineage"]
            self.depth = parent_depth + 1
            self.lineage = parent_lineage + self.value + "\t"

        if self.depth > TAXONOMY_MAX_DEPTH:
            raise ValidationError(f"Cannot create tags more than {TAXONOMY_MAX_DEPTH + 1} levels deep.")

        super().save(*args, **kwargs)

        # Cascade lineage (and depth, if it changed) to all descendants in a single UPDATE.
        if old_values is not None and old_values["lineage"] and old_values["lineage"] != self.lineage:
            depth_delta = self.depth - old_values["depth"]
            update_kwargs: dict = {
                # Expression to compute the new lineage for each descendent:
                "lineage": Concat(
                    # New absolute lineage of the changed tag.
                    Value(self.lineage),
                    # Descendent's lineage, relative to the changed tag.
                    # Computed by left-trimming out old absolute lineage of changed tag.
                    Substr(F("lineage"), len(old_values["lineage"]) + 1),
                ),
            }
            if depth_delta != 0:
                update_kwargs["depth"] = F("depth") + depth_delta
            Tag.objects.filter(
                taxonomy=self.taxonomy,
                lineage__startswith=old_values["lineage"],
            ).exclude(pk=self.pk).update(
                **update_kwargs
            )

    def clean(self):
        """
        Validate this tag before saving
        """
        # Don't allow leading or trailing whitespace:
        self.value = self.value.strip()
        if self.external_id:
            self.external_id = self.external_id.strip()

        for reserved_char in RESERVED_TAG_CHARS:
            if reserved_char in self.value:
                raise ValidationError(f"Tags cannot contain a '{reserved_char}' character.")

        if self.external_id and "\t" in self.external_id:
            raise ValidationError("Tag external ID cannot contain a TAB character.")


class TagIsArchived(Tag.DoesNotExist):
    """
    Raised when a tag exists but is archived, or belongs to an archived taxonomy.

    Subclasses ``Tag.DoesNotExist`` so that code that treats an archived tag as missing keeps working,
    while callers that care about the difference can catch this first. Reachable as ``Tag.IsArchived``.
    """


Tag.IsArchived = TagIsArchived


# Sent by Taxonomy.delete_tags() with ``tag_ids``, the tags it has just archived. signal_handlers.py receives it,
# because importing tasks.py here would be circular.
_tags_archived_signal = Signal()

_T = TypeVar("_T")

# The most times a delete is tried before concurrent writes are allowed to fail it.
_MAX_DELETE_ATTEMPTS = 3


class ConcurrentDeleteError(Exception):
    """
    Raised when a tag or taxonomy delete gives up because other requests kept writing tagging records.

    UNSTABLE: this exception is new, so its shape may change without a deprecation cycle.

    Nothing was changed, and the same request can be made again. This is separate from a database error, so
    that callers can tell "try again" apart from "something is wrong".
    """


class _ConcurrentWrite(Exception):
    """Raised inside a delete attempt that finds another transaction changed what it had read."""


def _retry_delete_on_concurrent_write(attempt: Callable[[], _T]) -> _T:
    """
    Run ``attempt`` in a transaction and return its result, trying again if a concurrent write got in its way.

    An attempt writes first and then checks whether another transaction changed what it had read. If one did,
    or if the database refuses the delete, the attempt is rolled back and the next one reads the new state.

    When the caller is already in a transaction, each attempt is a savepoint, and the caller's transaction stays
    usable after a failed attempt. A database deadlock is the exception: it raises ``OperationalError``, which is
    not retried, and the database rolls back the caller's whole transaction.

    :raises ConcurrentDeleteError: If the last of the attempts fails one of its own checks.
    :raises IntegrityError: If the last attempt is refused, by the database or by a ``PROTECT`` or ``RESTRICT``
        foreign key (``ProtectedError`` and ``RestrictedError`` are both an ``IntegrityError``). It is raised as it
        is, since a refusal that survives every attempt may not be a concurrent write at all.
    """
    for attempt_number in range(1, _MAX_DELETE_ATTEMPTS + 1):
        is_last_attempt = attempt_number == _MAX_DELETE_ATTEMPTS
        try:
            with transaction.atomic():
                return attempt()
        except IntegrityError:
            # ``ProtectedError`` and ``RestrictedError`` are both an ``IntegrityError``, so this covers them too.
            if is_last_attempt:
                raise
        except _ConcurrentWrite as exc:
            if is_last_attempt:
                raise ConcurrentDeleteError(
                    f"Gave up after {_MAX_DELETE_ATTEMPTS} attempts, because other requests kept writing tagging "
                    "records."
                ) from exc
    raise AssertionError("The last attempt returns or raises.")


def _split_archive_and_delete(
    tags_to_remove_by_id: dict[int, Tag], deletion_locked_tag_ids: set[int],
) -> tuple[set[int], set[int]]:
    """
    Split the tags in ``tags_to_remove_by_id`` into the ids to archive and the ids to delete.

    A tag is archived if it is in ``deletion_locked_tag_ids`` or is above a tag that is. Every other tag is
    deleted.
    """
    tag_ids_to_archive: set[int] = set()
    for deletion_locked_tag_id in deletion_locked_tag_ids:
        # Walk up from each locked tag, stopping at the edge of the tags to remove or at a tag already handled.
        tag_id: int | None = deletion_locked_tag_id
        while tag_id is not None and tag_id in tags_to_remove_by_id and tag_id not in tag_ids_to_archive:
            tag_ids_to_archive.add(tag_id)
            tag_id = tags_to_remove_by_id[tag_id].parent_id
    tag_ids_to_delete = set(tags_to_remove_by_id) - tag_ids_to_archive
    return tag_ids_to_archive, tag_ids_to_delete


class Taxonomy(models.Model):
    """
    Represents a namespace and rules for a group of tags.
    """

    id = models.BigAutoField(primary_key=True)
    name = case_insensitive_char_field(
        null=False,
        max_length=255,
        db_index=True,
        help_text=_(
            "User-facing label used when applying tags from this taxonomy to Open edX objects."
        ),
    )
    description = MultiCollationTextField(
        blank=True,
        help_text=_(
            "Provides extra information for the user when applying tags from this taxonomy to an object."
        ),
    )
    enabled = models.BooleanField(
        default=True,
        help_text=_("Only enabled taxonomies will be shown to authors."),
    )
    allow_multiple = models.BooleanField(
        default=True,
        help_text=_(
            "Indicates that multiple tags from this taxonomy may be added to an object."
        ),
    )
    allow_free_text = models.BooleanField(
        default=False,
        help_text=_(
            "Indicates that tags in this taxonomy need not be predefined; authors may enter their own tag values."
        ),
    )
    visible_to_authors = models.BooleanField(
        default=True,
        editable=False,
        help_text=_(
            "Indicates whether this taxonomy should be visible to object authors."
        ),
    )
    # External ID that should only be used on import/export.
    # NOT use for any other purposes, you can use the numeric ID of the model instead;
    # this id is editable.
    export_id = models.CharField(
        null=False,
        blank=False,
        max_length=255,
        help_text=_(
            "User-facing ID that is used on import/export."
            " Should only contain alphanumeric characters or '_' '-' '.'"
        ),
        unique=True,
    )
    read_only = models.BooleanField(
        default=False,
        help_text=_(
            "Indicates that the tags in this taxonomy are maintained by the system or an external integration;"
            " taxonomy admins will not be permitted to add, edit, or delete its tags."
        ),
    )
    archived = models.BooleanField(
        default=False,
        help_text=_(
            "Hides this taxonomy from active use by default, without removing it."
            " Unlike disabling it with 'enabled', archiving marks the taxonomy as retired."
        ),
    )

    objects = TaxonomyQuerySet.as_manager()

    class Meta:
        verbose_name_plural = "Taxonomies"

    def __repr__(self):
        """
        Developer-facing representation of a Taxonomy.
        """
        return str(self)

    def __str__(self):
        """
        User-facing string representation of a Taxonomy.
        """
        return f"<{self.__class__.__name__}> ({self.id}) {self.name}"

    def clean(self):
        super().clean()

        if not re.match(r'^[\w\-.]+$', self.export_id):
            raise ValidationError(
                "The export_id should only contain alphanumeric characters or '_' '-' '.'"
            )

    def get_filtered_tags(
        self,
        depth: int | None = None,
        parent_tag_value: str | None = None,
        search_term: str | None = None,
        excluded_values: list[str] | None = None,
    ) -> TagDataQuerySet:
        """
        Returns a filtered QuerySet of tag values.
        For free text or dynamic taxonomies, this will only return tag values
        that have actually been used.

        By default returns all the tags of the given taxonomy

        Use `depth=1` to return a single level of tags, without any child
        tags included. Use `depth=None` to return all descendants of the tags.

        Use `parent_tag_value` to return only the children/descendants of a specific tag.

        Use `search_term` to filter the results by values that contains `search_term`.

        Use `excluded_values` to exclude tags with that value (and their parents, if applicable) from the results.

        Archived tags, and every tag of an archived taxonomy, are excluded. For free text taxonomies, values from
        archived object tags are excluded. Raises Tag.DoesNotExist if `parent_tag_value` is missing, or its subclass
        Tag.IsArchived if that tag or this taxonomy is archived.

        Note: This is mostly an 'internal' API and generally code outside of openedx_tagging
        should use the APIs in openedx_tagging.api which in turn use this.
        """
        if self.allow_free_text:
            if parent_tag_value is not None:
                raise ValueError("Cannot specify a parent tag ID for free text taxonomies")
            result = self._get_filtered_tags_free_text(search_term=search_term)
            if excluded_values:
                return result.exclude(value__in=excluded_values)
            else:
                return result
        elif depth == 1:
            result = self._get_filtered_tags_one_level(
                parent_tag_value=parent_tag_value,
                search_term=search_term,
            )
            if excluded_values:
                return result.exclude(value__in=excluded_values)
            else:
                return result
        elif depth is None:
            return self._get_filtered_tags_deep(
                parent_tag_value=parent_tag_value,
                search_term=search_term,
                excluded_values=excluded_values,
            )
        else:
            raise ValueError("Unsupported depth value for get_filtered_tags()")

    def _unarchived_tag_for_value(self, value: str) -> Tag:
        tag = self.tag_for_value(value)
        if tag.archived or self.archived:
            raise Tag.IsArchived(f"Tag '{value}' is archived or belongs to an archived taxonomy.")
        return tag

    def _get_filtered_tags_free_text(
        self,
        search_term: str | None,
    ) -> TagDataQuerySet:
        """
        Implementation of get_filtered_tags() for free text taxonomies.
        """
        assert self.allow_free_text
        qs: models.QuerySet = self.objecttag_set.unarchived()
        if search_term:
            qs = qs.filter(_value__icontains=search_term)
        # Rename "_value" to "value"
        qs = qs.annotate(value=F('_value'))
        # Add in all these fixed fields that don't really apply to free text tags, but we include for consistency:
        qs = qs.annotate(
            depth=Value(0),
            child_count=Value(0),
            external_id=Value(None, output_field=models.CharField()),
            parent_value=Value(None, output_field=models.CharField()),
            _id=Value(None, output_field=models.CharField()),
        )
        qs = qs.values("value", "child_count", "depth", "parent_value", "external_id", "_id").order_by("value")

        return qs.distinct()  # type: ignore[return-value]

    def _get_filtered_tags_one_level(
        self,
        parent_tag_value: str | None,
        search_term: str | None,
    ) -> TagDataQuerySet:
        """
        Implementation of get_filtered_tags() for closed taxonomies, where
        depth=1. When depth=1, we're only looking at a single "level" of the
        taxononomy, like all root tags or all children of a specific tag.
        """
        # A closed, and possibly hierarchical taxonomy. We're just fetching a single "level" of tags.
        if parent_tag_value:
            parent_tag = self._unarchived_tag_for_value(parent_tag_value)
            qs: models.QuerySet = self.tag_set.unarchived().filter(parent_id=parent_tag.pk)
            # Use parent_tag.value not parent_tag_value because they may differ in case
            qs = qs.annotate(parent_value=Value(parent_tag.value))
        else:
            qs = self.tag_set.unarchived().filter(parent=None)
            qs = qs.annotate(parent_value=Value(None, output_field=models.CharField()))
        child_count = models.Count("children", filter=models.Q(children__archived=False), distinct=True)
        qs = qs.annotate(child_count=child_count)  # type: ignore[no-redef]
        # Filter by search term:
        if search_term:
            qs = qs.filter(value__icontains=search_term)
        qs = qs.annotate(_id=F("id"))  # ID has an underscore to encourage use of 'value' rather than this internal ID
        qs = qs.values("value", "child_count", "depth", "parent_value", "external_id", "_id")
        qs = qs.order_by("value")

        return qs  # type: ignore[return-value]

    def _get_filtered_tags_deep(
        self,
        parent_tag_value: str | None,
        search_term: str | None,
        excluded_values: list[str] | None,
    ) -> TagDataQuerySet:
        """
        Implementation of get_filtered_tags() for closed taxonomies, where
        we're including tags from multiple levels of the hierarchy.
        """
        if parent_tag_value:
            # Get a subtree below this tag:
            main_parent_tag = self._unarchived_tag_for_value(parent_tag_value)
            initial_qs = self.tag_set.unarchived().filter(
                lineage__startswith=main_parent_tag.lineage,
                depth__gt=main_parent_tag.depth,
            )
        else:
            initial_qs = self.tag_set.unarchived()

        if search_term:
            # We need to do an additional query to find all the tags that match the search term, then limit the
            # search to those tags and their ancestors.
            matching_tags = initial_qs.filter(value__icontains=search_term).values(
                "id",
                "parent_id",
                "parent__parent_id",
                "parent__parent__parent_id",
                # Note: ancestors beyond parent__parent__parent get handled in the loop below, albeit with extra queries
                # It's possible to refactor this to support unlimited depth in a single query using lineage, but
                # it's too slow. Doing additional queries in the case of high depth is an acceptable trade-off for
                # better performance overall and with shallower depths.
            )
            if excluded_values:
                matching_tags = matching_tags.exclude(value__in=excluded_values)
            matching_ids: list[int] = []
            for row in matching_tags:
                for pk in row.values():
                    if pk is not None:
                        matching_ids.append(cast(int, pk))
                next_ancestor_id: int | None = row["parent__parent__parent_id"]
                while next_ancestor_id:  # If there are even deeper ancestors, add them (inefficiently):
                    next_ancestor_id = Tag.objects.get(pk=next_ancestor_id).parent_id
                    if next_ancestor_id:
                        matching_ids.append(next_ancestor_id)

            initial_qs = initial_qs.filter(pk__in=matching_ids)
        elif excluded_values:
            raise NotImplementedError("Using excluded_values without search_term is not currently supported.")
            # We could implement this in the future but I'd prefer to get rid of the "excluded_values" API altogether.
            # It remains to be seen if it's useful to do that on the backend, or if we can do it better/simpler on the
            # frontend.

        # Count the direct children, and annotate the result on each row as "child_count".
        child_count_sq = (
            initial_qs.filter(parent_id=models.OuterRef("pk"))
            .order_by()
            .annotate(count=models.Func(F("id"), function="Count"))
        )
        qs = initial_qs.annotate(child_count=models.Subquery(child_count_sq.values("count")))  # type: ignore[no-redef]

        # Add the parent value
        qs = qs.annotate(parent_value=F("parent__value"))
        qs = qs.annotate(_id=F("id"))  # ID has an underscore to encourage use of 'value' rather than this internal ID
        qs = qs.values(  # type: ignore[assignment]
            "value", "child_count", "depth", "parent_value", "external_id", "_id"
        )
        # lineage is a case-insensitive column storing "Root\tParent\t...\tThisValue\t", so
        # ordering by it gives the tree sort order that we want.
        qs = qs.order_by("lineage")

        return qs  # type: ignore[return-value]

    def add_tag(
        self,
        tag_value: str,
        parent_tag_value: str | None = None,
        external_id: str | None = None
    ) -> Tag:
        """
        Add new Tag to Taxonomy. If an existing Tag with the `tag_value` already
        exists in the Taxonomy, an exception is raised, otherwise the newly
        created Tag is returned

        Raises ValueError if the taxonomy is archived, or if `parent_tag_value` is an archived tag or under one.
        A value or `external_id` held by an archived tag is refused with its own message.
        """
        if self.allow_free_text:
            raise ValueError(
                "add_tag() doesn't work for free text taxonomies. They don't use Tag instances."
            )

        if self.read_only:
            raise ValueError(
                "add_tag() doesn't work for read-only taxonomies. They cannot be modified."
            )

        if self.archived:
            raise ValueError(
                "add_tag() doesn't work for archived taxonomies. They cannot be modified."
            )

        # Tag.clean strips both before saving, so compare what would be saved.
        tag_value = tag_value.strip()
        external_id = external_id.strip() if external_id else external_id
        existing = self.tag_set.filter(value__iexact=tag_value).first()
        if existing and existing.archived:
            raise ValueError(
                f"Tag value '{tag_value}' belongs to an archived tag in this taxonomy. Use a different value."
            )
        if existing:
            raise ValueError(f"Tag with value '{tag_value}' already exists for taxonomy.")

        existing = self.tag_set.filter(external_id__iexact=external_id).first() if external_id else None
        if existing and existing.archived:
            raise ValueError(
                f"Tag external_id '{external_id}' belongs to an archived tag in this taxonomy. "
                "Use a different external_id."
            )
        if existing:
            raise ValueError(f"Tag with external_id '{external_id}' already exists for taxonomy.")

        parent = None
        if parent_tag_value:
            # Get parent tag from taxonomy, raises Tag.DoesNotExist if doesn't
            # belong to taxonomy
            parent = self.tag_set.get(value__iexact=parent_tag_value)
            # The lineage holds the values of the parent and its ancestors, so this also finds an archived ancestor.
            archived = self.tag_set.filter(archived=True, value__in=parent.get_lineage()).first()
            if archived:
                raise ValueError(f"Cannot add a tag under the archived tag '{archived.value}'.")

        with transaction.atomic():
            tag = Tag.objects.create(
                taxonomy=self,
                value=tag_value,
                parent=parent,
                external_id=external_id or "",  # save() fills in a blank one
            )
            tag.full_clean()
            # The taxonomy, the parent, or a tag above the parent may have been archived since the checks above, so
            # they are made again, and the new tag is rolled back if any was.
            new_tag = self.tag_set.filter(pk=tag.pk)
            if not new_tag.unarchived().exists() or new_tag.in_archived_subtree().exists():
                raise ValueError(
                    "add_tag() doesn't work for archived taxonomies or under archived tags. They cannot be modified."
                )

        return tag

    def update_tag(self, tag: str, new_value: str) -> Tag:
        """
        Update an existing Tag in Taxonomy and return it. Currently only
        supports updating the Tag's value.

        Raises ValueError if the taxonomy or the tag is archived, and Tag.DoesNotExist if the tag is not in this
        taxonomy or is deleted while this method runs.
        """
        if self.allow_free_text:
            raise ValueError(
                "update_tag() doesn't work for free text taxonomies. They don't use Tag instances."
            )

        if self.read_only:
            raise ValueError(
                "update_tag() doesn't work for read-only taxonomies. They cannot be modified."
            )

        # Checked before the lookup so that every tag name is rejected the same way in an archived taxonomy.
        if self.archived:
            raise ValueError("update_tag() doesn't work for archived taxonomies. They cannot be modified.")

        # Update Tag instance with new value, raises Tag.DoesNotExist if
        # tag doesn't belong to taxonomy
        tag_to_update = self.tag_set.get(value__iexact=tag)
        if tag_to_update.archived:
            raise ValueError(f"Cannot update the archived tag '{tag_to_update.value}'.")
        tag_to_update.value = new_value
        try:
            with transaction.atomic():
                # `archived` is left out, so an archive made since the tag was read isn't overwritten.
                tag_to_update.save(update_fields=["value", "lineage", "depth", "parent", "external_id"])
                # The tag or the taxonomy may have been archived since the checks above, so they are made again,
                # and the rename is rolled back if either was.
                if not self.tag_set.unarchived().filter(pk=tag_to_update.pk).exists():
                    raise ValueError(
                        "update_tag() doesn't work for archived taxonomies or tags. They cannot be modified."
                    )
        except DatabaseError as exc:
            # A save with `update_fields` raises this when it updates no row, which means the tag was deleted
            # since it was read.
            if self.tag_set.filter(pk=tag_to_update.pk).exists():
                raise
            raise Tag.DoesNotExist(f"Tag '{tag}' was deleted before it could be updated.") from exc
        return tag_to_update

    def delete_tags(self, tags: list[str], with_subtags: bool = False):
        """
        Delete the Taxonomy Tags provided. With `with_subtags`, their sub-tags are deleted as well.

        A tag is archived instead if it, or any tag beneath it, has a deletion-locked association (``ObjectTag``).
        The content objects that carry a newly archived tag are notified once the transaction commits.

        :raises ValueError: If the taxonomy is free-text or read-only, if a value is not a tag of this taxonomy, or
            if a tag has unarchived sub-tags, at any depth, and `with_subtags` is not `True`.
        :raises ConcurrentDeleteError: If tags or deletion locks kept being added beneath these tags on every
            attempt.
        :raises ProtectedError: If another model still protects from deletion a tag that is not archived by the rule
            above.
        :raises IntegrityError: If the database refused every attempt to delete the tags.
        """
        if self.allow_free_text:
            raise ValueError(
                "delete_tags() doesn't work for free text taxonomies. They don't use Tag instances."
            )

        if self.read_only:
            raise ValueError(
                "delete_tags() doesn't work for read-only taxonomies. They cannot be modified."
            )

        _retry_delete_on_concurrent_write(partial(self._delete_or_archive_tags, tags, with_subtags))

    def _delete_or_archive_tags(self, tags: list[str], with_subtags: bool) -> None:
        """
        Make one attempt at ``delete_tags()``. Needs a transaction.

        The checks after the writes catch a tag or a deletion lock that another transaction added after the
        reads, and raise so that this attempt is rolled back and made again. They do not catch this case: a
        deletion-locked association had already lost its tag, because that tag was deleted earlier, and another
        transaction links it to one of these tags after the reads.
        """
        tags_to_remove_by_id = self._get_tags_and_all_their_subtags_by_id(tags, with_subtags)
        # `deletion_locked` is a field of the association (``ObjectTag``), not of the tag.
        deletion_locked_object_tags = ObjectTag.objects.filter(
            tag_id__in=list(tags_to_remove_by_id), deletion_locked=True,
        )
        tag_ids_to_archive, tag_ids_to_delete = _split_archive_and_delete(
            tags_to_remove_by_id, set(deletion_locked_object_tags.values_list("tag_id", flat=True)),
        )
        if tag_ids_to_archive:
            self.tag_set.filter(id__in=tag_ids_to_archive).update(archived=True)
            # A bulk update sends no model signal, so the archive is announced here. Tags that were already archived
            # are skipped, because this call changes nothing about them.
            newly_archived_ids = [
                tag_id for tag_id in tag_ids_to_archive if not tags_to_remove_by_id[tag_id].archived
            ]
            if newly_archived_ids:
                _tags_archived_signal.send(sender=Taxonomy, tag_ids=newly_archived_ids)

        if tag_ids_to_delete:
            # Deleting a tag clears the tag of its associations. A deletion-locked association in this taxonomy
            # that has no tag after the delete, and had one before, is one this delete should have archived for.
            locked_object_tags_without_tag = self.objecttag_set.filter(deletion_locked=True, tag__isnull=True)
            ids_without_tag_before_delete = set(locked_object_tags_without_tag.values_list("pk", flat=True))
            # Deleting the tag at the top of each subtree is enough, since the cascade from ``Tag.parent`` removes
            # the tags beneath it. A tag is at the top if its parent is not deleted with it.
            top_tag_ids_to_delete = [
                tag_id
                for tag_id in tag_ids_to_delete
                if tags_to_remove_by_id[tag_id].parent_id not in tag_ids_to_delete
            ]
            _total, deleted = self.tag_set.filter(id__in=top_tag_ids_to_delete).delete()
            # The count shows that the cascade removed as many tags as were read. A tag that was read and is still
            # there shows that they were not the same tags: another request moved it out from beneath these tags.
            if (
                deleted.get(Tag._meta.label, 0) != len(tag_ids_to_delete)
                or Tag.objects.filter(id__in=tag_ids_to_delete).exists()
            ):
                raise _ConcurrentWrite("Tags were added, removed, or moved beneath the tags being deleted.")
            if locked_object_tags_without_tag.exclude(pk__in=ids_without_tag_before_delete).exists():
                raise _ConcurrentWrite("A tag association was deletion-locked while its tag was being deleted.")

        # Every tag that was read beneath an archived tag has been archived or deleted by now. One that is there
        # was added by another request meanwhile, and the deleted-row count above can't show that.
        tags_beneath_archived_tags = self.tag_set.filter(parent_id__in=tag_ids_to_archive)
        if tag_ids_to_archive and tags_beneath_archived_tags.exclude(id__in=tag_ids_to_archive).exists():
            raise _ConcurrentWrite("A tag was added beneath a tag being archived.")

    def _get_tags_and_all_their_subtags_by_id(self, tags: list[str], with_subtags: bool) -> dict[int, Tag]:
        """
        Return this taxonomy's tags named in ``tags``, and every tag beneath them, by id.

        Sub-tags are found through ``parent_id``, as the cascade from ``Tag.parent`` finds them, and archived ones
        are included.

        Raises ValueError if a value in ``tags`` is not a tag of this taxonomy, or if a tag has unarchived sub-tags
        and ``with_subtags`` is false.
        """
        parent_tags = list(self.tag_set.filter(value__in=tags))
        if len(parent_tags) != len(tags):
            # If they do not match that means there is one or more Tag ID(s)
            # provided that do not belong to this Taxonomy
            raise ValueError("Invalid tag id provided or tag id does not belong to taxonomy")

        tags_to_remove_by_id = {tag.pk: tag for tag in parent_tags}
        while parent_tags:
            child_tags = list(self.tag_set.filter(parent_id__in=[tag.pk for tag in parent_tags]))
            if not with_subtags and any(not tag.archived for tag in child_tags):
                raise ValueError(
                    "Tag(s) contain children, `with_subtags` must be `True` for "
                    "all Tags and their subtags (children) to be deleted."
                )
            parent_tags = [tag for tag in child_tags if tag.pk not in tags_to_remove_by_id]
            tags_to_remove_by_id.update((tag.pk, tag) for tag in parent_tags)
        return tags_to_remove_by_id

    def validate_value(self, value: str) -> bool:
        """
        Check if 'value' is part of this Taxonomy.
        A 'Tag' object may not exist for the value (e.g. if this is a free text
        taxonomy, then any value is allowed but no Tags are created), but if
        this returns True then the value conceptually exists in this taxonomy
        and can be used to tag objects.
        """
        if self.allow_free_text:
            return value != "" and isinstance(value, str)
        return self.tag_set.filter(value__iexact=value).exists()

    def tag_for_value(self, value: str, select_related: list[str] | None = None) -> Tag:
        """
        Get the Tag object for the given value.

        Will raise Tag.DoesNotExist if the value is not valid for this taxonomy.
        """
        if self.allow_free_text:
            raise ValueError("tag_for_value() doesn't work for free text taxonomies. They don't use Tag instances.")
        if select_related is not None:
            qs = self.tag_set.select_related(*select_related)
        else:
            qs = self.tag_set.all()
        return qs.get(value__iexact=value)

    def validate_external_id(self, external_id: str) -> bool:
        """
        Check if 'external_id' is part of this Taxonomy.
        """
        if self.allow_free_text:
            return False  # Free text taxonomies don't use 'external_id' on their tags
        return self.tag_set.filter(external_id__iexact=external_id).exists()

    def tag_for_external_id(self, external_id: str) -> Tag:
        """
        Get the Tag object for the given external_id.

        Will raise Tag.DoesNotExist if the tag is not valid for this taxonomy.
        """
        if self.allow_free_text:
            raise ValueError("tag_for_external_id() doesn't work for free text taxonomies.")
        return self.tag_set.get(external_id__iexact=external_id)


class ObjectTag(models.Model):
    """
    Represents the association between a tag and an Open edX object.

    Tagging content in Open edX involves linking the object to a particular name:value "tag", where the "name" is the
    tag's label, and the value is the content of the tag itself.

    Tagging objects can be time-consuming for users, and so we guard against the deletion of Taxonomies and Tags by
    providing fields to cache the name:value stored for an object.

    However, sometimes Taxonomy names or Tag values change (e.g if there's a typo, or a policy change about how a label
    is used), and so we still store a link to the original Taxonomy and Tag, so that these changes will take precedence
    over the original name:value used.

    Also, if an ObjectTag is associated with free-text Taxonomy, then the tag's value won't be stored as a standalone
    Tag in the database -- it'll be stored here.

    Calling ``delete()`` on an ObjectTag, or on a queryset of them, archives an object tag that is deletion-locked
    instead of removing it. The returned counts include archived object tags, and raw SQL bypasses this.
    """

    id = models.BigAutoField(primary_key=True)
    object_id = case_sensitive_char_field(
        max_length=255,
        db_index=True,
        editable=False,
        help_text=_("Identifier for the object being tagged"),
    )
    taxonomy = models.ForeignKey(
        Taxonomy,
        null=True,
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text=_(
            "Taxonomy that this object tag belongs to. "
            "Used for validating the tag and provides the tag's 'name' if set."
        ),
    )
    tag = models.ForeignKey(
        Tag,
        null=True,  # NULL in the case of free text taxonomies or when the Tag gets deleted.
        blank=True,
        default=None,
        on_delete=models.SET_NULL,
        help_text=_(
            "Tag associated with this object tag. Provides the tag's 'value' if set."
        ),
    )
    is_copied = models.BooleanField(
        default=False,
        help_text=_(
            "True if this object tag has been copied from one object to another"
            " using 'copy_tags' api function"
        ),
    )
    _export_id = case_insensitive_char_field(
        max_length=255,
        help_text=_(
            "User-facing label used for this tag, stored in case taxonomy is (or becomes) null."
            " If the taxonomy field is set, then taxonomy.export_id takes precedence over this field."
        ),
    )
    _value = case_insensitive_char_field(
        max_length=500,
        help_text=_(
            "User-facing value used for this tag, stored in case tag is null, e.g if taxonomy is free text, or if it"
            " becomes null (e.g. if the Tag is deleted)."
            " If the tag field is set, then tag.value takes precedence over this field."
        ),
    )
    archived = models.BooleanField(
        default=False,
        help_text=_("Hides this association from active use by default, without removing it."),
    )
    deletion_locked = models.BooleanField(
        default=False,
        help_text=_(
            "Set when something outside the tagging app depends on this association;"
            " a delete archives it instead of removing it."
        ),
    )

    objects = ObjectTagQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(fields=["taxonomy", "object_id"]),
            models.Index(fields=["taxonomy", "_value"]),
        ]
        unique_together = [
            ("object_id", "taxonomy", "tag_id"),
            ("object_id", "taxonomy", "_value"),
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.pk:  # This is a new instance:
            # Set _export_id and _value automatically on creation, if they weren't set:
            if not self._export_id and self.taxonomy:
                self._export_id = self.taxonomy.export_id
            if not self._value and self.tag:
                self._value = self.tag.value

    def delete(self, using=None, keep_parents=False) -> tuple[int, dict[str, int]]:
        """
        Delete this object tag, or archive it instead if it is deletion-locked.

        A deletion-locked object tag is kept in the database, and ``self.archived`` is set to match. Archiving
        is counted as a deletion in the result. ``using`` is ignored.

        :raises ValueError: If the object tag hasn't been saved.
        """
        if self.pk is None:
            raise ValueError(
                f"{type(self).__name__} object can't be deleted because its id attribute is set to None."
            )
        archived_ids, delete_result = _archive_or_delete_object_tags(type(self).objects.filter(pk=self.pk))
        if self.pk in archived_ids:
            self.archived = True
        else:
            self.pk = None
        return delete_result

    def __repr__(self):
        """
        Developer-facing representation of an ObjectTag.
        """
        return str(self)

    def __str__(self):
        """
        User-facing string representation of an ObjectTag.
        """
        if self.taxonomy:
            name = self.taxonomy.name
        else:
            name = self.export_id
        return f"<{self.__class__.__name__}> {self.object_id}: {name}={self.value}"

    @property
    def export_id(self) -> str:
        """
        Returns this tag's name/label.

        If taxonomy is set, then returns its name.
        Otherwise, returns the cached _export_id field.
        """
        return self.taxonomy.export_id if self.taxonomy else self._export_id

    @export_id.setter
    def export_id(self, export_id: str):
        """
        Stores to the _export_id field.
        """
        self._export_id = export_id

    @property
    def value(self) -> str:
        """
        Returns this tag's value.

        If tag is set, then returns its value.
        Otherwise, returns the cached _value field.
        """
        return self.tag.value if self.tag else self._value

    @value.setter
    def value(self, value: str):
        """
        Stores to the _value field.
        """
        self._value = value

    @property
    def is_deleted(self) -> bool:
        """
        Has this Tag been deleted from the Taxonomy? If so, we preserve this
        ObjecTag in the DB but it shouldn't be shown to the user.
        """
        return self.taxonomy is None or (self.tag is None and not self.taxonomy.allow_free_text)

    def clean(self):
        """
        Validate this ObjectTag.

        Note: this doesn't happen automatically on save(); only when edited in
        the django admin. So it's best practice to call obj_tag.full_clean()
        before saving.
        """
        if self.tag:
            if self.tag.taxonomy_id != self.taxonomy_id:
                raise ValidationError("ObjectTag's Taxonomy does not match Tag taxonomy")
            if self.tag.value != self._value:
                raise ValidationError("ObjectTag's _value is out of sync with Tag.value")
        else:
            # Note: self.taxonomy and/or self.tag may be NULL which is OK, because it means the Tag/Taxonomy
            # was deleted, but we still preserve this _value here in case the Taxonomy or Tag get re-created in future.
            if self._value == "":
                raise ValidationError("Invalid _value - empty string")
            for reserved_char in RESERVED_TAG_CHARS:
                if reserved_char in self.value:
                    raise ValidationError(f"Invalid _value - '{reserved_char}' is not allowed")
        if self.taxonomy and self.taxonomy.export_id != self._export_id:
            raise ValidationError("ObjectTag's _export_id is out of sync with Taxonomy.export_id")
        if "," in self.object_id or "*" in self.object_id:
            # Some APIs may use these characters to allow wildcard matches or multiple matches in the future.
            raise ValidationError("Object ID contains invalid characters")

    def get_lineage(self) -> Lineage:
        """
        Returns the lineage of the current tag as a list of value strings.

        If linked to a Tag, returns its lineage.
        Otherwise, returns an array containing its value string.
        """
        return self.tag.get_lineage() if self.tag else [self._value]

    def resync(self) -> bool:
        """
        Reconciles the stored ObjectTag properties with any changes made to its associated taxonomy or tag.

        This method is useful to propagate changes to a Taxonomy name or Tag value.

        It's also useful for a set of ObjectTags are imported from an external source prior to when a Taxonomy exists to
        validate or store its available Tags.

        Returns True if anything was changed, False otherwise.
        """
        changed = False

        # We used to have code here that would try to find a new taxonomy if the current taxonomy has been deleted.
        # But for now that's removed, as it risks things like linking a tag to the wrong org's taxonomy.

        # Sync the stored _export_id with the taxonomy.name
        if self.taxonomy and self._export_id != self.taxonomy.export_id:
            self.export_id = self.taxonomy.export_id
            changed = True

        # Sync taxonomy with matching _export_id
        if not self.taxonomy:
            taxonomy = Taxonomy.objects.filter(export_id=self.export_id).first()
            if taxonomy:
                self.taxonomy = taxonomy
                changed = True

        # Closed taxonomies require a tag matching _value
        if self.taxonomy and not self.taxonomy.allow_free_text and not self.tag_id:
            tag = self.taxonomy.tag_set.filter(value=self.value).first()
            if tag:
                self.tag = tag
                changed = True

        # Sync the stored _value with the tag.name
        elif self.tag and self._value != self.tag.value:
            self.value = self.tag.value
            changed = True

        return changed

    @classmethod
    def cast(cls, object_tag: ObjectTag) -> Self:
        """
        Returns a cls instance with the same properties as the given ObjectTag.
        """
        return cls().copy(object_tag)

    def copy(self, object_tag: ObjectTag) -> Self:
        """
        Copy the fields from the given ObjectTag into the current instance.
        """
        self.id = object_tag.id
        self.tag = object_tag.tag
        self.taxonomy = object_tag.taxonomy
        self.object_id = object_tag.object_id
        self.is_copied = object_tag.is_copied
        self.archived = object_tag.archived
        self.deletion_locked = object_tag.deletion_locked
        self._value = object_tag._value  # pylint: disable=protected-access
        self._export_id = object_tag._export_id  # pylint: disable=protected-access
        return self
