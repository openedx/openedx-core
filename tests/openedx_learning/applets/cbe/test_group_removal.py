"""Tests for delete_or_archive_competency_criteria_group(), which reuses _cascade_remove_from_group() unchanged."""
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from unittest.mock import patch

import pytest
import rules
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from rules.permissions import permissions as rule_permissions

from openedx_catalog.models import CourseRun
from openedx_learning.api import delete_or_archive_competency_criteria_group
from openedx_learning.applets.cbe import api as cbe_api
from openedx_learning.applets.cbe.api import _resolve_competency_criteria_group_course
from openedx_learning.applets.cbe.api import _subtree_has_learner_progress as subtree_has_learner_progress
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    MasteryStatus,
    StudentCompetencyCriteriaGroupStatus,
    StudentCompetencyCriterionStatus,
)
from openedx_tagging.api import get_object_tags, tag_object
from openedx_tagging.models import ObjectTag, Tag

pytestmark = pytest.mark.django_db

CHANGE_OBJECTTAG_OBJECTID = "oel_tagging.change_objecttag_objectid"
CHANGE_OBJECTTAG_TAXONOMY = "oel_tagging.change_objecttag_taxonomy"


@pytest.fixture(autouse=True)
def _allow_object_level_tagging() -> Iterator[None]:
    """
    Let any user tag any object; restore the real rule afterwards.

    openedx_tagging denies change_objecttag_objectid to everyone and leaves the real Studio-role
    check to openedx-platform, so these tests substitute a permissive one.
    """
    original = rule_permissions[CHANGE_OBJECTTAG_OBJECTID]
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, lambda _user, _object_id: True)
    yield
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, original)


def _make_object_tag(competency_taxonomy: CompetencyTaxonomy, tag: Tag, object_id: str) -> ObjectTag:
    """Create an ObjectTag for `object_id`, distinct from the conftest `object_tag` fixture's own row."""
    return ObjectTag.objects.create(object_id=object_id, taxonomy=competency_taxonomy, tag=tag)


def _make_criterion(
    group: CompetencyCriteriaGroup, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile
) -> CompetencyCriterion:
    """Create a CompetencyCriterion under `group`, on the system-default rule profile."""
    return CompetencyCriterion.objects.create(group=group, object_tag=object_tag, rule_profile=default_rule_profile)


def _progress_check_misses_the_status_once() -> Any:
    """
    Stand in for ``_subtree_has_learner_progress`` so its first call, the pre-check, reports no progress.

    Every later call runs the real query, as the fallback's re-check does, so a status row that exists
    by then is found.
    """
    calls = 0

    def check(group_ids: set[int], criterion_ids: list[int]) -> bool:
        nonlocal calls
        calls += 1
        return False if calls == 1 else subtree_has_learner_progress(group_ids, criterion_ids)

    return patch.object(cbe_api, "_subtree_has_learner_progress", side_effect=check)


# =================================================================================================
# Hard-delete vs. archive, and the reported counts
# =================================================================================================


def test_leaf_group_with_no_descendants_or_criteria_hard_deletes_with_zero_counts(
    user, tag: Tag, course_run: CourseRun,
) -> None:
    """Deleting an empty, childless target group reports both cascade counts as zero."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.id == target.id
    assert result.archived is False
    assert result.cascaded_group_count == 0
    assert result.cascaded_criteria_count == 0
    assert not CompetencyCriteriaGroup.objects.filter(id=target.id).exists()


def test_multilevel_cascade_hard_delete_counts_the_descendant_group_and_both_criteria(
    user, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile,
) -> None:
    """A target group with one child group holding two criteria reports exactly those counts."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    object_tag_a = _make_object_tag(competency_taxonomy, tag, "obj-a")
    object_tag_b = _make_object_tag(competency_taxonomy, tag, "obj-b")
    criterion_a = _make_criterion(child, object_tag_a, default_rule_profile)
    criterion_b = _make_criterion(child, object_tag_b, default_rule_profile)

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is False
    assert result.cascaded_group_count == 1
    assert result.cascaded_criteria_count == 2
    assert not CompetencyCriteriaGroup.objects.filter(id=target.id).exists()
    assert not CompetencyCriteriaGroup.objects.filter(id=child.id).exists()
    assert not CompetencyCriterion.objects.filter(id__in=[criterion_a.id, criterion_b.id]).exists()


def test_archive_when_status_exists_at_a_buried_grandchild_criterion(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    A learner status on a criterion several levels below the target archives the whole subtree
    -- every group and criterion in it -- with the cascade counts still reported accurately.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    mid = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=mid)
    criterion = _make_criterion(leaf, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    assert result.cascaded_group_count == 2
    assert result.cascaded_criteria_count == 1
    target.refresh_from_db()
    mid.refresh_from_db()
    leaf.refresh_from_db()
    criterion.refresh_from_db()
    assert target.archived is True
    assert mid.archived is True
    assert leaf.archived is True
    assert criterion.archived is True


def _history_count(model_name: str, pk: int) -> int:
    """Return how many historical rows exist for the ``model_name`` row ``pk``."""
    return apps.get_model("openedx_learning", model_name).objects.filter(id=pk).count()


def _latest_history_user(model_name: str, pk: int) -> Any:
    """Return the user recorded on the newest historical row of the ``model_name`` row ``pk``."""
    historical = apps.get_model("openedx_learning", model_name)
    return historical.objects.filter(id=pk).order_by("-history_date", "-history_id").first().history_user


def test_subtree_archive_records_the_acting_user_in_history(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """Archiving a subtree records the acting user on the newest historical row of each archived group and criterion."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion = _make_criterion(child, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    delete_or_archive_competency_criteria_group(target.id, user)

    for group in (target, child, root):
        assert _latest_history_user("HistoricalCompetencyCriteriaGroup", group.id) == user
    assert _latest_history_user("HistoricalCompetencyCriterion", criterion.id) == user


def test_hard_delete_records_the_acting_user_on_the_targets_deletion_history(
    user, *, tag: Tag, course_run: CourseRun,
) -> None:
    """The history row written when the target group is deleted carries the acting user."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target_id = target.id

    delete_or_archive_competency_criteria_group(target_id, user)

    assert _latest_history_user("HistoricalCompetencyCriteriaGroup", target_id) == user


def test_repeat_delete_on_an_archived_subtree_writes_no_history(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    A second delete of an already-archived subtree returns archived=True and writes no new historical
    row for the target, its descendants, its criteria, or its ancestors.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion = _make_criterion(child, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    delete_or_archive_competency_criteria_group(target.id, user)

    def counts() -> tuple[int, ...]:
        return (
            *(_history_count("HistoricalCompetencyCriteriaGroup", g.id) for g in (target, child, root)),
            _history_count("HistoricalCompetencyCriterion", criterion.id),
        )

    before = counts()

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.id == target.id
    assert result.archived is True
    target.refresh_from_db()
    assert target.archived is True
    assert counts() == before


def test_repeat_delete_on_an_archived_subtree_keeps_a_later_retag(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    A second delete of an already-archived subtree does not archive or delete ObjectTags again, so an
    ObjectTag an author re-applied after the first delete stays active.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion = _make_criterion(child, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    delete_or_archive_competency_criteria_group(target.id, user)
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True

    tag_object(object_tag.object_id, competency_taxonomy, [tag.value])
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is False

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    target.refresh_from_db()
    assert target.archived is True
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is False


# =================================================================================================
# ObjectTag cleanup
# =================================================================================================


def test_orphaned_object_tag_is_removed_on_hard_delete(
    user, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile,
) -> None:
    """An object_tag referenced only by a criterion inside the deleted subtree is untagged too."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    object_tag = _make_object_tag(competency_taxonomy, tag, "obj-only-in-subtree")
    _make_criterion(target, object_tag, default_rule_profile)

    delete_or_archive_competency_criteria_group(target.id, user)

    assert not ObjectTag.objects.filter(id=object_tag.id).exists()


def test_shared_object_tag_survives_when_a_criterion_outside_the_subtree_still_references_it(
    user, tag: Tag, course_run: CourseRun, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """
    Two criteria, in two different groups, referencing the same object_tag (a deliberate second
    association per ADR-0002): hard-deleting one group's subtree leaves the other group, its
    criterion, and the shared object_tag, all intact.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    sibling = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    _make_criterion(target, object_tag, default_rule_profile)
    sibling_criterion = _make_criterion(sibling, object_tag, default_rule_profile)

    delete_or_archive_competency_criteria_group(target.id, user)

    assert ObjectTag.objects.filter(id=object_tag.id).exists()
    assert CompetencyCriterion.objects.filter(id=sibling_criterion.id).exists()


def test_untag_with_the_competency_taxonomy_disabled_removes_only_the_orphaned_object_tag(
    user, competency_taxonomy: CompetencyTaxonomy, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile,
) -> None:
    """
    With the taxonomy disabled the tagging API hides its tags, but the delete removes only the
    subtree's orphaned ObjectTag, so it succeeds and the object's other ObjectTag and its criterion
    stay. The taxonomy-level permission rule denies every user on a disabled taxonomy, so the test
    substitutes a permissive one to reach the untag step.
    """
    assert object_tag.tag is not None
    tag = object_tag.tag
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    other_tag = Tag.objects.create(taxonomy=competency_taxonomy, value="Reading Poetry")
    other_object_tag = _make_object_tag(competency_taxonomy, other_tag, object_tag.object_id)
    other_criterion = _make_criterion(
        CompetencyCriteriaGroup.objects.create(tag=other_tag), other_object_tag, default_rule_profile
    )
    competency_taxonomy.enabled = False
    competency_taxonomy.save()
    original = rule_permissions[CHANGE_OBJECTTAG_TAXONOMY]
    rules.set_perm(CHANGE_OBJECTTAG_TAXONOMY, lambda _user, _taxonomy: True)

    try:
        result = delete_or_archive_competency_criteria_group(target.id, user)
    finally:
        rules.set_perm(CHANGE_OBJECTTAG_TAXONOMY, original)

    assert result.archived is False
    assert not CompetencyCriteriaGroup.objects.filter(id=target.id).exists()
    assert not CompetencyCriterion.objects.filter(id=criterion.id).exists()
    assert not ObjectTag.objects.filter(id=object_tag.id).exists()
    assert CompetencyCriterion.objects.filter(id=other_criterion.id).exists()
    assert ObjectTag.objects.filter(id=other_object_tag.id).exists()


def test_hard_delete_leaves_a_tag_of_another_competency_on_the_same_object(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """An ObjectTag for another competency tag on the same object survives the delete together with its criterion."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    _make_criterion(target, object_tag, default_rule_profile)
    other_tag = Tag.objects.create(taxonomy=competency_taxonomy, value="Reading Poetry")
    other_object_tag = _make_object_tag(competency_taxonomy, other_tag, object_tag.object_id)
    other_criterion = _make_criterion(
        CompetencyCriteriaGroup.objects.create(tag=other_tag), other_object_tag, default_rule_profile
    )

    delete_or_archive_competency_criteria_group(target.id, user)

    assert not ObjectTag.objects.filter(id=object_tag.id).exists()
    assert ObjectTag.objects.filter(id=other_object_tag.id).exists()
    assert CompetencyCriterion.objects.filter(id=other_criterion.id).exists()


def test_hard_delete_removes_an_object_tag_shared_by_two_criteria_in_the_subtree_once(
    user, tag: Tag, course_run: CourseRun, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """Two criteria in the deleted subtree share one orphaned ObjectTag: the delete succeeds and the row is gone."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    _make_criterion(target, object_tag, default_rule_profile)
    _make_criterion(child, object_tag, default_rule_profile)

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is False
    assert not CompetencyCriterion.objects.filter(group_id__in=[target.id, child.id]).exists()
    assert not ObjectTag.objects.filter(id=object_tag.id).exists()


def test_group_status_committed_after_the_progress_check_archives_instead_of_deleting(
    user, *, tag: Tag, course_run: CourseRun, now: datetime,
) -> None:
    """A group-level status row that lands after the progress check also falls back to archiving."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=target, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    with _progress_check_misses_the_status_once():
        result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    target.refresh_from_db()
    assert target.archived is True


def test_status_inserted_right_after_the_progress_check_archives_instead_of_deleting(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    A status row written between the progress check and the delete makes the delete fail on the PROTECT
    foreign key. The fallback's re-check finds the row, so the subtree is archived rather than the error
    being raised, with the counts reported and every ObjectTag kept.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    calls = 0

    def graded_right_after_the_first_check(group_ids: set[int], criterion_ids: list[int]) -> bool:
        nonlocal calls
        calls += 1
        if calls > 1:
            return subtree_has_learner_progress(group_ids, criterion_ids)
        found = subtree_has_learner_progress(group_ids, criterion_ids)
        StudentCompetencyCriterionStatus.objects.create(
            user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
        )
        return found

    with patch.object(cbe_api, "_subtree_has_learner_progress", side_effect=graded_right_after_the_first_check):
        result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    assert result.cascaded_criteria_count == 1
    target.refresh_from_db()
    criterion.refresh_from_db()
    assert target.archived is True
    assert criterion.archived is True
    assert ObjectTag.objects.filter(id=object_tag.id).exists()


def test_status_on_an_ancestor_group_outside_the_subtree_raises_instead_of_archiving(
    user, *, tag: Tag, course_run: CourseRun, now: datetime,
) -> None:
    """
    A status that reaches an ancestor group after the cascade's own check makes the ancestor's delete
    fail. The target subtree has no progress, so nothing is archived: the error propagates and the
    rolled-back subtree and ancestor stay as they were.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=course_level, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    with patch.object(cbe_api, "_group_has_learner_progress", return_value=False):
        with pytest.raises(IntegrityError):
            delete_or_archive_competency_criteria_group(target.id, user)

    target.refresh_from_db()
    course_level.refresh_from_db()
    assert target.archived is False
    assert course_level.archived is False


def test_ancestor_cascade_failing_after_the_subtree_delete_rolls_it_back_and_archives_instead(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    The ancestor cascade raises IntegrityError after the target subtree and its orphaned ObjectTag are
    already deleted, and the second progress check then finds a status on the subtree. The savepoint
    around the delete rolls those deletions back, so the subtree is archived and the ObjectTag is kept.
    Without the savepoint the deletions would stand and the re-read of the target would find nothing.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    # The ancestor's own status makes its delete fail on the PROTECT foreign key; hiding it from the
    # cascade's check lets the cascade attempt that delete after the subtree's rows are gone.
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=course_level, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    calls = 0

    def status_arrives_before_the_second_check(group_ids: set[int], criterion_ids: list[int]) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            StudentCompetencyCriterionStatus.objects.create(
                user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
            )
        return subtree_has_learner_progress(group_ids, criterion_ids)

    with (
        patch.object(cbe_api, "_group_has_learner_progress", return_value=False),
        patch.object(cbe_api, "_subtree_has_learner_progress", side_effect=status_arrives_before_the_second_check),
    ):
        result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    assert calls == 2
    target.refresh_from_db()
    criterion.refresh_from_db()
    assert target.archived is True
    assert criterion.archived is True
    assert ObjectTag.objects.filter(id=object_tag.id).exists()


def test_integrity_error_unrelated_to_learner_progress_is_raised_instead_of_archiving(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """An IntegrityError with no learner status anywhere in the subtree propagates and leaves the subtree untouched."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    criterion = _make_criterion(target, object_tag, default_rule_profile)

    with patch.object(cbe_api, "_archive_or_delete_unused_object_tags", side_effect=IntegrityError):
        with pytest.raises(IntegrityError):
            delete_or_archive_competency_criteria_group(target.id, user)

    target.refresh_from_db()
    criterion.refresh_from_db()
    assert target.archived is False
    assert criterion.archived is False
    assert ObjectTag.objects.filter(id=object_tag.id).exists()


def test_archive_when_status_exists_only_on_the_target_group(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """A group-level status on the target alone, with no criterion status, archives the whole subtree."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion = _make_criterion(child, object_tag, default_rule_profile)
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=target, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    for node in (target, child, criterion):
        node.refresh_from_db()
        assert node.archived is True
    assert ObjectTag.objects.filter(id=object_tag.id).exists()


def test_archive_when_status_exists_only_on_a_descendant_group(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """A group-level status on a descendant alone, with no criterion status, archives the whole subtree."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=child, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    for node in (target, child, criterion):
        node.refresh_from_db()
        assert node.archived is True
    assert ObjectTag.objects.filter(id=object_tag.id).exists()


def test_object_tag_row_survives_a_group_archive_as_archived(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    Archiving a subtree whose only rule has a criterion status keeps the object_tag row, now archived
    and locked, and keeps the archived criterion that still points at it.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    object_tag_after_archive = ObjectTag.objects.get(pk=object_tag.pk)
    assert object_tag_after_archive.archived is True
    assert object_tag_after_archive.deletion_locked is True
    assert CompetencyCriterion.objects.filter(pk=criterion.pk, object_tag_id=object_tag.pk).exists()


def test_group_archive_with_group_level_progress_archives_every_rule_association(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    A leaf archived because of a group-level status, with no criterion status anywhere, archives and
    locks the association of each of its rules, so the assignments stop showing the tag.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    object_tag_a = _make_object_tag(competency_taxonomy, tag, "obj-a")
    object_tag_b = _make_object_tag(competency_taxonomy, tag, "obj-b")
    criterion_a = _make_criterion(leaf, object_tag_a, default_rule_profile)
    criterion_b = _make_criterion(leaf, object_tag_b, default_rule_profile)
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=leaf, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    result = delete_or_archive_competency_criteria_group(leaf.id, user)

    assert result.archived is True
    for object_tag in (object_tag_a, object_tag_b):
        object_tag_after_archive = ObjectTag.objects.get(pk=object_tag.pk)
        assert object_tag_after_archive.archived is True
        assert object_tag_after_archive.deletion_locked is True
        assert not list(get_object_tags(object_tag.object_id))
    for criterion in (criterion_a, criterion_b):
        criterion.refresh_from_db()
        assert criterion.archived is True


def test_group_archive_leaves_an_association_an_active_rule_outside_the_subtree_uses(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    An association an active rule in a sibling group still uses stays active when the group to remove is archived.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    group_to_remove = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    sibling_group_that_stays = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    object_tag_used_in_both_groups = _make_object_tag(competency_taxonomy, tag, "obj-shared")
    object_tag_used_only_in_removed_group = _make_object_tag(competency_taxonomy, tag, "obj-own")
    _make_criterion(group_to_remove, object_tag_used_in_both_groups, default_rule_profile)
    _make_criterion(group_to_remove, object_tag_used_only_in_removed_group, default_rule_profile)
    active_criterion_in_sibling_group = _make_criterion(
        sibling_group_that_stays, object_tag_used_in_both_groups, default_rule_profile
    )
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=group_to_remove, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    result = delete_or_archive_competency_criteria_group(group_to_remove.id, user)

    assert result.archived is True
    object_tag_used_in_both_groups_after_archive = ObjectTag.objects.get(pk=object_tag_used_in_both_groups.pk)
    assert object_tag_used_in_both_groups_after_archive.archived is False
    assert object_tag_used_in_both_groups_after_archive.deletion_locked is False
    assert ObjectTag.objects.get(pk=object_tag_used_only_in_removed_group.pk).archived is True
    active_criterion_in_sibling_group.refresh_from_db()
    assert active_criterion_in_sibling_group.archived is False


def test_group_hard_delete_that_falls_back_to_archive_archives_the_association(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    A hard delete that rolls back on a late status and falls through to the archive ends with the
    association archived.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    with _progress_check_misses_the_status_once():
        result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True


def test_mixed_subtree_archives_the_shared_association_and_every_rule(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    Two rules on one association, only one of them with progress, archive the whole subtree and the
    shared association.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    leaf_a = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    leaf_b = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion_a = _make_criterion(leaf_a, object_tag, default_rule_profile)
    criterion_b = _make_criterion(leaf_b, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion_b, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    assert ObjectTag.objects.get(pk=object_tag.pk).archived is True
    for criterion in (criterion_a, criterion_b):
        criterion.refresh_from_db()
        assert criterion.archived is True


# =================================================================================================
# The ancestor cascade, above the target
# =================================================================================================


def test_ancestor_cascade_collapses_the_chain_on_hard_delete(
    user, tag: Tag, course_run: CourseRun, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """
    Hard-deleting a subtree that was its course-level ancestor's only child collapses that
    ancestor and the root above it too, via _cascade_remove_from_group().
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    _make_criterion(target, object_tag, default_rule_profile)

    delete_or_archive_competency_criteria_group(target.id, user)

    assert not CompetencyCriteriaGroup.objects.filter(id=target.id).exists()
    assert not CompetencyCriteriaGroup.objects.filter(id=course_level.id).exists()
    assert not CompetencyCriteriaGroup.objects.filter(id=root.id).exists()


def test_ancestor_cascade_archives_the_chain_when_the_target_carries_status(
    user, *, tag: Tag, course_run: CourseRun, object_tag: ObjectTag,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """Archiving a subtree that was its ancestor's only live child archives that ancestor too, up to the root."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    delete_or_archive_competency_criteria_group(target.id, user)

    course_level.refresh_from_db()
    root.refresh_from_db()
    assert course_level.archived is True
    assert root.archived is True


def test_cascade_stops_at_an_ancestor_with_a_surviving_sibling_group(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """
    A sibling group under the same course-level ancestor, with its own live criterion, keeps that
    ancestor from being touched, even though the target's own subtree is fully removed.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    _make_criterion(target, object_tag, default_rule_profile)
    sibling = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    sibling_object_tag = _make_object_tag(competency_taxonomy, tag, "obj-sibling")
    sibling_criterion = _make_criterion(sibling, sibling_object_tag, default_rule_profile)

    delete_or_archive_competency_criteria_group(target.id, user)

    assert not CompetencyCriteriaGroup.objects.filter(id=target.id).exists()
    course_level.refresh_from_db()
    root.refresh_from_db()
    sibling.refresh_from_db()
    assert course_level.archived is False
    assert root.archived is False
    assert sibling.archived is False
    assert CompetencyCriterion.objects.filter(id=sibling_criterion.id).exists()


def test_archive_cascade_stops_at_an_ancestor_with_a_surviving_sibling_group(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    When the target subtree is archived because of learner progress, a live sibling group under the
    same parent keeps the parent and the root from being archived.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    criterion = _make_criterion(target, object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    sibling = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    sibling_object_tag = _make_object_tag(competency_taxonomy, tag, "obj-sibling")
    _make_criterion(sibling, sibling_object_tag, default_rule_profile)

    result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    for group in (target, course_level, root, sibling):
        group.refresh_from_db()
    assert target.archived is True
    assert course_level.archived is False
    assert root.archived is False
    assert sibling.archived is False


def test_archiving_one_group_leaves_a_sibling_group_with_its_own_status_untouched(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    Groups A and B sit under one course-level group. A holds one criterion with learner status and one
    without, and B holds one criterion with status. Deleting A archives A and both its criteria, and
    leaves B, its criterion, the course-level group, the root, and all three ObjectTags untouched.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    group_a = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    group_b = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    object_tags = [_make_object_tag(competency_taxonomy, tag, f"obj-{name}") for name in ("a1", "a2", "b1")]
    a_with_status = _make_criterion(group_a, object_tags[0], default_rule_profile)
    a_without_status = _make_criterion(group_a, object_tags[1], default_rule_profile)
    b_criterion = _make_criterion(group_b, object_tags[2], default_rule_profile)
    for graded in (a_with_status, b_criterion):
        StudentCompetencyCriterionStatus.objects.create(
            user=user, criterion=graded, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
        )

    result = delete_or_archive_competency_criteria_group(group_a.id, user)

    assert result.archived is True
    assert result.cascaded_group_count == 0
    assert result.cascaded_criteria_count == 2
    for archived_node in (group_a, a_with_status, a_without_status):
        archived_node.refresh_from_db()
        assert archived_node.archived is True
    for untouched_node in (group_b, b_criterion, course_level, root):
        untouched_node.refresh_from_db()
        assert untouched_node.archived is False
    assert ObjectTag.objects.filter(id__in=[object_tag.id for object_tag in object_tags]).count() == 3


def test_repeat_delete_on_a_child_archived_only_because_a_sibling_had_status_stays_archived(
    user, *, competency_taxonomy: CompetencyTaxonomy, tag: Tag, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile, now: datetime,
) -> None:
    """
    Child groups A (criterion with learner status) and B (criterion without) sit under one parent.
    Deleting the parent archives the whole subtree, so B and its criterion are archived without any
    status of their own. A later delete of B is a no-op that returns archived=True: B, its criterion, its
    ObjectTag, and the parent all remain, archived.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    parent = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    group_a = CompetencyCriteriaGroup.objects.create(tag=tag, parent=parent)
    group_b = CompetencyCriteriaGroup.objects.create(tag=tag, parent=parent)
    a_object_tag = _make_object_tag(competency_taxonomy, tag, "obj-a")
    b_object_tag = _make_object_tag(competency_taxonomy, tag, "obj-b")
    a_criterion = _make_criterion(group_a, a_object_tag, default_rule_profile)
    b_criterion = _make_criterion(group_b, b_object_tag, default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=a_criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    assert delete_or_archive_competency_criteria_group(parent.id, user).archived is True

    result = delete_or_archive_competency_criteria_group(group_b.id, user)

    assert result.id == group_b.id
    assert result.archived is True
    assert result.cascaded_group_count == 0
    assert result.cascaded_criteria_count == 1
    for node in (parent, group_b, b_criterion):
        node.refresh_from_db()
        assert node.archived is True
    assert ObjectTag.objects.filter(id=b_object_tag.id).exists()


# =================================================================================================
# Root-group rejection, permission-course resolution, and not-found
# =================================================================================================


def test_root_group_rejection_raises_before_any_write(
    user, tag: Tag, course_run: CourseRun, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """
    A root target_group is rejected with ValidationError before any write: the root, its child,
    and its criterion are all untouched afterward.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    criterion = _make_criterion(child, object_tag, default_rule_profile)

    with pytest.raises(ValidationError):
        delete_or_archive_competency_criteria_group(root.id, user)

    root.refresh_from_db()
    child.refresh_from_db()
    criterion.refresh_from_db()
    assert root.archived is False
    assert child.archived is False
    assert criterion.archived is False


def test_permission_course_rejects_a_root_group(tag: Tag) -> None:
    """A root group has no single course to check permission against, so it is rejected."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)

    with pytest.raises(ValidationError) as exc_info:
        _resolve_competency_criteria_group_course(root)

    assert "group_id" in exc_info.value.message_dict


def test_permission_course_is_the_targets_own_course_for_a_course_level_group(tag: Tag, course_run: CourseRun) -> None:
    """A course-level target group (its own course_id set) resolves to that course."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)

    assert _resolve_competency_criteria_group_course(course_level) == course_run


def test_permission_course_is_the_parents_course_for_a_non_course_level_target(tag: Tag, course_run: CourseRun) -> None:
    """A target group with no course_id of its own (one level under a course-level group) resolves to its parent's."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)

    assert _resolve_competency_criteria_group_course(leaf) == course_run


@pytest.mark.parametrize("depth", [2, 3])
def test_permission_course_is_the_nearest_course_level_ancestors_course_at_any_depth(
    tag: Tag, course_run: CourseRun, depth: int,
) -> None:
    """A target nested `depth` levels below its course-level group resolves to that group's course."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    group = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    for _ in range(depth):
        group = CompetencyCriteriaGroup.objects.create(tag=tag, parent=group)

    assert _resolve_competency_criteria_group_course(group) == course_run


def test_permission_course_rejects_a_group_with_no_course_level_group_in_its_lineage(tag: Tag) -> None:
    """A non-root group with no course anywhere above it is invalid data, rejected as a group_id error."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    middle = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=middle)

    with pytest.raises(ValidationError) as exc_info:
        _resolve_competency_criteria_group_course(target)

    assert "group_id" in exc_info.value.message_dict


def test_does_not_exist_for_an_unknown_group_id(user) -> None:
    """A group_id with no matching row raises CompetencyCriteriaGroup.DoesNotExist."""
    with pytest.raises(CompetencyCriteriaGroup.DoesNotExist):
        delete_or_archive_competency_criteria_group(999999999, user)


def test_a_user_without_permission_is_refused_and_nothing_changes(
    user, tag: Tag, course_run: CourseRun, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """A user who may not tag the course is refused, and the subtree, its criteria and ObjectTags survive."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    child = CompetencyCriteriaGroup.objects.create(tag=tag, parent=target)
    criterion = _make_criterion(child, object_tag, default_rule_profile)
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, lambda _user, _object_id: False)

    with pytest.raises(PermissionDenied):
        delete_or_archive_competency_criteria_group(target.id, user)

    for group in (root, target, child):
        group.refresh_from_db()
        assert group.archived is False
    criterion.refresh_from_db()
    assert criterion.archived is False
    assert ObjectTag.objects.filter(id=object_tag.id).exists()
