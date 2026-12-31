"""Tests for the receivers that clean up criteria groups when a criterion is deleted with its ObjectTag."""
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.db import OperationalError, transaction
from django.db.models import ProtectedError
from simple_history.models import HistoricalRecords

from openedx_catalog.models import CourseRun
from openedx_learning.api import (
    GradedObjectScore,
    delete_or_archive_competency_criteria_group,
    delete_or_archive_competency_criterion,
    record_graded_object_statuses,
    roll_up_competency_statuses,
)
from openedx_learning.applets.cbe import signal_handlers
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    LogicOperator,
    MasteryStatus,
    StudentCompetencyCriterionStatus,
    StudentCompetencyStatus,
)
from openedx_tagging.api import delete_object_tags, lock_object_tags_for_deletion, tag_object
from openedx_tagging.models import ObjectTag, Tag

from .utils import make_criterion, make_object_tag

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("allow_object_level_tagging")]

# The conftest `object_tag` fixture tags Fall2026 block p1, which is where the tests below start their deletes.
OTHER_OBJECT_ID = "block-v1:Org1+Python100+Fall2026+problem+p2"
THIRD_OBJECT_ID = "block-v1:Org1+Python100+Fall2026+problem+p3"
SPRING_OBJECT_ID = "block-v1:Org1+Python100+Spring2027+problem+p1"

CaptureOnCommit = Callable[..., AbstractContextManager[Any]]


@pytest.fixture(name="run_on_commit_callbacks_on_exit")
def _run_on_commit_callbacks_on_exit(django_capture_on_commit_callbacks: CaptureOnCommit) -> CaptureOnCommit:
    """Return a context manager that runs the callbacks registered for commit when its block exits."""

    def run_on_commit_callbacks_on_exit() -> AbstractContextManager[Any]:
        return django_capture_on_commit_callbacks(execute=True)

    return run_on_commit_callbacks_on_exit


def _create_root_course_level_and_leaf_groups(
    tag: Tag, course_run: CourseRun
) -> tuple[CompetencyCriteriaGroup, CompetencyCriteriaGroup, CompetencyCriteriaGroup]:
    """Return (root, course_level, leaf) for `tag` scoped to `course_run`."""
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=course_run)
    leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    return root, course_level, leaf


def _second_run(course_run: CourseRun) -> CourseRun:
    """Create the Spring2027 run of the same catalog course."""
    return CourseRun.objects.create(catalog_course=course_run.catalog_course, run_code="Spring2027")


def _archived(group: CompetencyCriteriaGroup) -> bool:
    """Return the group's archived flag as stored."""
    return CompetencyCriteriaGroup.objects.get(pk=group.pk).archived


def _newest_history_row(group: CompetencyCriteriaGroup):
    """Return the newest historical row of `group`, which may no longer exist."""
    historical = apps.get_model("openedx_learning", "HistoricalCompetencyCriteriaGroup")
    return historical.objects.filter(id=group.pk).order_by("-history_date", "-history_id").first()


def test_tag_object_removal_removes_the_whole_empty_lineage(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """An ObjectTag removed through tag_object() takes its criterion and every group it leaves empty."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    # tag_object() deletes through a queryset, so the origin is a QuerySet[ObjectTag].
    with run_on_commit_callbacks_on_exit():
        tag_object(object_tag.object_id, competency_taxonomy, [])

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).exists()


def test_a_sibling_leaf_with_a_criterion_keeps_the_course_level_group_and_the_root(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A sibling leaf that still holds a criterion keeps the course-level group and the root in place."""
    # root > Fall course level > [leaf_a (rule on block p1), leaf_b (rule on block p2)]
    root, course_level, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    leaf_b = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    object_tag_of_leaf_b = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf_b, object_tag=object_tag_of_leaf_b, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(pk=leaf_a.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf_b.pk]).count() == 3


def test_queryset_origin_removes_both_leaves_the_course_level_group_and_the_root(
    *, tag, course_run, object_tag, default_rule_profile, run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """One ObjectTag with criteria in two leaves empties both leaves, the course-level group and the root."""
    # root > Fall course level > [leaf_1 (rule on block p1), leaf_2 (rule on block p1)]
    root, course_level, leaf_1 = _create_root_course_level_and_leaf_groups(tag, course_run)
    leaf_2 = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    make_criterion(group=leaf_1, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=leaf_2, object_tag=object_tag, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)  # a QuerySet[ObjectTag] origin

    group_ids = [root.pk, course_level.pk, leaf_1.pk, leaf_2.pk]
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=group_ids).exists()


def test_two_rules_in_one_leaf_deleted_together_remove_the_lineage_without_a_warning(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """The second criterion's receiver finds the lineage already gone and has nothing to do."""
    # root > Fall course level > leaf (rule on block p1, rule on block p2)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    object_tag_on_block_p2 = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=leaf, object_tag=object_tag_on_block_p2, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        ObjectTag.objects.filter(pk__in=[object_tag.pk, object_tag_on_block_p2.pk]).delete()

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).exists()
    assert not caplog.records


def test_two_competencies_on_one_subsection_clean_up_independently(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """Deleting a subsection's tags removes the lineage that is now empty and keeps the one still in use."""
    # competency A: root_a > Fall course level > leaf_a (rule on block p1)
    # competency B: root_b > Fall course level > leaf_b (rule on block p1, rule on block p2)
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Revising Poetry")
    root_a, course_a, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    root_b, course_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    object_tag_b_on_block_p1 = make_object_tag(competency_taxonomy, tag_b, object_tag.object_id)
    object_tag_on_block_p2 = make_object_tag(competency_taxonomy, tag_b, OTHER_OBJECT_ID)
    make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=leaf_b, object_tag=object_tag_b_on_block_p1, rule_profile=default_rule_profile)
    make_criterion(group=leaf_b, object_tag=object_tag_on_block_p2, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root_a.pk, course_a.pk, leaf_a.pk]).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root_b.pk, course_b.pk, leaf_b.pk]).count() == 3


def test_deleting_a_locked_object_tag_archives_it_and_leaves_criteria_and_groups_alone(
    *, tag, course_run, object_tag, default_rule_profile, run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A locked ObjectTag is archived by the delete, so no criterion is cascaded away and no group is touched."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    object_tag_after_delete = ObjectTag.objects.get(pk=object_tag.pk)
    assert object_tag_after_delete.archived is True
    assert CompetencyCriterion.objects.filter(
        pk=criterion.pk, object_tag=object_tag_after_delete, archived=False
    ).exists()
    assert _archived(root) is False
    assert _archived(course_level) is False
    assert _archived(leaf) is False


def _delete_criterion_through_the_api(criterion, user):
    """Delete the criterion the way the authoring API does, which walks the groups itself."""
    delete_or_archive_competency_criterion(criterion.id, user)


def _delete_group_through_the_api(criterion, user):
    """Delete the criterion's leaf group the way the authoring API does, which walks the groups itself."""
    delete_or_archive_competency_criteria_group(criterion.group_id, user)


def _delete_tag(criterion, _user):
    """Delete the competency Tag, which cascades to its groups and criteria."""
    criterion.group.tag.delete()


def _delete_taxonomy(criterion, _user):
    """Delete the taxonomy, which cascades to its tags and criteria groups and nulls the object tags' taxonomy."""
    criterion.object_tag.taxonomy.delete()


@pytest.mark.parametrize(
    "make_delete",
    [
        _delete_criterion_through_the_api,
        _delete_group_through_the_api,
        _delete_tag,
        _delete_taxonomy,
    ],
)
def test_other_origins_never_run_the_group_walk(
    make_delete: Callable,
    *, user, tag, course_run, object_tag, default_rule_profile, monkeypatch,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A criterion that goes away for any reason but its ObjectTag's deletion never makes the receiver walk."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    group_walk_calls: list[tuple] = []

    def _record_group_walk_call(*args, **_kwargs):
        group_walk_calls.append(args)

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _record_group_walk_call)

    with run_on_commit_callbacks_on_exit():
        make_delete(criterion, user)

    assert not group_walk_calls
    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk]).exists()


def test_a_leaf_that_also_holds_an_archived_criterion_is_archived_not_removed(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A leaf still holding an archived criterion is archived; a live sibling leaf keeps the ancestors unchanged."""
    # root > Fall course level > [leaf (rule on block p1, archived rule on block p2), other_leaf (rule on block p3)]
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    other_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    object_tag_of_archived_criterion = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    CompetencyCriterion.objects.create(
        group=leaf, object_tag=object_tag_of_archived_criterion, rule_profile=default_rule_profile, archived=True,
    )
    object_tag_of_live_criterion = make_object_tag(competency_taxonomy, tag, THIRD_OBJECT_ID)
    make_criterion(group=other_leaf, object_tag=object_tag_of_live_criterion, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert _archived(leaf) is True
    assert _archived(course_level) is False
    assert _archived(root) is False
    assert _archived(other_leaf) is False


def test_a_course_level_group_left_with_only_archived_leaves_is_archived_too(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A course-level group whose remaining leaves are all archived is archived; another course keeps the root."""
    # root > [Fall course level > [leaf_losing_its_only_rule (rule on block p1),
    #                             archived_leaf (archived rule on block p2)],
    #         Spring course level > spring_leaf (rule on Spring block p1)]
    root, course_level, leaf_losing_its_only_rule = _create_root_course_level_and_leaf_groups(tag, course_run)
    archived_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level, archived=True)
    make_criterion(group=leaf_losing_its_only_rule, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.create(
        group=archived_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=_second_run(course_run))
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    make_criterion(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
    )

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert not CompetencyCriteriaGroup.objects.filter(pk=leaf_losing_its_only_rule.pk).exists()
    assert _archived(course_level) is True
    assert _archived(root) is False
    assert _archived(spring_level) is False
    assert _archived(spring_leaf) is False


def test_archiving_the_last_live_leaf_archives_every_ancestor_up_to_the_root(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """With only an archived rule left in the leaf, the leaf, the course-level group and the root are archived."""
    # root > Fall course level > leaf (rule on block p1, archived rule on block p2)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.create(
        group=leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert _archived(leaf) is True
    assert _archived(course_level) is True
    assert _archived(root) is True


def test_the_cleanup_leaves_a_history_row_for_each_group_it_removes_or_archives(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """The history tables show the group the cleanup deleted and the group it archived."""
    # root > Fall course level > [leaf_losing_its_only_rule (rule on block p1),
    #                            archived_leaf (archived rule on block p2)]
    _, course_level, leaf_losing_its_only_rule = _create_root_course_level_and_leaf_groups(tag, course_run)
    archived_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level, archived=True)
    make_criterion(group=leaf_losing_its_only_rule, object_tag=object_tag, rule_profile=default_rule_profile)
    CompetencyCriterion.objects.create(
        group=archived_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert _newest_history_row(leaf_losing_its_only_rule).history_type == "-"
    newest_row_of_course_level = _newest_history_row(course_level)
    assert newest_row_of_course_level.history_type == "~"
    assert newest_row_of_course_level.archived is True


def test_the_history_of_removed_groups_names_the_user_of_the_request_that_deleted_the_object_tag(
    *, user, tag, course_run, object_tag, default_rule_profile, run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """With a request in django-simple-history's context, as its middleware sets it, the groups' rows name its user."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    HistoricalRecords.context.request = SimpleNamespace(user=user)
    try:
        with run_on_commit_callbacks_on_exit():
            delete_object_tags(object_tag.object_id)
    finally:
        del HistoricalRecords.context.request

    for group in (leaf, course_level, root):
        newest_row = _newest_history_row(group)
        assert newest_row.history_type == "-"
        assert newest_row.history_user == user


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("migration_seed_rows")
def test_a_learner_demonstrates_the_competency_by_the_remaining_rule_once_the_other_rule_is_removed(
    *, user, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
) -> None:
    """The emptied leaf no longer blocks the course-level AND group, so full marks on the other rule suffice."""
    # root > Fall course level (AND) > [leaf_s (rule on block p1), leaf_t (rule on block p2)]
    _, course_level, leaf_s = _create_root_course_level_and_leaf_groups(tag, course_run)
    course_level.logic_operator = LogicOperator.AND
    course_level.save(update_fields=["logic_operator"])
    leaf_t = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    object_tag_s = object_tag
    object_tag_t = make_object_tag(competency_taxonomy, tag, OTHER_OBJECT_ID)
    make_criterion(group=leaf_s, object_tag=object_tag_s, rule_profile=default_rule_profile)
    make_criterion(group=leaf_t, object_tag=object_tag_t, rule_profile=default_rule_profile)

    delete_object_tags(object_tag_s.object_id)
    with transaction.atomic():
        record_graded_object_statuses(
            user_id=user.id, scores=[GradedObjectScore(object_id=object_tag_t.object_id, fraction=Decimal("1"))],
        )
    roll_up_competency_statuses(user_id=user.id, object_ids=[object_tag_t.object_id])

    assert not CompetencyCriteriaGroup.objects.filter(pk=leaf_s.pk).exists()
    competency_status = StudentCompetencyStatus.objects.get(user=user, tag=tag)
    assert competency_status.status_id == MasteryStatus.DEMONSTRATED


@pytest.mark.parametrize("delete_course_run", [False, True], ids=["object_tag", "course_run"])
def test_the_cleanup_waits_for_the_delete_to_commit(
    delete_course_run: bool, *, tag, course_run, object_tag, default_rule_profile, django_capture_on_commit_callbacks,
) -> None:
    """Until the delete commits, everything its cleanup removes is still there."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    group_ids = [root.pk, course_level.pk, leaf.pk]

    with django_capture_on_commit_callbacks() as callbacks:
        if delete_course_run:
            course_run.delete()
        else:
            delete_object_tags(object_tag.object_id)

    # The course delete's own cascade takes the course-level group and the leaf, and no ObjectTag.
    leftover_ids = [root.pk] if delete_course_run else group_ids
    assert CompetencyCriteriaGroup.objects.filter(pk__in=leftover_ids).count() == len(leftover_ids)
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists() is delete_course_run

    for callback in callbacks:
        callback()

    assert not CompetencyCriteriaGroup.objects.filter(pk__in=group_ids).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()


@pytest.mark.parametrize(
    "error", [RuntimeError("boom"), OperationalError("Deadlock found")], ids=["error", "database_error"],
)
def test_a_group_cleanup_failure_leaves_the_groups_warns_and_lets_the_delete_finish(
    error: Exception, *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A failure inside the walk keeps every group, logs one warning with the traceback, and the delete completes."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _fail_group_cleanup(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _fail_group_cleanup)

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).count() == 3
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Group cleanup failed after CompetencyCriterion {criterion.pk} deleted with ObjectTag {object_tag.pk}; "
        f"CompetencyCriteriaGroup left in place: {leaf.pk}"
    )
    assert record.exc_info is not None


def test_a_failure_after_removing_the_leaf_rolls_the_removal_back(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A failure after the leaf was deleted undoes that deletion, so the leaf stays in place, empty."""
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    def _remove_the_leaf_then_fail(group, _user):
        CompetencyCriteriaGroup.objects.filter(pk=group.pk).delete()
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _remove_the_leaf_then_fail)

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(object_tag.object_id)

    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).count() == 3
    assert not CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING


@pytest.mark.parametrize(
    "delete",
    [
        lambda run: run.delete(),
        lambda run: CourseRun.objects.filter(pk=run.pk).delete(),
    ],
    ids=["instance", "queryset"],
)
def test_deleting_the_only_course_under_a_root_removes_the_root_and_its_object_tags(
    delete: Callable, *, tag, course_run, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """The root left with no course below it is removed, and so is the ObjectTag no criterion uses any more."""
    # root > Fall course level > leaf (rule on block p1)
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        delete(course_run)

    assert not CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()


def test_the_root_survives_when_another_course_still_has_groups(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A second course's groups under the same root keep the root in place and unarchived."""
    # root > [Fall course level > leaf (rule on block p1), Spring course level > spring_leaf (rule on Spring block p1)]
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=_second_run(course_run))
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    make_criterion(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
    )

    with run_on_commit_callbacks_on_exit():
        course_run.delete()

    assert CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert _archived(root) is False


def test_the_root_is_archived_when_only_another_courses_archived_groups_remain(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """Deleting this course archives the root, and removes the ObjectTag no criterion uses any more."""
    # root > [Fall course level > leaf (rule on block p1),
    #         Spring course level (archived) > spring_leaf (archived) > archived rule on Spring block p1]
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    spring_level = CompetencyCriteriaGroup.objects.create(
        tag=tag, parent=root, course=_second_run(course_run), archived=True,
    )
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level, archived=True)
    CompetencyCriterion.objects.create(
        group=spring_leaf,
        object_tag=make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID),
        rule_profile=default_rule_profile,
        archived=True,
    )

    with run_on_commit_callbacks_on_exit():
        course_run.delete()

    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, spring_level.pk, spring_leaf.pk]).count() == 3
    assert _archived(root) is True


def test_an_already_locked_object_tag_nothing_uses_is_archived_by_a_course_deletion(
    *, tag, course_run, object_tag, default_rule_profile, run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A locked ObjectTag that no criterion uses after the course is gone is archived, not deleted."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    with run_on_commit_callbacks_on_exit():
        course_run.delete()

    object_tag_after_delete = ObjectTag.objects.get(pk=object_tag.pk)
    assert object_tag_after_delete.archived is True
    assert object_tag_after_delete.deletion_locked is True


def test_one_delete_archives_a_locked_object_tag_and_removes_an_unlocked_one_with_its_groups(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A single delete archives the locked ObjectTag, and cleans up after the unlocked one."""
    # competency A: root_a > Fall course level > leaf_a (rule on block p1, on the locked ObjectTag)
    # competency B: root_b > Fall course level > leaf_b (rule on block p1, on the unlocked ObjectTag)
    shared_object_id = object_tag.object_id
    tag_b = Tag.objects.create(taxonomy=competency_taxonomy, value="Revising Poetry")
    _, _, leaf_a = _create_root_course_level_and_leaf_groups(tag, course_run)
    root_b, course_b, leaf_b = _create_root_course_level_and_leaf_groups(tag_b, course_run)
    object_tag_b = make_object_tag(competency_taxonomy, tag_b, shared_object_id)
    make_criterion(group=leaf_a, object_tag=object_tag, rule_profile=default_rule_profile)
    criterion_b = make_criterion(group=leaf_b, object_tag=object_tag_b, rule_profile=default_rule_profile)
    lock_object_tags_for_deletion([object_tag.pk])

    with run_on_commit_callbacks_on_exit():
        delete_object_tags(shared_object_id)

    object_tag_after_delete = ObjectTag.objects.get(pk=object_tag.pk)
    assert object_tag_after_delete.archived is True
    assert not ObjectTag.objects.filter(pk=object_tag_b.pk).exists()
    assert not CompetencyCriterion.objects.filter(pk=criterion_b.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[root_b.pk, course_b.pk, leaf_b.pk]).exists()


def test_a_course_with_learner_status_cannot_be_deleted(
    *, user, now, tag, course_run, object_tag, default_rule_profile, run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """Learner status on a criterion blocks the course deletion, and nothing is cleaned up."""
    # root > Fall course level > leaf (rule on block p1, with a learner status)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    criterion = make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )

    with pytest.raises(ProtectedError), run_on_commit_callbacks_on_exit():
        course_run.delete()

    assert CourseRun.objects.filter(pk=course_run.pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk__in=[root.pk, course_level.pk, leaf.pk]).count() == 3
    assert CompetencyCriterion.objects.filter(pk=criterion.pk).exists()
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists()


def test_two_runs_sharing_a_root_deleted_in_one_queryset_remove_the_root_once(
    *, tag, course_run, competency_taxonomy, object_tag, default_rule_profile,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """The second course-level group finds the root already gone, and still cleans up its object tags."""
    # root > [Fall course level > leaf (rule on block p1), Spring course level > spring_leaf (rule on Spring block p1)]
    spring_run = _second_run(course_run)
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    spring_level = CompetencyCriteriaGroup.objects.create(tag=tag, parent=root, course=spring_run)
    spring_leaf = CompetencyCriteriaGroup.objects.create(tag=tag, parent=spring_level)
    spring_object_tag = make_object_tag(competency_taxonomy, tag, SPRING_OBJECT_ID)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    make_criterion(group=spring_leaf, object_tag=spring_object_tag, rule_profile=default_rule_profile)

    with run_on_commit_callbacks_on_exit():
        CourseRun.objects.filter(pk__in=[course_run.pk, spring_run.pk]).delete()

    assert not CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert not ObjectTag.objects.filter(pk__in=[object_tag.pk, spring_object_tag.pk]).exists()


def _delete_the_object_tags_then_the_course_run(
    course_run: CourseRun, object_id: str, commit: CaptureOnCommit,
) -> None:
    """Delete the object's ObjectTags, then the course run, committing after each."""
    with commit():
        delete_object_tags(object_id)
    with commit():
        course_run.delete()


def _delete_the_course_run_then_the_object_tags(
    course_run: CourseRun, object_id: str, commit: CaptureOnCommit,
) -> None:
    """Delete the course run, then the object's ObjectTags, of which none is left, committing after each."""
    with commit():
        course_run.delete()
    with commit():
        delete_object_tags(object_id)


@pytest.mark.parametrize(
    "delete_both",
    [_delete_the_object_tags_then_the_course_run, _delete_the_course_run_then_the_object_tags],
    ids=["object_tag_first", "course_run_first"],
)
def test_deleting_the_object_tag_and_the_course_run_in_either_order_leaves_no_group_and_no_object_tag(
    delete_both: Callable, *, tag, course_run, object_tag, default_rule_profile, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """Whichever delete comes first, the second finds nothing left to clean up, and nothing warns."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)

    delete_both(course_run, object_tag.object_id, run_on_commit_callbacks_on_exit)

    assert not CompetencyCriteriaGroup.objects.filter(tag=tag).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()
    assert not caplog.records


@pytest.mark.parametrize(
    "error", [RuntimeError("boom"), OperationalError("Deadlock found")], ids=["error", "database_error"],
)
def test_a_failed_object_tag_cleanup_warns_keeps_the_object_tags_and_lets_the_delete_finish(
    error: Exception, *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """The object tag cleanup failing never undoes the course deletion or the root removal."""
    # root > Fall course level > leaf (rule on block p1)
    root, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    course_run_pk = course_run.pk

    def _fail_object_tag_cleanup(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(signal_handlers, "_archive_or_delete_unused_object_tags", _fail_object_tag_cleanup)

    with run_on_commit_callbacks_on_exit():
        course_run.delete()

    assert not CourseRun.objects.filter(pk=course_run_pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith(f"; ObjectTags left in place: [{object_tag.pk}]")
    assert record.exc_info is not None


def test_a_failure_after_deleting_the_object_tags_rolls_that_deletion_back(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """A failure after the ObjectTag was deleted undoes that deletion, while the course is still deleted."""
    # root > Fall course level > leaf (rule on block p1)
    _, _, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    course_run_pk = course_run.pk

    def _delete_the_object_tags_then_fail(object_tag_ids):
        ObjectTag.objects.filter(pk__in=object_tag_ids).delete()
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_archive_or_delete_unused_object_tags", _delete_the_object_tags_then_fail)

    with run_on_commit_callbacks_on_exit():
        course_run.delete()

    assert not CourseRun.objects.filter(pk=course_run_pk).exists()
    assert ObjectTag.objects.filter(pk=object_tag.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING


def test_a_failed_group_cleanup_on_a_course_run_delete_warns_and_lets_the_delete_finish(
    *, tag, course_run, object_tag, default_rule_profile, monkeypatch, caplog,
    run_on_commit_callbacks_on_exit: CaptureOnCommit,
) -> None:
    """
    A failing walk keeps the root, and the object tag cleanup still runs.

    The course-level group and the leaf are gone because the course delete's own cascade removes them.
    """
    # root > Fall course level > leaf (rule on block p1)
    root, course_level, leaf = _create_root_course_level_and_leaf_groups(tag, course_run)
    make_criterion(group=leaf, object_tag=object_tag, rule_profile=default_rule_profile)
    course_run_pk = course_run.pk

    def _fail_group_cleanup(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(signal_handlers, "_cascade_remove_from_group", _fail_group_cleanup)

    with run_on_commit_callbacks_on_exit():
        course_run.delete()

    assert not CourseRun.objects.filter(pk=course_run_pk).exists()
    assert CompetencyCriteriaGroup.objects.filter(pk=root.pk).exists()
    assert not CompetencyCriteriaGroup.objects.filter(pk__in=[course_level.pk, leaf.pk]).exists()
    assert not ObjectTag.objects.filter(pk=object_tag.pk).exists()
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        f"Group cleanup failed after CompetencyCriteriaGroup {course_level.pk} deleted with CourseRun "
        f"{course_run_pk}; CompetencyCriteriaGroup left in place: {root.pk}"
    )
    assert record.exc_info is not None
