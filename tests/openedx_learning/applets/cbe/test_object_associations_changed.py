"""Tests that creating, archiving and deleting rules queue CONTENT_OBJECT_ASSOCIATIONS_CHANGED for their objects."""
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import rules
from django.core.exceptions import ValidationError
from rules.permissions import permissions as rule_permissions

from openedx_catalog.models import CourseRun
from openedx_learning.api import (
    associate_competency_criterion,
    create_competency_taxonomy,
    delete_or_archive_competency_criteria_group,
    delete_or_archive_competency_criterion,
)
from openedx_learning.applets.cbe import api as cbe_api
from openedx_learning.applets.cbe.api import _create_leaf_group
from openedx_learning.applets.cbe.api import _subtree_has_learner_progress as subtree_has_learner_progress
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    MasteryStatus,
    StudentCompetencyCriteriaGroupStatus,
    StudentCompetencyCriterionStatus,
)
from openedx_tagging.models import ObjectTag, Tag
from tests.openedx_tagging.utils import OBJECT_IDS_TASK_PATCH_TARGET, queued_object_id_chunks

from .utils import make_tag, usage_key

pytestmark = pytest.mark.django_db

CHANGE_OBJECTTAG_OBJECTID = "oel_tagging.change_objecttag_objectid"

CaptureOnCommit = Callable[..., AbstractContextManager[Any]]


@pytest.fixture(autouse=True)
def _allow_object_level_tagging() -> Iterator[None]:
    """Let any user tag any object; restore the real rule afterwards."""
    original = rule_permissions[CHANGE_OBJECTTAG_OBJECTID]
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, lambda _user, _object_id: True)
    yield
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, original)


@pytest.fixture(name="mock_delay")
def _mock_delay() -> Iterator[MagicMock]:
    """Patch the task that emits the events for a list of object ids, and yield its ``delay``."""
    with patch(OBJECT_IDS_TASK_PATCH_TARGET) as mock_delay:
        yield mock_delay


@pytest.fixture(name="capture")
def _capture(django_capture_on_commit_callbacks: CaptureOnCommit) -> CaptureOnCommit:
    """Return a context manager that runs the callbacks registered for commit when its block exits."""

    def capture() -> AbstractContextManager[Any]:
        return django_capture_on_commit_callbacks(execute=True)

    return capture


def _grade(user, criterion: CompetencyCriterion, now: datetime) -> None:
    """Give `criterion` a learner status, so deleting it archives it."""
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )


# =================================================================================================
# Archiving or deleting a rule
# =================================================================================================


@pytest.mark.parametrize("archived", [True, False], ids=["archive", "hard delete"])
def test_removing_the_last_rule_queues_its_object(
    *, user, tag: Tag, course_run: CourseRun, now: datetime, mock_delay: MagicMock, capture: CaptureOnCommit,
    archived: bool,
) -> None:
    """Archiving or hard-deleting the only rule on an association removes the tag from the object, so it is queued."""
    object_id = usage_key(course_run, "p1")
    criterion = associate_competency_criterion(tag_id=tag.id, object_id=object_id)
    if archived:
        _grade(user, criterion, now)
    mock_delay.reset_mock()

    with capture():
        result = delete_or_archive_competency_criterion(criterion.id, user)

    assert result.archived is archived
    assert queued_object_id_chunks(mock_delay) == [[object_id]]


@pytest.mark.parametrize("archived", [True, False], ids=["archive", "hard delete"])
def test_removing_one_of_two_rules_sharing_an_association_queues_nothing(
    *, user, tag: Tag, course_run: CourseRun, now: datetime, mock_delay: MagicMock, capture: CaptureOnCommit,
    archived: bool,
) -> None:
    """The other rule keeps the association active, so the object still shows the tag and nothing is queued."""
    object_id = usage_key(course_run, "p1")
    first = associate_competency_criterion(tag_id=tag.id, object_id=object_id)
    other_leaf = _create_leaf_group(tag, course_run)
    second = associate_competency_criterion(tag_id=tag.id, object_id=object_id, group_id=other_leaf.id)
    assert first.object_tag_id == second.object_tag_id
    if archived:
        _grade(user, first, now)
    mock_delay.reset_mock()

    with capture():
        result = delete_or_archive_competency_criterion(first.id, user)

    assert result.archived is archived
    assert ObjectTag.objects.get(pk=first.object_tag_id).archived is False
    mock_delay.assert_not_called()


def test_repeat_delete_of_an_archived_rule_queues_nothing(
    *, user, tag: Tag, course_run: CourseRun, now: datetime, mock_delay: MagicMock, capture: CaptureOnCommit,
) -> None:
    """The association is already archived, so the object already does not show the tag."""
    criterion = associate_competency_criterion(tag_id=tag.id, object_id=usage_key(course_run, "p1"))
    _grade(user, criterion, now)
    delete_or_archive_competency_criterion(criterion.id, user)
    mock_delay.reset_mock()

    with capture():
        result = delete_or_archive_competency_criterion(criterion.id, user)

    assert result.archived is True
    mock_delay.assert_not_called()


# =================================================================================================
# Archiving or deleting a group
# =================================================================================================


def _two_leaves_and_three_rules(
    tag: Tag, course_run: CourseRun,
) -> tuple[CompetencyCriteriaGroup, list[CompetencyCriterion], list[str]]:
    """
    Build a course-level group with two leaves and three rules on two objects, one object under both leaves.

    Returns the course-level group, the rules, and the two sorted object ids.
    """
    first_object = usage_key(course_run, "p1")
    second_object = usage_key(course_run, "p2")
    one = associate_competency_criterion(tag_id=tag.id, object_id=first_object)
    two = associate_competency_criterion(tag_id=tag.id, object_id=second_object)
    three = associate_competency_criterion(tag_id=tag.id, object_id=first_object, group_id=two.group_id)
    course_level = one.group.parent
    assert course_level is not None
    return course_level, [one, two, three], [first_object, second_object]


def test_archiving_a_group_queues_each_object_of_its_subtree_once_in_one_task(
    *, user, tag: Tag, course_run: CourseRun, now: datetime, mock_delay: MagicMock, capture: CaptureOnCommit,
) -> None:
    """Both objects lose the tag, and the object that two rules share is queued once."""
    course_level, criteria, object_ids = _two_leaves_and_three_rules(tag, course_run)
    _grade(user, criteria[1], now)
    mock_delay.reset_mock()

    with capture():
        result = delete_or_archive_competency_criteria_group(course_level.id, user)

    assert result.archived is True
    assert queued_object_id_chunks(mock_delay) == [object_ids]


def test_hard_delete_of_a_group_that_falls_back_to_archiving_queues_each_object_once(
    *, user, tag: Tag, course_run: CourseRun, now: datetime, mock_delay: MagicMock, capture: CaptureOnCommit,
) -> None:
    """
    The delete's savepoint archives or deletes the associations, then rolls back when the ancestor cascade fails.
    The archive then does it again, so the objects are queued once and not once per attempt.
    """
    root = CompetencyCriteriaGroup.objects.create(tag=tag)
    course_level = CompetencyCriteriaGroup.objects.create(tag=tag, course=course_run, parent=root)
    target = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level)
    object_ids = [usage_key(course_run, "p1"), usage_key(course_run, "p2")]
    criteria = [
        associate_competency_criterion(tag_id=tag.id, object_id=object_id, group_id=target.id)
        for object_id in object_ids
    ]
    # The ancestor's own status makes its delete fail on the PROTECT foreign key, after the subtree is deleted.
    StudentCompetencyCriteriaGroupStatus.objects.create(
        user=user, group=course_level, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    calls = 0

    def status_arrives_before_the_second_check(group_ids: set[int], criterion_ids: list[int]) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            _grade(user, criteria[0], now)
        return subtree_has_learner_progress(group_ids, criterion_ids)

    mock_delay.reset_mock()
    with (
        capture(),
        patch.object(cbe_api, "_group_has_learner_progress", return_value=False),
        patch.object(cbe_api, "_subtree_has_learner_progress", side_effect=status_arrives_before_the_second_check),
    ):
        result = delete_or_archive_competency_criteria_group(target.id, user)

    assert result.archived is True
    assert calls == 2
    assert queued_object_id_chunks(mock_delay) == [object_ids]


# =================================================================================================
# Creating a rule
# =================================================================================================


def test_creating_a_rule_queues_its_object(
    *, tag: Tag, course_run: CourseRun, mock_delay: MagicMock, capture: CaptureOnCommit,
) -> None:
    """The object now shows the tag, so it is queued."""
    object_id = usage_key(course_run, "p1")

    with capture():
        associate_competency_criterion(tag_id=tag.id, object_id=object_id)

    assert queued_object_id_chunks(mock_delay) == [[object_id]]


def test_creating_a_rule_that_revives_an_archived_association_queues_its_object(
    *, user, tag: Tag, course_run: CourseRun, now: datetime, mock_delay: MagicMock, capture: CaptureOnCommit,
) -> None:
    """The object shows the tag again, so it is queued."""
    object_id = usage_key(course_run, "p1")
    old = associate_competency_criterion(tag_id=tag.id, object_id=object_id)
    other_leaf = _create_leaf_group(tag, course_run)
    _grade(user, old, now)
    delete_or_archive_competency_criterion(old.id, user)
    assert ObjectTag.objects.get(pk=old.object_tag_id).archived is True
    mock_delay.reset_mock()

    with capture():
        new = associate_competency_criterion(tag_id=tag.id, object_id=object_id, group_id=other_leaf.id)

    assert new.object_tag_id == old.object_tag_id
    assert ObjectTag.objects.get(pk=old.object_tag_id).archived is False
    assert queued_object_id_chunks(mock_delay) == [[object_id]]


def test_a_create_rejected_with_validation_error_queues_nothing(
    *, course_run: CourseRun, mock_delay: MagicMock, capture: CaptureOnCommit,
) -> None:
    """The object already has an active tag in a one-tag taxonomy, so nothing is created and nothing is queued."""
    taxonomy = create_competency_taxonomy(name="Single", allow_multiple=False, export_id="single-v1")
    first = make_tag(taxonomy, "T1")
    second = make_tag(taxonomy, "T2")
    object_id = usage_key(course_run, "p1")
    associate_competency_criterion(tag_id=first.id, object_id=object_id)
    mock_delay.reset_mock()

    with capture(), pytest.raises(ValidationError, match="object_id"):
        associate_competency_criterion(tag_id=second.id, object_id=object_id)

    mock_delay.assert_not_called()
