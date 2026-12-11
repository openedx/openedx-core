"""
Tests that a learner's competency status still resolves after its tag, or its taxonomy, is deleted.

These live here rather than in ``tests/openedx_tagging`` because they need a StudentCompetencyStatus, and the
tagging package's tests shouldn't depend on this one.
"""
from datetime import datetime
from decimal import Decimal

import pytest
from django.db.models import ProtectedError

from openedx_learning.api import GradedObjectScore, record_graded_object_statuses
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    MasteryStatus,
    StudentCompetencyStatus,
)
from openedx_tagging import api as tagging_api
from openedx_tagging.models import ObjectTag, Tag, Taxonomy
from tests.openedx_tagging.utils import concurrent_write

from .utils import make_criterion, make_tag

pytestmark = pytest.mark.django_db


def _tag_object(tag: Tag, object_id: str, lock_for_deletion: bool = False) -> ObjectTag:
    """Tag `object_id` with `tag`, and lock that association against deletion if `lock_for_deletion`."""
    object_tag = ObjectTag.objects.create(object_id=object_id, taxonomy=tag.taxonomy, tag=tag)
    if lock_for_deletion:
        tagging_api.lock_object_tags_for_deletion([object_tag.pk])
    return object_tag


@pytest.fixture(name="learner_status")
def _learner_status(user, tag: Tag, object_tag: ObjectTag, now: datetime) -> StudentCompetencyStatus:
    """A learner's status for `tag`, with the association it was evaluated through locked against deletion."""
    tagging_api.lock_object_tags_for_deletion([object_tag.pk])
    return StudentCompetencyStatus.objects.create(
        user=user, tag=tag, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )


def test_status_resolves_through_archived_tag(
    learner_status: StudentCompetencyStatus, competency_taxonomy: CompetencyTaxonomy, tag: Tag,
) -> None:
    """
    Deleting a tag that learner mastery depends on archives it, and the status still resolves through it.
    """
    tagging_api.delete_tags_from_taxonomy(competency_taxonomy, [tag.value], with_subtags=False)

    resolved = StudentCompetencyStatus.objects.get(pk=learner_status.pk).tag
    assert resolved.pk == tag.pk
    assert resolved.archived is True


def test_status_resolves_through_archived_taxonomy(
    learner_status: StudentCompetencyStatus, competency_taxonomy: CompetencyTaxonomy, tag: Tag,
) -> None:
    """
    Deleting a taxonomy that learner mastery depends on archives it, and the status still resolves through it.
    """
    tagging_api.delete_taxonomy(competency_taxonomy)

    resolved = StudentCompetencyStatus.objects.get(pk=learner_status.pk).tag
    assert resolved.pk == tag.pk
    assert resolved.archived is False
    assert resolved.taxonomy is not None
    assert resolved.taxonomy.archived is True


@pytest.mark.usefixtures("criterion")
@pytest.mark.parametrize("deleted_model", [Tag, Taxonomy])
def test_grade_recorded_during_the_delete_archives_on_the_next_attempt(
    deleted_model: type[Tag] | type[Taxonomy], user, tag: Tag, object_tag: ObjectTag,
    competency_taxonomy: CompetencyTaxonomy,
) -> None:
    def record_grade() -> None:
        record_graded_object_statuses(
            user_id=user.id, scores=[GradedObjectScore(object_id=object_tag.object_id, fraction=Decimal("0.9"))],
        )

    # Attempt 1 reads no deletion-locked association, and its delete is refused because of the status row the
    # grade wrote meanwhile. Attempt 2 finds the deletion-locked association and archives.
    with concurrent_write(deleted_model, record_grade):
        if deleted_model is Tag:
            tagging_api.delete_tags_from_taxonomy(competency_taxonomy, [tag.value], with_subtags=False)
        else:
            tagging_api.delete_taxonomy(competency_taxonomy)

    archived = Tag.objects.get(pk=tag.pk) if deleted_model is Tag else Taxonomy.objects.get(pk=competency_taxonomy.pk)
    assert archived.archived is True


def test_grade_recorded_during_a_delete_that_also_archives_is_archived_on_the_next_attempt(
    user, tag: Tag, competency_taxonomy: CompetencyTaxonomy, default_rule_profile: CompetencyRuleProfile,
) -> None:
    """
    An attempt that has already archived some tags when the grade gets in its way is rolled back and made again.
    """
    locked_sub_tag = make_tag(competency_taxonomy, "Sonnets", parent=tag)
    _tag_object(locked_sub_tag, "block-v1:Org1+Python100+Fall2026+problem+sonnets", lock_for_deletion=True)
    graded_sub_tag = make_tag(competency_taxonomy, "Haiku", parent=tag)
    graded_object_tag = _tag_object(graded_sub_tag, "block-v1:Org1+Python100+Fall2026+problem+haiku")
    make_criterion(
        group=CompetencyCriteriaGroup.objects.create(tag=graded_sub_tag),
        object_tag=graded_object_tag,
        rule_profile=default_rule_profile,
    )

    def record_grade() -> None:
        record_graded_object_statuses(
            user_id=user.id,
            scores=[GradedObjectScore(object_id=graded_object_tag.object_id, fraction=Decimal("0.9"))],
        )

    # Attempt 1 archives the parent and "Sonnets", and its delete of "Haiku" is refused because of the status row
    # the grade wrote meanwhile. Attempt 2 finds both deletion-locked associations and archives all three tags.
    with concurrent_write(Tag, record_grade):
        tagging_api.delete_tags_from_taxonomy(competency_taxonomy, [tag.value], with_subtags=True)

    archived = Tag.objects.filter(taxonomy=competency_taxonomy, archived=True).values_list("value", flat=True)
    assert set(archived) == {tag.value, "Sonnets", "Haiku"}


def test_tag_that_stays_protected_rolls_back_the_archive_of_another_tag_in_the_request(
    user, tag: Tag, competency_taxonomy: CompetencyTaxonomy, now: datetime,
) -> None:
    """
    A learner status with no deletion-locked association keeps protecting its tag on every attempt. The error is
    raised as it is, and the tag that the same request would have archived is left unarchived.
    """
    StudentCompetencyStatus.objects.create(
        user=user, tag=tag, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    locked_tag = make_tag(competency_taxonomy, "Sonnets")
    _tag_object(locked_tag, "block-v1:Org1+Python100+Fall2026+problem+sonnets", lock_for_deletion=True)

    with pytest.raises(ProtectedError):
        tagging_api.delete_tags_from_taxonomy(competency_taxonomy, [tag.value, "Sonnets"], with_subtags=False)

    assert not Tag.objects.filter(taxonomy=competency_taxonomy, archived=True).exists()
    assert Tag.objects.filter(pk=tag.pk).exists()
