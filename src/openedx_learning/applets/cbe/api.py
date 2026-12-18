"""
Public API for Competency-Based Education (CBE).
"""
from __future__ import annotations

import logging
from collections import deque
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, cast

from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q, QuerySet
from django.db.transaction import TransactionManagementError
from django.utils.translation import gettext_lazy as _
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey

from openedx_catalog.api import get_course_run, get_course_run_ids
from openedx_catalog.models_api import CourseRun
from openedx_tagging import api as tagging_api
from openedx_tagging.api import create_taxonomy, get_ancestor_tags, get_descendant_tags, lock_object_tags_for_deletion
from openedx_tagging.models import ObjectTag, Tag, Taxonomy
from openedx_tagging.rules import ObjectTagPermissionItem, UserType

from .data import (
    CompetencyCriteriaCopyResult,
    CriterionDeletionResult,
    EffectiveRule,
    GradedObjectScore,
    GroupDeletionResult,
)
from .models import (
    CompetencyCourseRun,
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    LogicOperator,
    MasteryStatus,
    StudentCompetencyCriteriaGroupStatus,
    StudentCompetencyCriterionStatus,
)
from .rollup import roll_up_competency_statuses
from .rule_payloads import evaluate_rule
from .statuses import raise_status

__all__ = [
    "BlockedCourse",
    "CompetencyCriteriaCopyResult",
    "CompetencyCriteriaGroupArchivedError",
    "CompetencyCriteriaTree",
    "CompetencyCriterionArchivedError",
    "CriterionDeletionResult",
    "EffectiveRule",
    "GradedObjectScore",
    "GroupDeletionResult",
    "associate_competency_criterion",
    "bulk_update_competency_criteria",
    "copy_competency_criteria_for_course_rerun",
    "create_competency_criterion",
    "create_competency_taxonomy",
    "delete_or_archive_competency_criteria_group",
    "delete_or_archive_competency_criterion",
    "get_blocked_courses",
    "get_competency_criteria_tree",
    "get_competency_rule_profiles",
    "get_courses_with_live_criteria",
    "get_effective_competency_rule",
    "is_competency_taxonomy",
    "record_graded_object_statuses",
    "resolve_competency_tag",
    "resolve_supplied_leaf_group",
    "roll_up_competency_statuses",
    "select_competency_taxonomies",
    "update_competency_criteria_group",
]

log = logging.getLogger(__name__)


class CompetencyCriterionArchivedError(Exception):
    """
    Raised when a request would edit an archived CompetencyCriterion, or one under an archived group.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this exception, or when it is raised, without a deprecation
    cycle.
    """


class CompetencyCriteriaGroupArchivedError(Exception):
    """
    Raised when a request would edit a CompetencyCriteriaGroup that has been archived.

    UNSTABLE: the criteria-authoring family is incomplete, so its archive behavior may change this
    exception, or when it is raised, without a deprecation cycle.
    """


def create_competency_taxonomy(  # pylint: disable=too-many-positional-arguments
    name: str,
    description: str | None = None,
    enabled=True,
    allow_multiple=True,
    allow_free_text=False,
    read_only=False,
    export_id: str | None = None,
) -> CompetencyTaxonomy:
    """
    Create, save, and return a new CompetencyTaxonomy with the given attributes.
    """
    taxonomy = create_taxonomy(
        name=name,
        description=description,
        enabled=enabled,
        allow_multiple=allow_multiple,
        allow_free_text=allow_free_text,
        read_only=read_only,
        export_id=export_id,
        taxonomy_cls=CompetencyTaxonomy,
    )
    assert isinstance(taxonomy, CompetencyTaxonomy)
    return taxonomy


def get_competency_rule_profiles() -> QuerySet[CompetencyRuleProfile]:
    """
    Return every live CompetencyRuleProfile, in ascending ``id`` order.

    UNSTABLE: the rule profile family is incomplete, so the create, update, and archive entry
    points still to come may change this function's shape without a deprecation cycle.

    Archived profiles are left out: retirement is archive-only.

    The ordering is part of the contract rather than a cosmetic detail: an unordered queryset
    gives a paginating caller overlapping and skipped pages.
    """
    return CompetencyRuleProfile.objects.filter(archived=False).order_by("id")


def is_competency_taxonomy(taxonomy: Taxonomy) -> bool:
    """
    Return True if ``taxonomy`` is competency-enabled, i.e. has a CompetencyTaxonomy row.

    Costs one query per call unless ``taxonomy`` came from a queryset passed through
    :func:`select_competency_taxonomies`. Returns False for an unsaved ``taxonomy``.
    """
    # "competencytaxonomy" is the accessor Django generates for the multi-table-inheritance
    # link from Taxonomy to CompetencyTaxonomy.
    return hasattr(taxonomy, "competencytaxonomy")


def select_competency_taxonomies(taxonomies: QuerySet[Taxonomy]) -> QuerySet[Taxonomy]:
    """
    Return ``taxonomies`` with each CompetencyTaxonomy row joined in.

    Pair this with :func:`is_competency_taxonomy` when checking more than one taxonomy,
    so the check costs no additional query per row.
    """
    return taxonomies.select_related("competencytaxonomy")


def resolve_competency_tag(tag_id: int) -> Tag:
    """
    Return the competency Tag identified by ``tag_id``.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    Raises Tag.DoesNotExist if no such Tag exists, or if it isn't on a CompetencyTaxonomy.
    Shared by the view and :func:`associate_competency_criterion` so both agree on what counts
    as valid.
    """
    tag = Tag.objects.get(pk=tag_id)
    # Explicit None check narrows the type for mypy.
    if tag.taxonomy is None or not is_competency_taxonomy(tag.taxonomy):
        raise Tag.DoesNotExist("Tag is not on a CompetencyTaxonomy.")
    return tag


@dataclass(frozen=True, kw_only=True, slots=True)
class CompetencyCriteriaTree:
    """
    One competency's active group tree, its criteria, and the course runs whose rules are archived.

    UNSTABLE: the criteria-authoring family is incomplete, so this shape may change without a
    deprecation cycle. ``groups`` and ``criteria`` are flat lists: each group carries its
    ``parent_id`` and each criterion its ``group_id``, and both always name a group in ``groups``.

    ``criteria_count`` is ``len(criteria)``. ``total_criteria_count`` counts the criteria under
    every group in the active tree before any course scoping.

    ``archived_course_keys`` lists, sorted by ``str`` and once each, the course runs whose
    course-level group for this competency is archived, limited to the requested ``course_keys``
    when a scope is given.
    """

    groups: list[CompetencyCriteriaGroup]
    criteria: list[CompetencyCriterion]
    criteria_count: int
    total_criteria_count: int
    archived_course_keys: list[CourseKey]


def _course_key_of(group: CompetencyCriteriaGroup) -> CourseKey | None:
    """
    Return the key of the course run ``group`` is set to, or None when its ``course`` is not set.
    """
    if group.course is None:
        return None
    course_key = group.course.course_key
    # A saved CourseRun always has a key; the assert narrows the type for mypy.
    assert course_key is not None
    return course_key


def _find_archived_course_keys(groups: list[CompetencyCriteriaGroup]) -> set[CourseKey]:
    """
    Return the key of every course run whose course-level group is archived.

    A course-level group is a group with a ``course`` whose parent is a root. That is the group
    :func:`_create_leaf_group` checks when it rejects a new criterion because that group is archived.
    Only course runs whose course-level group is in ``groups`` can be returned.

    ``groups`` must hold the root of each course-level group passed in, archived ones included, with
    ``course`` loaded. A list narrowed to the requested course runs can still hold course-level
    groups of other runs, so a caller that needs only the requested runs must filter the result.
    """
    root_ids = {group.id for group in groups if group.parent_id is None}
    archived_course_keys: set[CourseKey] = set()
    for group in groups:
        if group.archived and group.parent_id in root_ids:
            course_key = _course_key_of(group)
            if course_key is not None:
                archived_course_keys.add(course_key)
    return archived_course_keys


def _find_active_groups(
    groups: list[CompetencyCriteriaGroup],
) -> tuple[list[CompetencyCriteriaGroup], dict[int, CourseKey | None]]:
    """
    Return ``(active_groups, group_id_to_branch_course_key_map)`` for the active tree of ``groups``.

    A group is in the active tree when it and all its ancestors are non-archived. An archived
    group is skipped together with everything below it.

    A course run's *branch* starts at the first group with a ``course`` on a path down from a root
    and includes every group below it. ``group_id_to_branch_course_key_map`` maps the id of each
    active group to the key of the course run whose branch it is in, or to None for the root.

    ``groups`` must hold every group on the path from the root to each group passed in, archived
    ones included, with ``course`` loaded; any order works, and ``active_groups`` follows it.
    """
    # Walk down from the roots instead of relying on row order. A group's parent is fixed once
    # saved, but a QuerySet.update() can still give a group a parent with a larger id, and
    # ordering by parent_id would then visit that child before its parent.
    children_by_parent_id: dict[int | None, list[CompetencyCriteriaGroup]] = {}
    for group in groups:
        children_by_parent_id.setdefault(group.parent_id, []).append(group)

    group_id_to_branch_course_key_map: dict[int, CourseKey | None] = {}
    # Each entry is an active group still to visit, with the key of the course run whose branch
    # its parent sits in (None if the parent is in no branch).
    to_visit: list[tuple[CompetencyCriteriaGroup, CourseKey | None]] = [
        (root, None) for root in children_by_parent_id.get(None, []) if not root.archived
    ]
    while to_visit:
        group, parent_branch_course_key = to_visit.pop()
        # A group below a course-level group inherits that group's course run. Otherwise the
        # group starts a branch if it has a course, and is in no branch if it has none.
        branch_course_key = parent_branch_course_key if parent_branch_course_key is not None else _course_key_of(group)
        group_id_to_branch_course_key_map[group.id] = branch_course_key
        to_visit.extend(
            (child, branch_course_key) for child in children_by_parent_id.get(group.id, []) if not child.archived
        )
    active_groups = [group for group in groups if group.id in group_id_to_branch_course_key_map]
    return active_groups, group_id_to_branch_course_key_map


def _scope_groups_to_requested_course_runs(
    active_groups: list[CompetencyCriteriaGroup],
    group_id_to_branch_course_key_map: dict[int, CourseKey | None],
    course_keys_in_request_order: list[CourseKey],
) -> list[CompetencyCriteriaGroup]:
    """
    Return the root, then the branch of each requested course run in the order requested.

    For a tree the API creates, this keeps the root, keeps the groups of the course runs in
    ``course_keys_in_request_order`` in that order, and drops the groups of every other course run.
    A repeated key counts once, at its first position. Groups of one course run keep their order
    in ``active_groups``.

    ``group_id_to_branch_course_key_map`` is the second value returned by
    :func:`_find_active_groups`.
    """
    position_by_course_key = {
        course_key: position
        for position, course_key in enumerate(dict.fromkeys(course_keys_in_request_order), start=1)
    }
    positioned_groups = []
    for group in active_groups:
        branch_course_key = group_id_to_branch_course_key_map[group.id]
        if branch_course_key is None:
            # Position 0 sorts the root ahead of every branch, so a child follows its parent.
            positioned_groups.append((0, group))
        elif branch_course_key in position_by_course_key:
            positioned_groups.append((position_by_course_key[branch_course_key], group))
    # sorted() is stable, so groups at one position keep their order in active_groups.
    return [group for _, group in sorted(positioned_groups, key=lambda positioned: positioned[0])]


def _fetch_criteria_in_group_order(scoped_groups: list[CompetencyCriteriaGroup]) -> list[CompetencyCriterion]:
    """
    Return the non-archived criteria of ``scoped_groups``, ordered by their group's position in the list, then ``id``.
    """
    position_by_group_id = {group.id: position for position, group in enumerate(scoped_groups)}
    criteria = list(
        CompetencyCriterion.objects.filter(group_id__in=position_by_group_id.keys(), archived=False)
        .select_related("object_tag")
        .order_by("group_id", "id")
    )
    # sort() is stable, so criteria of one group keep their id order.
    criteria.sort(key=lambda criterion: position_by_group_id[criterion.group_id])
    return criteria


def get_competency_criteria_tree(tag: Tag, course_keys: list[CourseKey] | None = None) -> CompetencyCriteriaTree:
    """
    Return the active criteria tree of the competency ``tag``, and the course runs whose rules are archived.

    UNSTABLE: the criteria-authoring family is incomplete, so its group update and archive
    behavior may change this function's shape without a deprecation cycle.

    **The tree.** A competency has at most one criteria tree. Its root group has one child per
    course run the competency is used in, the course-level group, which holds that run's leaf
    groups and criteria::

        root group                    (no course run)
        |-- course-level group: X     (course run X)
        |   `-- leaf group -> criteria
        |-- course-level group: Y     (course run Y, archived)
        |   `-- leaf group -> criteria
        `-- course-level group: Z     (course run Z)
            `-- leaf group -> criteria

    A course run's branch is its course-level group and everything below it. The root belongs to
    no course run, and it always comes back while it is active.

    **Archived rows are left out.** An archived group is left out with everything below it, and so
    is an archived criterion. The result is always one connected tree: every returned
    ``parent_id`` and ``group_id`` names a returned group.

    **Scoping by course run.** ``course_keys`` picks which branches come back, and the root always
    comes back:

    - ``None`` (the default) returns the whole tree.
    - A list such as ``[Z, X]`` returns the root, then Z's branch, then X's branch. Branches of
      course runs it does not name are left out.
    - ``[]`` returns only the root.

    A key that matches no course run is ignored, and a repeated key counts once, at its first
    position. If no key matches, only the root comes back.

    **Order.** ``groups`` and ``criteria`` are flat lists; ``parent_id`` and ``group_id`` rebuild
    the tree. ``groups`` starts with the root, and is empty when the root is archived or the
    competency has no groups. With a ``course_keys`` list, each requested branch follows in the
    order named, and the groups inside each branch are sorted by ``(parent_id, ordering, id)``.
    With ``None``, the whole list is sorted that way, so the branches are interleaved. That sort
    keeps the children of one parent next to each other, ordered by parent id, so it is neither
    depth-first nor strictly level by level. ``criteria`` follow their group's position in
    ``groups``, then ``id``.

    **Counts.** ``criteria_count`` is the number of criteria returned. ``total_criteria_count`` is
    the number of active criteria in the whole tree, ignoring ``course_keys``, so a caller that
    scoped the result down to zero criteria can still tell the competency has some.

    **Course runs whose rules are archived.** ``archived_course_keys`` lists the course runs whose
    course-level group is archived. Such a course run can no longer take new criteria for this
    competency, and its branch is missing from ``groups``, so without this list it would look like
    a course run with no rules yet. The list holds course run keys sorted by ``str``, each once,
    and is ``[]`` when none are archived. It follows the ``course_keys`` scope: ``None`` lists
    every such course run, a list keeps only the course runs it names, and ``[]`` lists none.

    Only an archived course-level group puts its course run on the list:

    - An archived leaf group or criterion under an active course-level group does not, even when
      the leaf group carries the same course.
    - An archived root does not hide the archived course-level groups below it. The root is
      archived automatically once its last course-level group is, so an archived root is the
      normal state of a competency whose course runs are all archived. The root is never listed
      itself: it has no parent, so it is not a course-level group.
    - Precisely, a group is listed when it is archived, has a ``course``, and its parent is the
      root. That is the group the API checks when it rejects a new criterion for a course run.

    For the tree above, ``course_keys=[Z, X]`` returns the root, Z's branch, and X's branch, with
    ``archived_course_keys=[]``. ``course_keys=[Y]`` returns only the root, with
    ``archived_course_keys=[Y]``.
    """
    scoped_run_ids = None if course_keys is None else set(get_course_run_ids(course_keys).values())
    # Archived rows are fetched too: they are skipped for the tree but still read to find the
    # course runs whose course-level group is archived.
    groups = list(_tree_groups_queryset(tag, scoped_run_ids))
    if not groups:
        return CompetencyCriteriaTree(
            groups=[], criteria=[], criteria_count=0, total_criteria_count=0, archived_course_keys=[],
        )

    active_groups, group_id_to_branch_course_key_map = _find_active_groups(groups)
    archived_course_keys = _find_archived_course_keys(groups)

    if course_keys is None:
        scoped_groups = active_groups
    else:
        # The request order orders the returned branches. The requested keys also limit the
        # archived list. A key that matches no branch has no effect.
        scoped_groups = _scope_groups_to_requested_course_runs(
            active_groups, group_id_to_branch_course_key_map, course_keys,
        )
        requested_course_keys = set(course_keys)
        archived_course_keys = {key for key in archived_course_keys if key in requested_course_keys}

    criteria = _fetch_criteria_in_group_order(scoped_groups)
    if course_keys is None:
        total_criteria_count = len(criteria)
    else:
        # The groups query saw only some branches, so the total needs its own count. The API never leaves a live
        # group or criterion under an archived group, but rows written outside it can. Checking the group, its
        # parent and its grandparent covers every level the API creates: leaf, course-level group and root. In a
        # deeper tree written outside the API, this total can still differ from the unscoped one.
        total_criteria_count = 0
        if active_groups:
            total_criteria_count = (
                CompetencyCriterion.objects.filter(group__tag=tag, group__archived=False, archived=False)
                # exclude(), not filter(parent__archived=False), so a group with no parent or grandparent still counts.
                .exclude(group__parent__archived=True)
                .exclude(group__parent__parent__archived=True)
                .count()
            )

    return CompetencyCriteriaTree(
        groups=scoped_groups,
        criteria=criteria,
        criteria_count=len(criteria),
        total_criteria_count=total_criteria_count,
        archived_course_keys=sorted(archived_course_keys, key=str),
    )


def _tree_groups_queryset(tag: Tag, scoped_run_ids: set[int] | None) -> QuerySet[CompetencyCriteriaGroup]:
    """
    Return the groups of ``tag``, archived ones included, with ``course`` loaded, roots first, siblings in ordering.

    ``scoped_run_ids=None`` returns every group. A set returns only the groups whose ``subtree_course`` is null or one
    of those course runs.
    """
    groups = CompetencyCriteriaGroup.objects.filter(tag=tag)
    if scoped_run_ids is not None:
        groups = groups.filter(Q(subtree_course__isnull=True) | Q(subtree_course_id__in=scoped_run_ids))
    return groups.select_related("course").order_by(F("parent_id").asc(nulls_first=True), "ordering", "id")


def _create_leaf_group(
    tag: Tag,
    course_run: CourseRun,
    logic_operator: str | None = None,
) -> CompetencyCriteriaGroup:
    """
    Return a fresh leaf CompetencyCriteriaGroup under ``tag``'s root/course-level groups.

    Gets or creates the root and course-level groups, then always creates a new leaf: a
    tag/course pair can hold more than one leaf, one per criterion. The root and course-level
    group names are truncated to fit the name column; they are never shown in the UI.

    The root and course-level lookups need no lock of their own: the unique constraints hold one
    root per tag and one course-level group per tag and course, and ``get_or_create()`` recovers
    from a concurrent insert. The caller's tag lock is for ``_reject_duplicate_criterion()``. The delete path
    relies on the same lock to keep this function's inserts out of its emptiness-check window.

    An archived root is reactivated in place. Raises ValidationError (keyed "object_id") if the
    course-level group is archived.

    Must run inside a transaction holding the tag row lock. That lock serializes the reactivation
    and the two archived checks against other creates and against the archive cascade in
    ``delete_or_archive_competency_criterion()``, which takes the same lock.
    """
    name_max_length = CompetencyCriteriaGroup._meta.get_field("name").max_length
    # Both lookups match archived rows on purpose: the unique constraints leave no slot for a replacement.
    # Reactivate rather than reject an archived root: it is archived once its last course is, so rejecting
    # would lock the competency. ADR 0002 Decision 2 records this as the one reversible exception to
    # permanent archiving (#872). The throwaway name avoids shadowing the gettext alias ``_``.
    root, _created = CompetencyCriteriaGroup.objects.get_or_create(
        tag=tag,
        parent=None,
        defaults={"name": f"{tag.value} (root)"[:name_max_length]},
    )
    if root.archived:
        # save(), not update(), so simple_history records the reactivation.
        root.archived = False
        root.save()
    course_level_group, _created = CompetencyCriteriaGroup.objects.get_or_create(
        tag=tag,
        course=course_run,
        parent=root,
        defaults={"name": f"{tag.value} — {course_run.title}"[:name_max_length]},
    )
    if course_level_group.archived:
        raise ValidationError({"object_id": _(
            "The course-level CompetencyCriteriaGroup for this competency and course is archived "
            "and no longer accepts new associations: group {group_id}."
        ).format(group_id=course_level_group.id)})
    return CompetencyCriteriaGroup.objects.create(
        tag=tag,
        course=None,
        parent=course_level_group,
        logic_operator=logic_operator or LogicOperator.OR,
    )


def resolve_supplied_leaf_group(group_id: int, tag: Tag, course_run: CourseRun) -> CompetencyCriteriaGroup:
    """
    Return the CompetencyCriteriaGroup identified by ``group_id``, validated as a usable leaf.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    Raises CompetencyCriteriaGroup.DoesNotExist if it doesn't exist, or ValidationError (keyed
    "group_id") if it isn't a leaf, doesn't belong to ``tag``, has a course that doesn't match
    ``course_run``, or is archived or sits under an archived course-level group.
    """
    group = CompetencyCriteriaGroup.objects.get(pk=group_id)
    if group.parent_id is None or group.course_id is not None:
        raise ValidationError({"group_id": _("group_id must reference a leaf CompetencyCriteriaGroup.")})
    if group.tag_id != tag.id:
        raise ValidationError({"group_id": _("group_id must belong to the given competency tag.")})
    if group.parent.course_id != course_run.id:
        raise ValidationError({"group_id": _("group_id must belong to the given course.")})
    if group.archived:
        raise ValidationError({"group_id": _(
            "group_id references an archived CompetencyCriteriaGroup, which no longer accepts new associations."
        )})
    # Mirrors the defense get_courses_with_live_criteria() applies to rows written outside the API.
    if group.parent.archived:
        raise ValidationError({"group_id": _(
            "The course-level CompetencyCriteriaGroup of group_id is archived and no longer accepts "
            "new associations."
        )})
    return group


def get_courses_with_live_criteria(
    tag_ids: Iterable[int], course: CourseRun | None = None, *, course_keys: Iterable[CourseKey] | None = None,
) -> dict[CourseRun, Tag]:
    """
    Return every course where one of ``tag_ids`` has a live CompetencyCriterion.

    UNSTABLE: the criteria-authoring family is incomplete, so its group update and archive
    behavior may change this function's shape without a deprecation cycle.

    Maps each conflicting CourseRun to the lowest-id tag (of ``tag_ids``) with a criterion there,
    narrowed by ``course`` and by ``course_keys``, each when given. Archived criteria and criteria
    under an archived group are ignored.
    """
    groups: QuerySet[CompetencyCriteriaGroup, CompetencyCriteriaGroup] = CompetencyCriteriaGroup.objects.filter(
        tag_id__in=tag_ids,
        archived=False,
        parent__archived=False,
        parent__parent__archived=False,
        # Only a leaf's parent carries a course, so this skips criteria misplaced on other groups.
        parent__course__isnull=False,
        criteria__archived=False,
    )
    if course is not None:
        groups = groups.filter(parent__course=course)
    if course_keys is not None:
        groups = groups.filter(parent__course__course_key__in=list(course_keys))
    result: dict[CourseRun, Tag] = {}
    for group in groups.select_related("tag", "parent__course").distinct().order_by("tag_id"):
        assert group.parent is not None, f"CompetencyCriteriaGroup {group.id} has no parent"
        assert group.parent.course is not None, f"CompetencyCriteriaGroup {group.id}'s parent has no course"
        result.setdefault(group.parent.course, group.tag)
    return result


@dataclass(frozen=True, kw_only=True, slots=True)
class BlockedCourse:
    """
    A course where a taxonomy ancestor or descendant of a competency already has a live CompetencyCriterion.

    UNSTABLE: the criteria-authoring family is incomplete, so this shape may change without a
    deprecation cycle.
    """

    course_key: CourseKey
    conflicting_tag_id: int
    conflicting_tag_value: str


def _get_ancestor_and_descendant_tag_ids(tag: Tag) -> set[int]:
    """
    Return the ids of every taxonomy ancestor and descendant of ``tag``.

    The blocked-courses read and the write-time containment check both use this, so they cannot disagree.
    """
    return (
        set(get_ancestor_tags(tag).values_list("id", flat=True))
        | set(get_descendant_tags(tag).values_list("id", flat=True))
    )


def get_blocked_courses(tag: Tag, course_keys: Iterable[CourseKey] | None = None) -> list[BlockedCourse]:
    """
    Return the courses where a taxonomy ancestor or descendant of ``tag`` already has a live criterion.

    UNSTABLE: the criteria-authoring family is incomplete, so its group update and archive
    behavior may change this function's shape without a deprecation cycle.

    Narrowed to ``course_keys`` when given. Results are sorted by course key. When several ancestors
    or descendants have a criterion in one course, the one with the lowest id is named. Criteria on
    ``tag`` itself never block a course. Requested keys that match no blocked course are dropped.
    """
    ancestor_and_descendant_ids = _get_ancestor_and_descendant_tag_ids(tag)
    if not ancestor_and_descendant_ids:
        return []
    conflicts = get_courses_with_live_criteria(ancestor_and_descendant_ids, course_keys=course_keys)
    rows = []
    for course_run, conflicting_tag in conflicts.items():
        rows.append(BlockedCourse(
            course_key=course_run.course_key,
            conflicting_tag_id=conflicting_tag.id,
            conflicting_tag_value=conflicting_tag.value,
        ))
    return sorted(rows, key=lambda row: str(row.course_key))


def _validate_containment(group: CompetencyCriteriaGroup, course: CourseRun) -> None:
    """
    Raise ValidationError (keyed "tag_id") if ``group.tag`` conflicts with an existing criterion.

    A conflict is a taxonomy ancestor or descendant of ``group.tag`` that already has a
    CompetencyCriterion in ``course``.
    """
    tag = group.tag
    ancestor_and_descendant_ids = _get_ancestor_and_descendant_tag_ids(tag)
    if not ancestor_and_descendant_ids:
        return
    conflicting_tag = get_courses_with_live_criteria(ancestor_and_descendant_ids, course=course).get(course)
    if conflicting_tag is not None:
        raise ValidationError({
            "tag_id": _(
                "Tag '{tag_value}' already has a criterion in course {course_key}, and is a taxonomy "
                "ancestor or descendant of this criterion's tag."
            ).format(tag_value=conflicting_tag.value, course_key=course.course_key),
        })


def _get_applicable_rule_profile(taxonomy_id: int) -> CompetencyRuleProfile | None:
    """
    Return the live profile ADR-0002 Decision 4 assigns a criterion in ``taxonomy_id``, or None if there is none.

    The profile scoped to the taxonomy wins, else the system default. Course- and
    organization-scoped profiles are not resolved here, since a criterion is authored at taxonomy
    scope.
    """
    live = CompetencyRuleProfile.objects.filter(archived=False, organization__isnull=True, course__isnull=True)
    # CompetencyTaxonomy shares its pk with its parent Taxonomy row. Of the at most two rows that
    # match, nulls_last sorts the taxonomy's own profile ahead of the system default.
    return (
        live.filter(Q(competency_taxonomy_id=taxonomy_id) | Q(competency_taxonomy__isnull=True))
        .order_by(F("competency_taxonomy_id").desc(nulls_last=True))
        .first()
    )


def create_competency_criterion(
    group: CompetencyCriteriaGroup,
    object_id: str,
    course_run: CourseRun,
    *,
    rule_profile_id: int | None = None,
    rule_type_override: str | None = None,
    rule_payload_override: dict | None = None,
) -> CompetencyCriterion:
    """
    Create and return a CompetencyCriterion under ``group``, tagging ``object_id`` along the way.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    Adds only this competency's ObjectTag to the object through ``tagging_api.add_tag_to_object()``,
    reusing it if it already exists; an archived ObjectTag for the same object and tag is revived
    in place. Other tags on the object, including other competencies' tags in the same taxonomy, are
    never changed, so a concurrent create or delete for another competency cannot be undone by this one.
    Once the transaction commits, the object is queued for CONTENT_OBJECT_ASSOCIATIONS_CHANGED, also when the
    ObjectTag already existed.
    Raises ValidationError (keyed "object_id") when the taxonomy allows one tag per object and the
    object already has an active ObjectTag in it, or when the object is at the tag limit. Archived
    ObjectTags do not count.

    When no rule fields are supplied, resolves to the live profile scoped to the tag's taxonomy,
    else the live system default, rather than persisting null: ADR-0002 Decision 4 always
    resolves to a concrete profile, and the model's own xor-override constraint forbids leaving
    all three fields null.

    ``course_run`` is ``group``'s course. Must run inside a transaction. This function takes the
    competency's Tag row lock itself, so a concurrent delete of a sibling criterion can't cascade
    this call's new rows away. It takes the lock here, not only in its caller, so a future direct
    caller of this public function can't bypass it: the delete path's correctness depends on every
    authoring creator holding it. :func:`copy_competency_criteria_for_course_rerun` is the exception, and its
    docstring says why. The caller must also hold the course run lock that
    associate_competency_criterion() takes, so the dominance check below can't race another create,
    and must take the Tag lock before the course run lock.
    """
    # Re-acquiring the lock associate_competency_criterion() already holds is harmless within one transaction.
    Tag.objects.select_for_update().get(pk=group.tag_id)
    tag = group.tag
    # tag.taxonomy_id is nullable at the model level; already guaranteed set by the caller.
    assert tag.taxonomy_id is not None
    assert tag.taxonomy is not None
    _validate_containment(group, course_run)

    try:
        object_tag = tagging_api.add_tag_to_object(object_id, tag)
    except ValueError as exc:
        # The tagging API reports its tag-count rules as ValueError; this API reports them keyed to the field.
        raise ValidationError({"object_id": str(exc)}) from exc
    # Queued even when the ObjectTag already existed, because telling the two apart would cost a query.
    tagging_api.queue_content_object_associations_changed([object_id])

    if rule_profile_id is None and rule_type_override is None and rule_payload_override is None:
        profile = _get_applicable_rule_profile(tag.taxonomy_id)
        if profile is None:
            raise CompetencyRuleProfile.DoesNotExist("No live rule profile applies to this criterion.")
        rule_profile_id = profile.id

    return CompetencyCriterion.objects.create(
        group=group,
        object_tag=object_tag,
        rule_profile_id=rule_profile_id,
        rule_type_override=rule_type_override,
        rule_payload_override=rule_payload_override,
    )


def _reject_duplicate_criterion(tag: Tag, object_id: str, group_id: int | None) -> None:
    """
    Raise ValidationError if a criterion, active or archived, already associates ``object_id`` with ``tag``.

    The check is scoped to ``group_id`` when supplied. The error is keyed ``object_id`` without a ``group_id``
    and ``group_id`` with one. When every matching criterion is archived, the message says the association was
    archived.

    Must run inside a transaction holding the tag row lock.
    """
    assert tag.taxonomy_id is not None  # narrowing for mypy; callers resolve competency tags only
    existing_object_tag = ObjectTag.objects.filter(
        object_id=object_id, taxonomy_id=tag.taxonomy_id, tag_id=tag.id,
    ).first()
    if existing_object_tag is None:
        return
    # An archived criterion keeps blocking: ADR 0002 makes archiving permanent below the root for the MVP, and a
    # criterion is no exception. At most one criterion row per content per group also leaves the data clean for a
    # post-MVP unarchive (ticket owner's decision on #717).
    duplicate_criteria = CompetencyCriterion.objects.filter(object_tag=existing_object_tag)
    if group_id is None:
        # Can't know which group slot is intended, so any criterion is a duplicate.
        archived_flags = list(duplicate_criteria.values_list("archived", flat=True))
        if not archived_flags:
            return
        if all(archived_flags):
            raise ValidationError({"object_id": _(
                "This content was previously associated with this competency and the association was archived."
            )})
        raise ValidationError(
            {"object_id": _("A CompetencyCriterion already associates this tag with this object_id.")}
        )
    # A different explicit group is a deliberate second association (ADR-0002), not a duplicate.
    archived_flags = list(duplicate_criteria.filter(group_id=group_id).values_list("archived", flat=True))
    if not archived_flags:
        return
    if all(archived_flags):
        raise ValidationError({"group_id": _(
            "This content was previously associated with this competency in this group and the association "
            "was archived."
        )})
    raise ValidationError(
        {"group_id": _("A CompetencyCriterion already associates this tag with this object_id in this group.")}
    )


def _validate_rule_fields(
    rule_profile_id: int | None,
    rule_type_override: str | None,
    rule_payload_override: dict | None,
) -> None:
    """
    Raise ValidationError, keyed by the offending field, unless the rule fields form a valid combination.

    Valid: a live ``rule_profile_id`` alone, both overrides without a profile, or none of the three.
    """
    if rule_profile_id is not None and (rule_type_override is not None or rule_payload_override is not None):
        raise ValidationError({"rule_profile_id": _(
            "rule_profile_id cannot be combined with rule_type_override or rule_payload_override."
        )})
    if (rule_type_override is None) != (rule_payload_override is None):
        supplied_field = "rule_type_override" if rule_type_override is not None else "rule_payload_override"
        raise ValidationError({supplied_field: _(
            "rule_type_override and rule_payload_override must be supplied together."
        )})
    if rule_profile_id is None:
        return
    archived = CompetencyRuleProfile.objects.filter(pk=rule_profile_id).values_list("archived", flat=True).first()
    if archived is None:
        raise ValidationError({"rule_profile_id": _("No CompetencyRuleProfile matches rule_profile_id.")})
    if archived:
        # Archived profiles stay resolvable for existing criteria but are hidden from new associations.
        raise ValidationError({"rule_profile_id": _("rule_profile_id references an archived CompetencyRuleProfile.")})


def associate_competency_criterion(
    tag_id: int,
    object_id: str,
    *,
    group_id: int | None = None,
    logic_operator: str | None = None,
    rule_profile_id: int | None = None,
    rule_type_override: str | None = None,
    rule_payload_override: dict | None = None,
) -> CompetencyCriterion:
    """
    Associate ``object_id`` with the competency ``tag_id`` names, creating a criterion for it.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    The public entry point for the create-criterion endpoint; the caller is expected to have
    already checked ``oel_tagging.can_tag_object``. Rejects re-targeting the same group a
    (tag_id, object_id) pair already uses, and rejects a duplicate via the derive-or-create
    path; a *different* explicit group is a deliberate second association per ADR-0002, not a
    duplicate. Branches on ``group_id`` to resolve or derive/create a leaf, then creates the
    criterion, all inside one transaction so a downstream failure rolls back any group just
    created and any root reactivation.

    An archived leaf group (``group_id``) or an archived course-level group is rejected. When no
    ``group_id`` is supplied, an archived root group is reactivated. An archived criterion blocks
    re-association like an active one: in the supplied group, or anywhere under the competency
    when no ``group_id`` is supplied. The error then says the association was archived, under the
    same ``object_id`` or ``group_id`` key as an active duplicate.

    Raises ValidationError (never DRF's) on rejected input, including an invalid combination of
    rule fields or a missing or archived ``rule_profile_id``; Tag.DoesNotExist if ``tag_id``
    doesn't resolve to a competency tag; CompetencyCriteriaGroup.DoesNotExist if ``group_id``
    doesn't resolve. The archived-group rejections are keyed "object_id" when the derive path
    finds the course's course-level group archived, and "group_id" when the supplied leaf, or the
    course-level group above it, is archived.
    """
    tag = resolve_competency_tag(tag_id)
    # tag.taxonomy is already confirmed set; re-asserted since that doesn't cross function boundaries for mypy.
    assert tag.taxonomy_id is not None

    try:
        usage_key = UsageKey.from_string(object_id)
    except InvalidKeyError as exc:
        raise ValidationError({"object_id": _("object_id is not a valid usage key.")}) from exc

    try:
        course_run = get_course_run(usage_key.course_key)
    except CourseRun.DoesNotExist as exc:
        raise ValidationError({"object_id": _("No course run matches object_id's course.")}) from exc

    if group_id is not None and logic_operator is not None:
        raise ValidationError({"logic_operator": _("group_id and logic_operator cannot both be supplied.")})
    _validate_rule_fields(rule_profile_id, rule_type_override, rule_payload_override)

    with transaction.atomic():
        # Lock order is always the tag, then the course run, so two creates can't deadlock.
        # The database enforces one root per tag; the tag lock serializes _reject_duplicate_criterion(). That
        # check is check-then-act on both paths: without group_id a request always creates a fresh leaf, and with
        # group_id CompetencyCriterion has no unique constraint on (object_tag, group), so no index catches a
        # concurrent copy. delete_or_archive_competency_criterion() depends on this lock too: it keeps this
        # function's inserts out of the delete's emptiness-check window.
        Tag.objects.select_for_update().get(pk=tag.pk)
        # Serializes the per-course dominance check on CBE's own row, not the catalog's CourseRun.
        # Created first, since a locking read of a row that doesn't exist yet locks nothing; get_or_create()
        # resolves two first creates racing on the primary key.
        CompetencyCourseRun.objects.get_or_create(course_run=course_run)
        CompetencyCourseRun.objects.select_for_update().get(pk=course_run.pk)
        _reject_duplicate_criterion(tag, object_id, group_id)
        if group_id is not None:
            group = resolve_supplied_leaf_group(group_id, tag, course_run)
        else:
            group = _create_leaf_group(tag, course_run, logic_operator)
        return create_competency_criterion(
            group=group,
            object_id=object_id,
            course_run=course_run,
            rule_profile_id=rule_profile_id,
            rule_type_override=rule_type_override,
            rule_payload_override=rule_payload_override,
        )


def _validate_rule_source(
    rule_profile_id: int | None,
    rule_type_override: str | None,
    rule_payload_override: dict | None,
) -> None:
    """
    Validate the one rule source a bulk update applies.

    Runs the create path's rule-field checks, then also refuses a request naming no rule source: a
    bulk update has no applicable-profile fallback, and ADR-0002 Decision 4 allows a criterion no
    other state. Override values are validated once for the whole batch through the model's own
    ``full_clean()``, so the payload contract has no second copy here. Raises ValidationError keyed
    by the REST field names.
    """
    _validate_rule_fields(rule_profile_id, rule_type_override, rule_payload_override)
    if rule_profile_id is not None:
        return
    # _validate_rule_fields has already refused half a pair, so one override being None means both are.
    if rule_type_override is None:
        raise ValidationError(
            {NON_FIELD_ERRORS: _("Supply rule_profile_id, or both rule_type_override and rule_payload_override.")}
        )
    try:
        CompetencyCriterion(
            rule_type_override=rule_type_override,
            rule_payload_override=rule_payload_override,
        ).full_clean(exclude=["group", "object_tag", "rule_profile"], validate_unique=False, validate_constraints=False)
    except ValidationError as exc:
        errors = dict(exc.error_dict)
        # The model's clean() reports the payload's shape as a non-field error. A payload is only judged
        # against a valid rule type, so once rule_type_override is itself refused, that error just restates it.
        payload_errors = errors.pop(NON_FIELD_ERRORS, [])
        if payload_errors and "rule_type_override" not in errors:
            errors["rule_payload_override"] = [*errors.get("rule_payload_override", []), *payload_errors]
        raise ValidationError(errors) from exc


def _set_history_user(instance: Any, user: UserType) -> None:
    """Record ``user`` as the author of ``instance``'s next history row; API callers have no request middleware."""
    instance._history_user = user  # type: ignore[attr-defined]  # pylint: disable=protected-access


def _apply_rule_source(
    criterion: CompetencyCriterion,
    rule_profile_id: int | None,
    rule_type_override: str | None,
    rule_payload_override: dict | None,
    user: UserType,
    *,
    applicable: CompetencyRuleProfile | None,
) -> None:
    """
    Point ``criterion`` at ``rule_profile_id``, or give it the override values, saving only if that changes it.

    Override values that exactly match ``applicable``, the profile ADR-0002 Decision 4 assigns the
    criterion, reassign it to that profile instead. All three rule columns are written in one save,
    so the criterion's new history row never records both a profile and overrides, or neither.
    """
    # Compares the parsed rule, never stored JSON text, so key order and formatting don't matter.
    if (
        rule_profile_id is None
        and applicable is not None
        and applicable.rule_type == rule_type_override
        and applicable.rule_payload == rule_payload_override
    ):
        rule_profile_id = applicable.id

    target: tuple[int | None, str | None, dict | None]
    if rule_profile_id is not None:
        target, change_reason = (rule_profile_id, None, None), "Reassigned to rule profile"
    else:
        target, change_reason = (None, rule_type_override, rule_payload_override), "Rule values set"
    if (criterion.rule_profile_id, criterion.rule_type_override, criterion.rule_payload_override) == target:
        return

    criterion.rule_profile_id, criterion.rule_type_override, criterion.rule_payload_override = target
    _set_history_user(criterion, user)
    criterion._change_reason = change_reason  # type: ignore[attr-defined]  # pylint: disable=protected-access
    # Never QuerySet.update(): it skips post_save, so simple_history would record nothing.
    criterion.save(update_fields=["rule_profile", "rule_type_override", "rule_payload_override"])


def bulk_update_competency_criteria(
    criterion_ids: list[int],
    group_id: int,
    *,
    rule_profile_id: int | None = None,
    rule_type_override: str | None = None,
    rule_payload_override: dict | None = None,
    user: UserType,
) -> list[CompetencyCriterion]:
    """
    Apply one rule source to every criterion ``criterion_ids`` names in one leaf group, atomically.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    Supply either ``rule_profile_id`` or both override values; each criterion's three rule columns
    are then rewritten together, so a profile clears any overrides and overrides clear any profile.
    Learner status is never touched.

    Returns the named criteria in request order. Raises PermissionDenied if ``user`` fails
    ``oel_tagging.can_tag_object`` for the group's taxonomy and course,
    CompetencyCriteriaGroup.DoesNotExist if the group doesn't exist, CompetencyCriterion.DoesNotExist
    if any named id isn't a criterion of that group, and ValidationError, keyed by the REST field
    names, for a non-leaf group, an empty or repeated id list, or an invalid rule source. Raises
    CompetencyCriterionArchivedError if the group, either of its ancestors, or any named criterion
    is archived. Raises Tag.DoesNotExist if the group's competency tag was deleted concurrently.
    """
    with transaction.atomic():
        group = CompetencyCriteriaGroup.objects.select_related("tag__taxonomy", "parent__course").get(
            pk=group_id
        )
        # Criteria hang only off leaf groups, and a leaf's course is on its course-level parent.
        if group.parent is None or group.course_id is not None or group.parent.course is None:
            raise ValidationError({"group_id": _("group_id must reference a leaf CompetencyCriteriaGroup.")})
        # The create path only accepts competency tags, and a group's tag never changes, so its taxonomy is set.
        assert group.tag.taxonomy is not None
        perm_obj = ObjectTagPermissionItem(taxonomy=group.tag.taxonomy, object_id=str(group.parent.course.course_key))
        if not user.has_perm("oel_tagging.can_tag_object", perm_obj):
            raise PermissionDenied

        if not criterion_ids:
            raise ValidationError({"criterion_ids": _("criterion_ids must name at least one criterion.")})
        if len(set(criterion_ids)) != len(criterion_ids):
            raise ValidationError({"criterion_ids": _("criterion_ids must not name the same criterion twice.")})
        _validate_rule_source(rule_profile_id, rule_type_override, rule_payload_override)

        # Every CBE authoring writer of a competency's criteria takes its Tag row lock first and no other row lock
        # before it, so those writers can't deadlock with each other. Django's cascade deletes of a Tag, a Taxonomy
        # or a CourseRun take the Tag row last, and can deadlock with a create or a hard delete: one side fails
        # with a MySQL 1213 error and no data is corrupted. Everything below reads committed state, since a
        # delete, an archive or a create for this competency can't commit while this transaction holds the lock.
        # The reads above are safe without it because a group's tag, parent and course never change.
        Tag.objects.select_for_update().get(pk=group.tag_id)

        # Archiving a group doesn't archive its criteria, yet ADR 0002 Decision 2 closes them to authoring.
        # An archived ancestor counts too: it stands in for a delete that would have cascaded to this leaf.
        lineage = [group.id, group.parent.id, group.parent.parent_id]
        archived_by_id = dict(CompetencyCriteriaGroup.objects.filter(pk__in=lineage).values_list("pk", "archived"))
        archived_group_id = next((pk for pk in lineage if archived_by_id.get(pk)), None)
        if archived_group_id is not None:
            raise CompetencyCriterionArchivedError(
                _("Criteria under an archived group cannot be edited: group {group_id}.").format(
                    group_id=archived_group_id
                )
            )

        # No row lock here: the Tag lock already stops a concurrent archive from slipping in after the archived
        # check, and makes a concurrent identical request wait and then see nothing to change instead of
        # writing a second history row. Locking the lineage or the criteria as well would only add a second
        # lock order for writers to deadlock on.
        criteria_by_id = CompetencyCriterion.objects.filter(group=group).in_bulk(criterion_ids)
        missing_ids = [criterion_id for criterion_id in criterion_ids if criterion_id not in criteria_by_id]
        if missing_ids:
            raise CompetencyCriterion.DoesNotExist(
                _("Not criteria of this group: {criterion_ids}.").format(
                    criterion_ids=", ".join(str(criterion_id) for criterion_id in missing_ids)
                )
            )

        # One archived criterion refuses the whole batch: ADR 0002 Decision 4 closes archived criteria to authoring.
        archived_ids = [criterion_id for criterion_id in criterion_ids if criteria_by_id[criterion_id].archived]
        if archived_ids:
            raise CompetencyCriterionArchivedError(
                _("Archived criteria cannot be edited: {criterion_ids}.").format(
                    criterion_ids=", ".join(str(criterion_id) for criterion_id in archived_ids)
                )
            )

        # Looked up once for the whole batch, and only when override values need comparing against it:
        # every criterion in a leaf shares the group's tag, so they all resolve to the same profile.
        applicable = _get_applicable_rule_profile(group.tag.taxonomy.id) if rule_profile_id is None else None
        criteria = [criteria_by_id[criterion_id] for criterion_id in criterion_ids]
        # Saves run in ascending primary-key order because the grading write inserts status rows in ascending
        # criterion-pk order, and each insert takes an implicit shared foreign-key lock on its criterion row;
        # a different order here could deadlock with it.
        for criterion in sorted(criteria, key=lambda item: item.pk):
            _apply_rule_source(
                criterion,
                rule_profile_id,
                rule_type_override,
                rule_payload_override,
                user,
                applicable=applicable,
            )
        return criteria


def get_effective_competency_rule(criterion: CompetencyCriterion) -> EffectiveRule:
    """
    Return the mastery rule ``criterion`` is graded against: its profile's rule, or its own override.

    This is the rule ``record_graded_object_statuses()`` applies, so callers that show or store a
    criterion's rule, such as analytics sinks, stay in step with grading. It reads
    ``criterion.rule_profile`` when one is set, so load it with ``select_related("rule_profile")``
    to avoid a query per criterion. Archived criteria and archived profiles are returned as they
    are: this function does not decide whether a criterion is live.

    This is the rule as it stands now, which may not be the one a stored status was earned under:
    rule edits apply only going forward (ADR-0003, Decision 4) and statuses are never lowered.

    UNSTABLE: see :class:`EffectiveRule`.
    """
    if criterion.rule_profile_id is not None:
        # The oel_cbe_criterion_profile_xor_override_check constraint guarantees rule_profile is
        # set whenever rule_profile_id is; this assertion only narrows that fact for mypy.
        assert criterion.rule_profile is not None
        return EffectiveRule(
            rule_type=criterion.rule_profile.rule_type,
            rule_payload=criterion.rule_profile.rule_payload,
            source="profile",
            rule_profile_id=criterion.rule_profile_id,
        )
    # Same constraint, the other way around: both override fields are set whenever rule_profile_id
    # is not.
    assert criterion.rule_type_override is not None
    assert criterion.rule_payload_override is not None
    return EffectiveRule(
        rule_type=criterion.rule_type_override,
        rule_payload=criterion.rule_payload_override,
        source="override",
        rule_profile_id=None,
    )


def record_graded_object_statuses(*, user_id: int, scores: Sequence[GradedObjectScore]) -> int:
    """
    Record a learner's leaf-level competency status for each graded object in ``scores``.

    UNSTABLE: the rollup and learner-status read entry points still to come may change this function's
    behavior or what it returns without a deprecation cycle.

    Call this only from inside the same transaction that also writes the grade: this function opens
    no transaction of its own and lets any storage error propagate rather than swallowing it, so the
    grade and its leaf statuses always commit or roll back together. Pass each ``object_id`` at most
    once, using the exact string already stored in ``ObjectTag.object_id``; the match performed
    against that value is case-sensitive. Leave out of ``scores`` any object worth zero possible
    points and any object the learner has not attempted. Only criteria whose tag belongs to a
    competency taxonomy are evaluated, and archived criteria are skipped. An evaluated criterion's
    status is only ever raised, never lowered. The return value is the count of leaf rows created or
    raised, where ``0`` means nothing changed. This function performs no authorization check of its
    own; as with ``openedx_tagging.api``, the caller is responsible for enforcing permissions.

    Call this at most once per transaction. Its implicit criterion-row locks are taken in ascending
    primary-key order within one call, and two calls in one transaction would form two ascending runs
    that can deadlock with a concurrent bulk update.

    The tag association (``ObjectTag``) behind each evaluated criterion is locked against deletion before any
    status is written, in the same transaction, so that a later removal archives it instead of deleting it.
    The lock is permanent.

    :raises TransactionManagementError: if called outside an atomic block.
    :raises ObjectTag.DoesNotExist: if a tag association behind an evaluated criterion is removed while this
        function runs. No status is written, and retrying the grade write is safe.
    """
    # In autocommit mode get_or_create() would commit a leaf row on its own, apart from the grade.
    if not connection.in_atomic_block:
        raise TransactionManagementError("record_graded_object_statuses() must run inside the grade's transaction.")
    if not scores:
        return 0

    fraction_by_object_id: dict[str, Decimal] = {}
    for score in scores:
        if score.object_id in fraction_by_object_id:
            raise ValueError(f"duplicate object_id in scores: {score.object_id!r}")
        fraction_by_object_id[score.object_id] = score.fraction

    criteria = (
        CompetencyCriterion.objects.filter(
            object_tag__object_id__in=list(fraction_by_object_id),
            object_tag__taxonomy__competencytaxonomy__isnull=False,
            archived=False,
        )
        .select_related("object_tag", "rule_profile")
        .order_by("pk")
    )

    criteria_and_statuses_to_record: list[tuple[CompetencyCriterion, MasteryStatus]] = []
    for criterion in criteria:
        fraction = fraction_by_object_id[criterion.object_tag.object_id]
        rule = get_effective_competency_rule(criterion)
        try:
            demonstrated = evaluate_rule(rule.rule_type, rule.rule_payload, fraction)
        except ValidationError as exc:
            log.warning(
                "Skipping CompetencyCriterion %s for user %s on object %s: its rule cannot be applied: %s",
                criterion.pk, user_id, criterion.object_tag.object_id, exc.messages,
            )
            continue
        status = MasteryStatus.DEMONSTRATED if demonstrated else MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED
        criteria_and_statuses_to_record.append((criterion, status))

    # Set the deletion lock before writing any status. Setting it takes a row lock on the association, and a status
    # insert takes a row lock on its criterion. The tagging app's delete and the criterion and group deletes take
    # those two row locks in the same order, which prevents a deadlock with them.
    lock_object_tags_for_deletion(
        {
            criterion.object_tag_id
            for criterion, _ in criteria_and_statuses_to_record
            if not criterion.object_tag.deletion_locked
        }
    )

    now = datetime.now(tz=timezone.utc)
    changed = 0
    for criterion, status in criteria_and_statuses_to_record:
        changed += raise_status(
            StudentCompetencyCriterionStatus.objects,
            lookup={"user_id": user_id, "criterion_id": criterion.pk},
            status=status,
            now=now,
        )
    return changed


def update_competency_criteria_group(
    group_id: int,
    *,
    logic_operator: str,
    user: UserType,
) -> CompetencyCriteriaGroup:
    """
    Set how the CompetencyCriteriaGroup ``group_id`` names combines its children, and return it.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and archive behavior
    may change this function's shape without a deprecation cycle.

    ``logic_operator`` is the only thing this changes. The group's name, ordering, competency,
    course, and parent stay as they were created, and so does everything beneath it. A request
    that leaves ``logic_operator`` as stored saves nothing, so the group's history gains a row
    only for a real change. Learner status is never read or written.

    Raises CompetencyCriteriaGroup.DoesNotExist if no group has ``group_id``, or Tag.DoesNotExist
    if its tag isn't on a CompetencyTaxonomy or was deleted concurrently.
    Raises ValidationError, keyed by the REST field names, for a root group, a group with no course
    anywhere above it to check permission against, or a ``logic_operator`` other than AND or OR, and
    PermissionDenied if ``user`` fails ``oel_tagging.can_tag_object`` for the group's taxonomy and
    course. Raises CompetencyCriteriaGroupArchivedError if the group is archived, even when nothing
    would change.
    """
    with transaction.atomic():
        group = CompetencyCriteriaGroup.objects.select_related("course", "parent__course").get(pk=group_id)
        # Nothing in the model stops a group's tag being on another kind of taxonomy, so it's checked
        # the way the create and tree endpoints check theirs.
        tag = resolve_competency_tag(group.tag_id)
        # tag.taxonomy is already confirmed set; re-asserted since that doesn't cross function boundaries for mypy.
        assert tag.taxonomy is not None
        # A root has neither a parent nor a course, and its subtree can span several courses, so
        # there's no one course to check permission against.
        if group.parent_id is None and group.course_id is None:
            raise ValidationError({"group_id": _("A root CompetencyCriteriaGroup cannot be targeted directly.")})
        # A course-level group carries its own course, and a group beneath one takes the course of
        # its nearest ancestor that has one, however deeply it's nested.
        ancestor = group
        while ancestor.course is None and ancestor.parent is not None:
            ancestor = ancestor.parent
        course_run = ancestor.course
        if course_run is None:
            raise ValidationError(
                {"group_id": _("This CompetencyCriteriaGroup has no course above it to check permission against.")}
            )
        perm_obj = ObjectTagPermissionItem(taxonomy=tag.taxonomy, object_id=str(course_run.course_key))
        # has_perm()'s stub expects a Model, but a rules predicate takes any object.
        if not user.has_perm("oel_tagging.can_tag_object", perm_obj):  # type: ignore[arg-type]
            raise PermissionDenied

        # The checks above read only a group's tag, parent and course, which never change, so they run before
        # the lock and a caller who fails them never holds it.
        Tag.objects.select_for_update().get(pk=tag.pk)
        # Re-read under the Tag lock: a concurrent delete or archive may have won.
        group = CompetencyCriteriaGroup.objects.select_related("course").get(pk=group_id)

        # Null is a stored state (a single-child group), but never one a caller may ask for.
        if logic_operator not in LogicOperator.values:
            raise ValidationError(
                {"logic_operator": _("logic_operator must be one of: {choices}.").format(
                    choices=", ".join(LogicOperator.values),
                )}
            )
        # ADR-0002 Decision 2 hides archived groups from authoring; nothing reopens one here.
        if group.archived:
            raise CompetencyCriteriaGroupArchivedError(_("An archived CompetencyCriteriaGroup cannot be edited."))
        if group.logic_operator == logic_operator:
            return group

        group.logic_operator = logic_operator
        _set_history_user(group, user)
        # Never QuerySet.update(): it skips post_save, so simple_history would record nothing.
        group.save(update_fields=["logic_operator"])
        return group


def _archive_group(group: CompetencyCriteriaGroup, user: UserType) -> None:
    """Archive ``group``, writing only the flag and recording ``user`` in its history."""
    group.archived = True
    _set_history_user(group, user)
    group.save(update_fields=["archived"])


def _cascade_remove_from_group(group: CompetencyCriteriaGroup, user: UserType) -> None:
    """
    Walk ``group`` and its ancestors, deleting or archiving any left with no live children.

    An archived group is never saved again: everything above it was handled when it was archived,
    so a second save would only add a redundant history row. If it has no criteria, no child groups
    and no group-level status, it is deleted and the walk continues upward, so no empty group stays
    persisted. Otherwise the walk stops there.
    """
    parent = group.parent
    if group.archived:
        if group.criteria.exists() or group.child_groups.exists():
            return
        if _group_has_learner_progress(group.id):
            return
        _set_history_user(group, user)
        group.delete()
        if parent is not None:
            _cascade_remove_from_group(parent, user)
        return
    has_live_child = (
        group.criteria.filter(archived=False).exists() or group.child_groups.filter(archived=False).exists()
    )
    if has_live_child:
        return
    if not group.criteria.exists() and not group.child_groups.exists():
        if _group_has_learner_progress(group.id):
            _archive_group(group, user)
        else:
            _set_history_user(group, user)
            group.delete()
    else:
        # Only archived children remain.
        _archive_group(group, user)
    if parent is not None:
        _cascade_remove_from_group(parent, user)


def _write_criterion_archived(criterion: CompetencyCriterion, user: UserType) -> bool:
    """
    Archive ``criterion`` in place, recording ``user`` in its history, without cascading to its group.

    Returns False and writes nothing if ``criterion`` is already archived, so a repeat call adds no history row.
    """
    if criterion.archived:
        return False
    criterion.archived = True
    _set_history_user(criterion, user)
    criterion.save(update_fields=["archived"])
    return True


def _archive_criterion(criterion: CompetencyCriterion, user: UserType) -> None:
    """
    Archive ``criterion`` in place and cascade the archive to any ancestor left with no live children.

    Does nothing if ``criterion`` is already archived, so a repeat call writes no history.
    """
    if _write_criterion_archived(criterion, user):
        _cascade_remove_from_group(criterion.group, user)


def _criterion_has_learner_progress(criterion_id: int) -> bool:
    """Return whether a learner status row references ``criterion_id``."""
    return StudentCompetencyCriterionStatus.objects.filter(criterion_id=criterion_id).exists()


def _group_has_learner_progress(group_id: int) -> bool:
    """Return whether a learner group-level status row references ``group_id``."""
    return StudentCompetencyCriteriaGroupStatus.objects.filter(group_id=group_id).exists()


def delete_or_archive_competency_criterion(criterion_id: int, user: UserType) -> CriterionDeletionResult:
    """
    Hard-delete ``criterion_id``, or archive it if a learner status row already references it.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    ``user`` must hold ``oel_tagging.can_tag_object`` for the taxonomy of the criterion's group and for
    the usage key its ``ObjectTag`` tags. The check runs before anything is locked or changed.

    An ancestor :class:`CompetencyCriteriaGroup` left with no live children by this call is cascaded in
    turn: hard-deleted if it has no children of any kind and no group-level status of its own, archived
    otherwise, including when only archived children remain. See ADR-0002 Decision 2.

    The criterion's own ObjectTag, on a hard delete or an archive alike, is kept while an active
    criterion uses it, archived when only archived criteria do, and otherwise deleted, or archived if it was
    already locked. No other ObjectTag on the object is touched.

    A repeat call on an archived criterion leaves it archived and returns ``archived=True``, whether or not a
    learner status row references it. A criterion archived by a group subtree archive may have none.

    Raises ``CompetencyCriterion.DoesNotExist`` if no such criterion exists (including one deleted
    concurrently), ``Tag.DoesNotExist`` if its competency tag was deleted concurrently, Django's
    ``PermissionDenied`` if ``user`` fails the permission check, and Django's ``ValidationError`` if
    the archive path's ``full_clean()`` rejects an invalid stored rule payload.

    The first read and the permission check run before any lock. The rest runs in one transaction that
    first takes a row lock on the competency's Tag row, the lock every CBE authoring writer of its
    criteria takes first, so a concurrent create waits until this call commits. The lock is held until the
    request commits, so other authoring writers for this competency, and inserts that reference its Tag
    row, wait meanwhile. The call then takes a row lock on the criterion's ObjectTag before it
    deletes or archives the criterion. A grade write and the tagging app's delete take those two row
    locks in the same order, which prevents a deadlock with either.

    The re-read under the lock and the ancestor walk's ``exists()`` checks rely on READ COMMITTED, the
    isolation level this repo always runs (see ``AGENTS.md``): they must see concurrent commits.

    A learner's grade saved at the same moment as a hard delete never loses data silently, but it can
    fail one side with an error. The delete checks for a status row and then deletes the criterion, and a
    grade write that inserts a status row in between is not waited for. There are four variants when
    the grade is the one that gets in first:

    - A status row committed before the status check: the delete archives the criterion, the normal path.
    - A status row committed after the check and before ``criterion.delete()`` collects its rows:
      ``ProtectedError``.
    - A grade write that has set the deletion lock on the ObjectTag and not yet committed: the delete
      waits for the grade transaction at its ObjectTag row lock, then fails with ``ProtectedError``.
    - A status row inserted but not yet committed when the delete runs, on an ObjectTag that was already
      deletion-locked: the delete waits for the grade transaction, then fails the foreign-key check with
      ``IntegrityError``.

    ``ProtectedError`` is a subclass of ``IntegrityError``. Either one rolls this transaction back and
    leaves the criterion in place, and the REST view maps both to a retryable 409, since a second delete
    archives the criterion. If the delete comes first instead, the grade fails inside the learner's grade
    transaction. When the delete also removes the criterion's ObjectTag, which it does unless another
    criterion references it, the grade's lock call waits for the delete to commit, finds the ObjectTag
    gone, and raises ``ObjectTag.DoesNotExist`` before any status is written. Otherwise the grade's status
    insert waits for the delete to commit and fails the foreign-key check with ``IntegrityError``.
    """
    criterion = CompetencyCriterion.objects.select_related("group__tag__taxonomy", "object_tag").get(pk=criterion_id)
    # The create path only accepts competency tags, and a group's tag never changes, so its taxonomy is set.
    assert criterion.group.tag.taxonomy is not None
    perm_obj = ObjectTagPermissionItem(taxonomy=criterion.group.tag.taxonomy, object_id=criterion.object_tag.object_id)
    # has_perm()'s stub expects a Model, but a rules predicate takes any object.
    if not user.has_perm("oel_tagging.can_tag_object", cast(Any, perm_obj)):
        raise PermissionDenied()
    tag_id = criterion.group.tag_id
    with transaction.atomic():
        # A lock rather than a constraint, because Django cascades deletes in Python and the database can't
        # catch three races that follow. A create that commits a new leaf and criterion between the ancestor
        # walk's emptiness check and the row-collecting SELECT inside ``group.delete()`` would have those rows
        # deleted silently, after the create call already returned success. Two deletes of sibling criteria in
        # one leaf would each still see the other's criterion and leave an empty leaf behind. A create that
        # reuses the same ObjectTag and commits between the "still referenced" check and the ObjectTag delete
        # would have its criterion cascaded away.
        Tag.objects.select_for_update().get(pk=tag_id)
        # Re-read under the Tag lock: a concurrent delete may have won; DoesNotExist propagates to the caller.
        criterion = CompetencyCriterion.objects.select_related("group", "object_tag").get(pk=criterion_id)
        # An archived criterion stays archived: a group subtree archive leaves criteria archived with no status.
        if criterion.archived or _criterion_has_learner_progress(criterion_id):
            # Lock the ObjectTag before archiving the criterion. The archive writes to the criterion row, and the
            # cleanup after it may archive the ObjectTag. A grade write locks the ObjectTag first and then inserts a
            # status row that locks the criterion, so taking them in the other order can deadlock, and the database
            # then fails one of the two requests. A constraint can't prevent this, because it doesn't control the
            # order in which transactions take row locks.
            ObjectTag.objects.select_for_update().filter(pk=criterion.object_tag_id).first()
            _archive_criterion(criterion, user)
            _archive_or_delete_unused_object_tags({criterion.object_tag_id})
            return CriterionDeletionResult(id=criterion_id, archived=True)
        group = criterion.group
        object_tag = criterion.object_tag
        # Take the ObjectTag's row lock before the criterion's. A grade write and the tagging app's delete both
        # take the two in that order, and deleting the criterion first can deadlock with either of them.
        ObjectTag.objects.select_for_update().filter(pk=object_tag.id).first()
        _set_history_user(criterion, user)
        criterion.delete()
        # Only this criterion's own ObjectTag is a candidate.
        _archive_or_delete_unused_object_tags({object_tag.id})
        _cascade_remove_from_group(group, user)
        return CriterionDeletionResult(id=criterion_id, archived=False)


def _resolve_competency_criteria_group_course(group: CompetencyCriteriaGroup) -> CourseRun:
    """
    Return the CourseRun that scopes the subtree rooted at ``group``.

    That is the course of the nearest group with one, starting at ``group`` itself and walking
    up through its ancestors, so a group may sit at any depth below its course-level group.

    Raises ValidationError (keyed "group_id") if ``group`` is a root CompetencyCriteriaGroup,
    whose subtree can span several courses, or if no group in its lineage has a course.
    """
    if group.parent_id is None:
        raise ValidationError({"group_id": _("group_id must not reference a root CompetencyCriteriaGroup.")})

    node: CompetencyCriteriaGroup | None = group
    while node is not None:
        if node.course is not None:
            return node.course
        node = node.parent
    raise ValidationError(
        {"group_id": _("group_id must reference a group under a course-level CompetencyCriteriaGroup.")}
    )


def _competency_criteria_subtree(target: CompetencyCriteriaGroup) -> tuple[set[int], list[CompetencyCriterion]]:
    """
    Return the ids of ``target`` and its descendant groups (found level by level), and the subtree's criteria.

    Must run inside a transaction that already holds the competency's Tag lock, so no tree change
    for that competency can land between this read and the delete or archive that follows it.
    """
    subtree_ids = {target.pk}
    level_ids = [target.pk]
    while level_ids:
        level_ids = list(
            CompetencyCriteriaGroup.objects.filter(parent_id__in=level_ids).values_list("pk", flat=True)
        )
        subtree_ids.update(level_ids)
    criteria = list(CompetencyCriterion.objects.filter(group_id__in=subtree_ids).order_by("pk"))
    return subtree_ids, criteria


def _archive_competency_criteria_subtree(
    target_group: CompetencyCriteriaGroup,
    all_group_ids: set[int],
    criteria: list[CompetencyCriterion],
    user: UserType,
) -> None:
    """Archive the subtree's groups and criteria, archive or delete its unused ObjectTags, then cascade above it."""
    object_tag_ids = {criterion.object_tag_id for criterion in criteria}
    # Take the row locks of the subtree's ObjectTags, in primary key order, before any criterion is archived. A
    # grade write and the tagging app's delete both lock an ObjectTag before its criterion, and archiving the
    # criteria first can deadlock with either of them. A constraint can't prevent this, because it doesn't control
    # the order in which transactions take row locks.
    list(
        ObjectTag.objects.select_for_update().filter(pk__in=object_tag_ids).order_by("pk").values_list("pk", flat=True)
    )
    # The criteria are written without #674's per-criterion cascade: every group in the subtree is archived
    # here, and the one upward walk below covers the target's ancestors. The subtree's ObjectTags are
    # archived or deleted after the archive when no active criterion uses them, so an assignment nothing
    # measures stops showing the tag.
    for group in CompetencyCriteriaGroup.objects.filter(id__in=all_group_ids, archived=False):
        _archive_group(group, user)
    for criterion in criteria:
        _write_criterion_archived(criterion, user)
    _archive_or_delete_unused_object_tags(object_tag_ids)
    if target_group.parent is not None:
        _cascade_remove_from_group(target_group.parent, user)


def _subtree_has_learner_progress(group_ids: set[int], criterion_ids: list[int]) -> bool:
    """Return whether a learner status row references any group in ``group_ids`` or any of ``criterion_ids``."""
    return (
        StudentCompetencyCriteriaGroupStatus.objects.filter(group_id__in=group_ids).exists()
        or StudentCompetencyCriterionStatus.objects.filter(criterion_id__in=criterion_ids).exists()
    )


def _archive_or_delete_unused_object_tags(object_tag_ids_of_removed_or_archived_criteria: set[int]) -> None:
    """
    Archive or delete each of the given ObjectTags that no active criterion uses.

    The ids are those of the ObjectTags of criteria that were just removed or archived. Each id ends in one of
    three states, and no other ObjectTag on the object, in any taxonomy, is read or written:

    - Left alone, if an active criterion still uses it.
    - Locked with ``lock_object_tags_for_deletion()`` and then deleted, which archives it, if only archived
      criteria use it. Hard-deleting it would cascade into those criteria through
      ``CompetencyCriterion.object_tag``, so the ObjectTag is archived and the archived criteria keep it.
    - Deleted, if no criterion uses it. An ObjectTag that is already locked is archived by the deletion
      instead.

    An id with no ObjectTag row is skipped, so a repeat call is harmless.

    Once the transaction commits, the objects of the ObjectTags this call archives or deletes are queued for
    CONTENT_OBJECT_ASSOCIATIONS_CHANGED, once each. ObjectTags that were already archived are not.

    The caller must hold the competency's ``Tag`` row lock, because the reference check is check-then-act.
    Without that lock, a create that reuses the same ObjectTag and commits between the check and the delete
    would have its new criterion deleted by the cascade. The caller must also lock the ObjectTag rows before
    it writes or deletes any criterion. A grade write and a tagging-layer delete, such as a Studio tag removal,
    lock the ObjectTag before the criterion too, so neither can deadlock with the caller.
    """
    if not object_tag_ids_of_removed_or_archived_criteria:
        return
    criterion_states = list(
        CompetencyCriterion.objects.filter(
            object_tag_id__in=object_tag_ids_of_removed_or_archived_criteria
        ).values_list("object_tag_id", "archived")
    )
    # A hard delete calls this after deleting its criterion, so a given ObjectTag may have no criterion left. Those
    # ObjectTags are not locked here, so the delete below removes them unless they were already locked.
    object_tag_ids_with_criteria = {object_tag_id for object_tag_id, _archived in criterion_states}
    object_tag_ids_used_by_active_criteria = {
        object_tag_id for object_tag_id, archived in criterion_states if not archived
    }
    object_tag_ids_to_archive_or_delete = (
        object_tag_ids_of_removed_or_archived_criteria - object_tag_ids_used_by_active_criteria
    )
    object_tag_ids_used_only_by_archived_criteria = (
        object_tag_ids_with_criteria - object_tag_ids_used_by_active_criteria
    )
    # Lock only the ids a criterion references: lock_object_tags_for_deletion() raises on an id with no row.
    if object_tag_ids_used_only_by_archived_criteria:
        lock_object_tags_for_deletion(object_tag_ids_used_only_by_archived_criteria)
    # Read before the delete, which archives or removes the rows. An archived row already hides the tag.
    removed_object_ids = set(
        ObjectTag.objects.filter(pk__in=object_tag_ids_to_archive_or_delete, archived=False).values_list(
            "object_id", flat=True
        )
    )
    ObjectTag.objects.filter(pk__in=object_tag_ids_to_archive_or_delete).delete()
    tagging_api.queue_content_object_associations_changed(removed_object_ids)


def delete_or_archive_competency_criteria_group(group_id: int, user: UserType) -> GroupDeletionResult:
    """
    Hard-delete the CompetencyCriteriaGroup subtree rooted at `group_id`, or archive it whole.

    UNSTABLE: the criteria-authoring family is incomplete, so its validation and group update
    and archive behavior may change this function's shape without a deprecation cycle.

    ``user`` must hold ``oel_tagging.can_tag_object`` for the course of the nearest group with one,
    starting at the target. The check runs before anything is locked or changed.

    The subtree is the target group plus every descendant group and leaf CompetencyCriterion.
    Hard-deleted if no learner status exists anywhere in it; archived in place, all-or-nothing,
    if any does. Either way, each ancestor left with no live children is then hard-deleted or
    archived, as for a criterion delete (ADR-0002 Decision 2).

    Only the ObjectTags of the subtree's criteria are touched, hard delete or archive alike, and
    each is kept while an active criterion uses it, archived when only archived criteria do, and otherwise
    deleted, or archived if it was already locked; no other ObjectTag on the object is changed.

    The first read and the permission check run before any lock. The rest runs in one transaction that
    first takes a row lock on the competency's Tag row, the same lock a create or a criterion
    delete for that competency takes first, so those wait until this call commits. The call then
    takes row locks on the ObjectTags of the subtree's criteria before it deletes or archives anything,
    the order a grade write and the tagging app's delete also use, which prevents a deadlock with either.

    A learner status written concurrently, after this call's progress check, makes the call
    archive the subtree instead of deleting it, provided a second progress check finds a status on
    the subtree. If it finds none, the failure came from outside the subtree, such as a status that
    reached an ancestor group during the cascade, and the original ``IntegrityError`` is re-raised
    with nothing changed. A caller may retry: the retry re-checks, then deletes or archives.

    The archive path saves each criterion through ``CompetencyCriterion.save()``, which re-validates
    the stored rule payload. One criterion with an invalid stored payload therefore fails the whole
    call with ``ValidationError`` and nothing changes.

    When a hard delete commits first, a learner's grade write for any criterion in the subtree fails
    inside the learner's grade transaction, as it does for a single criterion (see
    :func:`delete_or_archive_competency_criterion`).

    A repeat call on an archived group leaves it archived and returns ``archived=True``.

    The hard delete removes descendants through Django's cascade, which writes their history rows without
    ``history_user``. When the call comes through the REST view, simple_history's ``HistoryRequestMiddleware``
    fills the user in, so only in-process callers get null there. The archive path records the user on every row.

    Raises ``CompetencyCriteriaGroup.DoesNotExist`` if the group is gone (including a concurrent
    delete), ``Tag.DoesNotExist`` if its competency tag was deleted concurrently, ``PermissionDenied``
    if ``user`` fails the check, ``ValidationError`` (keyed "group_id") for a root group or a group
    with no course-level group in its lineage, ``ValidationError`` for an invalid stored rule payload
    on the archive path, and ``IntegrityError`` when the delete races with a write outside the target
    subtree.
    """
    group = CompetencyCriteriaGroup.objects.select_related("tag__taxonomy").get(pk=group_id)
    course = _resolve_competency_criteria_group_course(group)
    # A group's tag is always a competency tag, so its taxonomy is always set.
    assert group.tag.taxonomy is not None
    perm_obj = ObjectTagPermissionItem(taxonomy=group.tag.taxonomy, object_id=str(course.course_key))
    # The rules-based permission takes an ObjectTagPermissionItem, but django-stubs types the
    # has_perm object argument as a Model.
    if not user.has_perm("oel_tagging.can_tag_object", cast(Any, perm_obj)):
        raise PermissionDenied()
    tag_id = group.tag_id
    with transaction.atomic():
        # Take the Tag lock that associate_competency_criterion() takes first, so no create for this
        # competency runs while this delete does. Without the lock, a create could commit a criterion
        # into this subtree after the subtree is read below, and target_group.delete() would
        # cascade-delete that criterion after the create had returned success. A create could also
        # reuse an ObjectTag at the moment this call deletes it as orphaned, and lose its new
        # criterion the same way.
        Tag.objects.select_for_update().get(pk=tag_id)
        # Read under the Tag lock: a concurrent delete may have won, and DoesNotExist propagates.
        target_group = CompetencyCriteriaGroup.objects.get(pk=group_id)
        subtree_ids, criteria = _competency_criteria_subtree(target_group)
        criterion_ids = [criterion.pk for criterion in criteria]
        # An archived target stays archived: its subtree may hold archived rows with no status of their own.
        should_archive = target_group.archived or _subtree_has_learner_progress(subtree_ids, criterion_ids)
        if not should_archive:
            try:
                # Savepoint: a learner status committed after the progress check above makes the delete
                # fail on its PROTECT foreign key, and only this block must roll back.
                with transaction.atomic():
                    parent_group = target_group.parent
                    # Take the row locks of the subtree's ObjectTags, in primary key order, before any criterion
                    # is deleted. A grade write and the tagging app's delete both lock an ObjectTag before its
                    # criterion, and deleting the criteria first can deadlock with either of them.
                    list(
                        ObjectTag.objects.select_for_update()
                        .filter(pk__in={criterion.object_tag_id for criterion in criteria})
                        .order_by("pk")
                        .values_list("pk", flat=True)
                    )
                    _set_history_user(target_group, user)
                    target_group.delete()
                    _archive_or_delete_unused_object_tags({criterion.object_tag_id for criterion in criteria})
                    if parent_group is not None:
                        _cascade_remove_from_group(parent_group, user)
            except IntegrityError:
                # Archive only if the failure traces to the subtree's own progress. A status on an ancestor
                # group, or any other integrity failure, would not be fixed by archiving the subtree. The
                # re-query is needed because the status may have landed after the pre-check above.
                if not _subtree_has_learner_progress(subtree_ids, criterion_ids):
                    raise
                should_archive = True
                # target_group.delete() sets the instance's pk to None even though the savepoint rolled the row
                # back, so re-read it.
                target_group = CompetencyCriteriaGroup.objects.get(pk=group_id)
        if should_archive:
            _archive_competency_criteria_subtree(target_group, subtree_ids, criteria, user)
        # History tables don't record the ObjectTags a hard delete removes, so this line is the record of it.
        log.info(
            "Competency criteria group %s (tag %s) %s by user %s, permission checked against course %s: "
            "%s descendant groups, %s criteria in the subtree.",
            group_id,
            tag_id,
            "archived" if should_archive else "hard-deleted",
            user.pk,
            course.course_key,
            len(subtree_ids) - 1,
            len(criteria),
        )
        return GroupDeletionResult(
            id=group_id,
            archived=should_archive,
            cascaded_group_count=len(subtree_ids) - 1,
            cascaded_criteria_count=len(criteria),
        )


def copy_competency_criteria_for_course_rerun(
    source_course_key: CourseKey,
    destination_course_key: CourseKey,
    *,
    skipped_taxonomy_ids: Collection[int] = (),
    user: UserType | None = None,
) -> CompetencyCriteriaCopyResult:
    """
    Copy the source run's non-archived criteria tree, minus ``skipped_taxonomy_ids``, onto the destination run.

    A source key with no CourseRun copies nothing and returns zero counts. A competency already on the destination
    run is skipped with a warning. The destination run must have no criterion on a taxonomy ancestor or descendant
    of a copied competency: the copy does not check for one. Everything runs in one transaction, so a failure copies
    nothing.

    A criterion on an archived tag association, tag, or taxonomy is left out, and so is any group left with no
    criterion. ADR 0003 says an archived association behaves as gone, and the caller's tag copy leaves those
    associations off the destination run, so this filter and that copy must agree.

    The destination run gets its ``CompetencyCourseRun`` row when at least one group is created.

    Every created row's history gets the change reason "Copied from <source course key>" and, when given,
    ``user`` as its author. ``user`` is used for nothing else: no permission is checked, so a rerun never drops a
    rule for lack of permission.

    The caller, openedx-platform's course rerun task, must create the destination run's ObjectTags in the same
    transaction, before calling this function. Unlike :func:`create_competency_criterion`, the copy takes no lock on
    the competency's Tag row and relies on that instead: each ObjectTag insert holds a foreign-key lock on its Tag
    row until commit, so the delete and archive paths, which lock that row, wait until the copy commits. Taking the
    Tag lock here would upgrade those shared locks to exclusive ones and deadlock two overlapping reruns that share
    a competency. A caller that creates the ObjectTags in an earlier transaction leaves the copy open to a race with
    a concurrent delete or archive of the competency's last criterion.

    UNSTABLE: the criteria-authoring family is incomplete, so this function's shape may change without a
    deprecation cycle.

    :raises CourseRun.DoesNotExist: if ``destination_course_key`` has no CourseRun.
    :raises ObjectTag.DoesNotExist: if a live source tag association that a copied criterion uses has no
        counterpart on the destination run.
    :raises ValidationError: if a stored custom rule override no longer validates.
    :raises InvalidKeyError: if a criterion's object id is not a usage key, such as a course key.
    :raises ValueError: if a criterion's object id is a library block's usage key, which cannot be mapped into a
        course.
    :raises IntegrityError: if two copies race on the course-level group's unique constraint.
    """
    with transaction.atomic():
        try:
            source_run = get_course_run(source_course_key)
        except CourseRun.DoesNotExist:
            return CompetencyCriteriaCopyResult(groups_created=0, criteria_created=0)
        destination_run = get_course_run(destination_course_key)

        course_level_groups = _get_course_level_groups_to_copy(source_run, destination_run, skipped_taxonomy_ids)
        if not course_level_groups:
            return CompetencyCriteriaCopyResult(groups_created=0, criteria_created=0)
        child_groups_by_parent_id, criteria = _load_subtrees_to_copy(course_level_groups)
        group_ids_with_criteria = _get_group_ids_with_criteria(child_groups_by_parent_id, criteria)
        if not group_ids_with_criteria:
            return CompetencyCriteriaCopyResult(groups_created=0, criteria_created=0)
        destination_object_tags = _get_destination_object_tags(criteria, destination_course_key)

        # A run with criteria has this row; authoring creates it with the first criterion. Not locked: the row's lock
        # only serializes authoring's per-run containment check, which the copy doesn't run.
        CompetencyCourseRun.objects.get_or_create(course_run=destination_run)
        change_reason = f"Copied from {source_course_key}"
        pending = _create_course_level_groups(
            [group for group in course_level_groups if group.id in group_ids_with_criteria],
            destination_run,
            user,
            change_reason,
        )
        course_level_groups_created = len(pending)
        subtree_groups_created, criteria_created = _create_subtrees(
            pending,
            child_groups_by_parent_id,
            criteria,
            group_ids_with_criteria=group_ids_with_criteria,
            destination_object_tags=destination_object_tags,
            user=user,
            change_reason=change_reason,
        )
        return CompetencyCriteriaCopyResult(
            groups_created=course_level_groups_created + subtree_groups_created, criteria_created=criteria_created,
        )


def _create_course_level_groups(
    source_groups: list[CompetencyCriteriaGroup],
    destination_run: CourseRun,
    user: UserType | None,
    change_reason: str,
) -> deque[tuple[int, CompetencyCriteriaGroup]]:
    """
    Create a course-level group on ``destination_run`` for each of ``source_groups``.

    Return (source group id, new group) pairs.
    """
    name_max_length = CompetencyCriteriaGroup._meta.get_field("name").max_length
    created: deque[tuple[int, CompetencyCriteriaGroup]] = deque()
    for source_group in source_groups:
        copied_group = CompetencyCriteriaGroup(
            tag=source_group.tag,
            course=destination_run,
            parent_id=source_group.parent_id,
            # The name _create_leaf_group() gives a course-level group.
            name=f"{source_group.tag.value} — {destination_run.title}"[:name_max_length],
            ordering=source_group.ordering,
            logic_operator=source_group.logic_operator,
        )
        _save_copied_row(copied_group, user, change_reason)
        created.append((source_group.id, copied_group))
    return created


def _create_subtrees(
    pending: deque[tuple[int, CompetencyCriteriaGroup]],
    child_groups_by_parent_id: dict[int, list[CompetencyCriteriaGroup]],
    criteria: list[CompetencyCriterion],
    *,
    group_ids_with_criteria: set[int],
    destination_object_tags: dict[int, ObjectTag],
    user: UserType | None,
    change_reason: str,
) -> tuple[int, int]:
    """
    Copy, level by level, the criteria and the groups in ``group_ids_with_criteria`` below each pair in ``pending``.

    Each pair is (source group id, new group). Empties ``pending``. Returns how many groups and how many criteria it
    created, not counting the groups ``pending`` started with.
    """
    criteria_by_group_id: dict[int, list[CompetencyCriterion]] = {}
    for criterion in criteria:
        criteria_by_group_id.setdefault(criterion.group_id, []).append(criterion)

    groups_created = criteria_created = 0
    while pending:
        source_group_id, copied_group = pending.popleft()
        for criterion in criteria_by_group_id.get(source_group_id, []):
            # Keeps the source criterion's rule profile even when it is archived (ADR 0002 records this exception).
            copied_criterion = CompetencyCriterion(
                group=copied_group,
                object_tag=destination_object_tags[criterion.id],
                rule_profile_id=criterion.rule_profile_id,
                rule_type_override=criterion.rule_type_override,
                rule_payload_override=criterion.rule_payload_override,
            )
            _save_copied_row(copied_criterion, user, change_reason)
            criteria_created += 1
        for child in child_groups_by_parent_id.get(source_group_id, []):
            if child.id not in group_ids_with_criteria:
                continue
            copied_child = CompetencyCriteriaGroup(
                tag_id=child.tag_id,
                parent=copied_group,
                name=child.name,
                ordering=child.ordering,
                logic_operator=child.logic_operator,
            )
            _save_copied_row(copied_child, user, change_reason)
            groups_created += 1
            pending.append((child.id, copied_child))
    return groups_created, criteria_created


def _save_copied_row(
    instance: CompetencyCriteriaGroup | CompetencyCriterion, user: UserType | None, change_reason: str,
) -> None:
    """Save a new copied row, recording ``user`` (when given) and ``change_reason`` in its history row."""
    if user is not None:
        _set_history_user(instance, user)
    # The history manager and _change_reason are simple_history's, which the type stubs don't describe.
    row: Any = instance
    reason_max_length = row.history.model._meta.get_field("history_change_reason").max_length
    row._change_reason = change_reason[:reason_max_length]  # pylint: disable=protected-access
    instance.save()


def _get_course_level_groups_to_copy(
    source_run: CourseRun, destination_run: CourseRun, skipped_taxonomy_ids: Collection[int],
) -> list[CompetencyCriteriaGroup]:
    """
    Return the source run's non-archived course-level groups, minus ``skipped_taxonomy_ids``, to copy.

    A competency that already has a group on the destination run is left out with a warning.
    """
    source_course_level_groups = (
        CompetencyCriteriaGroup.objects.filter(
            course=source_run, archived=False, parent__isnull=False, parent__archived=False,
        )
        # create_competency_criterion() gives each criterion its group's tag, so this skips every criterion too.
        .exclude(tag__taxonomy_id__in=skipped_taxonomy_ids)
        .select_related("tag")
        .order_by("id")
    )
    destination_tag_ids = set(
        CompetencyCriteriaGroup.objects.filter(course=destination_run).values_list("tag_id", flat=True)
    )
    course_level_groups: list[CompetencyCriteriaGroup] = []
    for source_group in source_course_level_groups:
        # Lets a retry after a partly failed rerun finish instead of hitting the course-level unique constraint.
        if source_group.tag_id in destination_tag_ids:
            log.warning(
                "Skipping competency %r (tag %s) in the copy from %s to %s: it already has a group on the "
                "destination run.",
                source_group.tag.value, source_group.tag_id, source_run.course_key, destination_run.course_key,
            )
        else:
            course_level_groups.append(source_group)
    return course_level_groups


def _load_subtrees_to_copy(
    course_level_groups: list[CompetencyCriteriaGroup],
) -> tuple[dict[int, list[CompetencyCriteriaGroup]], list[CompetencyCriterion]]:
    """
    Return the non-archived groups below ``course_level_groups`` by parent id, and the criteria to copy.

    The criteria are the non-archived ones in ``course_level_groups`` and in the groups below them, minus those on
    an archived tag association, tag, or taxonomy, as :func:`copy_competency_criteria_for_course_rerun` explains.
    """
    child_groups_by_parent_id = _get_descendant_groups(course_level_groups)
    group_ids = [group.id for group in course_level_groups]
    for children in child_groups_by_parent_id.values():
        group_ids.extend(child.id for child in children)
    criteria = (
        CompetencyCriterion.objects.filter(
            group_id__in=group_ids, archived=False, object_tag__in=ObjectTag.objects.unarchived(),
        )
        .select_related("object_tag")
        .order_by("id")
    )
    return child_groups_by_parent_id, list(criteria)


def _get_descendant_groups(
    course_level_groups: list[CompetencyCriteriaGroup],
) -> dict[int, list[CompetencyCriteriaGroup]]:
    """
    Return the non-archived groups below ``course_level_groups``, keyed by parent id and sorted by ``ordering``.

    Nothing below an archived group is returned.
    """
    # Loads every non-archived descendant of these competencies, on any run, so the depth costs no extra queries.
    candidates = CompetencyCriteriaGroup.objects.filter(
        tag_id__in={group.tag_id for group in course_level_groups},
        course__isnull=True,
        parent__isnull=False,
        archived=False,
    ).order_by("ordering", "id")
    candidates_by_parent_id: dict[int, list[CompetencyCriteriaGroup]] = {}
    for group in candidates:
        assert group.parent_id is not None
        candidates_by_parent_id.setdefault(group.parent_id, []).append(group)

    child_groups_by_parent_id: dict[int, list[CompetencyCriteriaGroup]] = {}
    pending = [group.id for group in course_level_groups]
    while pending:
        parent_id = pending.pop()
        children = candidates_by_parent_id.get(parent_id, [])
        child_groups_by_parent_id[parent_id] = children
        pending.extend(child.id for child in children)
    return child_groups_by_parent_id


def _get_group_ids_with_criteria(
    child_groups_by_parent_id: dict[int, list[CompetencyCriteriaGroup]],
    criteria: list[CompetencyCriterion],
) -> set[int]:
    """
    Return the ids of the groups that hold one of ``criteria`` or have one anywhere beneath them.
    """
    parent_id_by_group_id: dict[int, int] = {}
    for parent_id, children in child_groups_by_parent_id.items():
        for child in children:
            parent_id_by_group_id[child.id] = parent_id

    group_ids_with_criteria: set[int] = set()
    for criterion in criteria:
        group_id: int | None = criterion.group_id
        # A course-level group has no parent entry, so the walk up stops there.
        while group_id is not None and group_id not in group_ids_with_criteria:
            group_ids_with_criteria.add(group_id)
            group_id = parent_id_by_group_id.get(group_id)
    return group_ids_with_criteria


def _get_destination_object_tags(
    criteria: list[CompetencyCriterion],
    destination_course_key: CourseKey,
) -> dict[int, ObjectTag]:
    """
    Return the destination run's ObjectTag for each criterion, keyed by criterion id.

    Raises ObjectTag.DoesNotExist if the same block in ``destination_course_key`` lacks the criterion's tag.
    """
    destination_object_id_by_criterion_id: dict[int, str] = {}
    for criterion in criteria:
        destination_object_id = _map_object_id_into_course(criterion.object_tag.object_id, destination_course_key)
        destination_object_id_by_criterion_id[criterion.id] = destination_object_id

    candidate_object_tags = ObjectTag.objects.filter(
        object_id__in=set(destination_object_id_by_criterion_id.values()),
        tag_id__in={criterion.object_tag.tag_id for criterion in criteria},
    )
    object_tags_by_key: dict[tuple[str, int | None, int | None], ObjectTag] = {}
    for object_tag in candidate_object_tags:
        key = (object_tag.object_id, object_tag.taxonomy_id, object_tag.tag_id)
        object_tags_by_key[key] = object_tag

    destination_object_tags: dict[int, ObjectTag] = {}
    for criterion in criteria:
        source_object_tag = criterion.object_tag
        destination_object_id = destination_object_id_by_criterion_id[criterion.id]
        key = (destination_object_id, source_object_tag.taxonomy_id, source_object_tag.tag_id)
        if key not in object_tags_by_key:
            raise ObjectTag.DoesNotExist(f"No ObjectTag {key} on the destination run.")
        destination_object_tags[criterion.id] = object_tags_by_key[key]
    return destination_object_tags


def _map_object_id_into_course(object_id: str, course_key: CourseKey) -> str:
    """
    Return the usage key string ``object_id`` rewritten to point at the same block in ``course_key``.
    """
    usage_key = UsageKey.from_string(object_id)
    mapped_usage_key = usage_key.map_into_course(course_key)
    return str(mapped_usage_key)
