"""
Receivers that clean up criteria groups after a cascading delete removes the criteria or child groups under them.

Two deletes that happen outside the CBE API can leave a group with nothing under it:

- Deleting an unlocked ``ObjectTag``, which is what happens when Studio deletes a subsection or
  ``tag_object()`` removes a tag, cascades to the criteria on it.
- Deleting a ``CourseRun`` cascades to its course-level groups.

The receivers walk up from the emptied group and delete or archive each group the same way
``delete_or_archive_competency_criterion()`` does. That cleanup runs after the delete commits, in a transaction
of its own, so if it fails, the failure is logged and the delete stands.

Nothing here runs in two cases:

- A locked ``ObjectTag`` is archived instead of deleted, so no criterion is deleted.
- A criterion deleted for any other reason is handled by whoever deleted it.
"""
import logging
from functools import partial

from django.db import transaction
from django.db.models import Model, QuerySet
from django.db.models.signals import post_delete, pre_delete
from django.dispatch import receiver

from openedx_catalog.models_api import CourseRun
from openedx_tagging.models import ObjectTag, Tag

from .api import _archive_or_delete_unused_object_tags, _cascade_remove_from_group
from .models import CompetencyCriteriaGroup, CompetencyCriterion

log = logging.getLogger(__name__)


def _is_delete_of(origin: object, model: type[Model]) -> bool:
    """
    Return whether a delete started from an instance of ``model`` or from a queryset of it.

    ``origin`` is the ``origin`` argument Django passes to delete signal receivers. The check queries nothing.
    """
    if isinstance(origin, QuerySet):
        return origin.model is model
    return isinstance(origin, model)


def _delete_or_archive_emptied_groups_upward_from(group_id: int, trigger: str) -> None:
    """
    Walk up from ``group_id``, deleting or archiving each group left with no live children.

    Runs after the delete that triggered it has committed, in a transaction of its own. Does nothing if the group
    is already gone. Any failure is logged and leaves the groups as they were.
    """
    try:
        with transaction.atomic():
            tag_id = CompetencyCriteriaGroup.objects.filter(pk=group_id).values_list("tag_id", flat=True).first()
            # The Tag row lock closes two races: a rule created into a group this cleanup is deleting, and two
            # cleanups that each see the other's group and stop, leaving an empty group behind. No constraint can
            # express "this group has no children". It is the first row lock of this transaction, as it is for every
            # CBE authoring writer, so the cleanup waits for those writers and can't deadlock with them.
            if tag_id is None or Tag.objects.select_for_update().filter(pk=tag_id).first() is None:
                return
            # Read under the lock: a concurrent cleanup may have removed or changed the lineage.
            group = CompetencyCriteriaGroup.objects.select_related("parent__parent").filter(pk=group_id).first()
            if group is None:
                return
            _cascade_remove_from_group(group, None)
    except Exception:  # pylint: disable=broad-exception-caught
        # The delete that triggered this has already committed. The transaction above undoes any partial work,
        # so the groups are left as they were.
        log.warning(
            "Group cleanup failed after %s; CompetencyCriteriaGroup left in place: %s",
            trigger,
            group_id,
            exc_info=True,
        )


def _archive_or_delete_object_tags_left_unused(object_tag_ids: set[int], tag_id: int, trigger: str) -> None:
    """
    Archive or delete each of the ``ObjectTag`` ids that no active criterion uses.

    ``tag_id`` is the competency the ids were used for. Runs after the delete that triggered it has committed, in a
    transaction of its own. Any failure is logged and leaves the ObjectTags as they were.
    """
    try:
        with transaction.atomic():
            # The Tag row lock closes one race: a rule created on an ObjectTag between the still-used check and its
            # delete would have its criterion cascaded away. No constraint can stop that, because a criterion's
            # foreign key to its ObjectTag cascades by design. It is the first row lock of this transaction, as it is
            # for every CBE authoring writer, so the cleanup waits for those writers and can't deadlock with them.
            Tag.objects.select_for_update().filter(pk=tag_id).first()
            _archive_or_delete_unused_object_tags(object_tag_ids)
    except Exception:  # pylint: disable=broad-exception-caught
        # The delete that triggered this has already committed. The transaction above undoes any partial work,
        # so the ObjectTags are left as they were.
        log.warning(
            "Object tag cleanup failed after %s; ObjectTags left in place: %s",
            trigger,
            sorted(object_tag_ids),
            exc_info=True,
        )


@receiver(post_delete, sender=CompetencyCriterion)
def _clean_up_groups_after_criterion_deleted_with_object_tag(
    instance: CompetencyCriterion, origin=None, **kwargs
) -> None:
    """
    Clean up the groups above a criterion that was deleted together with its ``ObjectTag``.

    Fires only for an unlocked ``ObjectTag``: deleting a locked one archives it instead, so its criteria are
    never deleted. The cleanup runs after the delete commits.
    """
    if not _is_delete_of(origin, ObjectTag):
        return
    transaction.on_commit(partial(
        _delete_or_archive_emptied_groups_upward_from,
        instance.group_id,
        f"CompetencyCriterion {instance.pk} deleted with ObjectTag {instance.object_tag_id}",
    ))


@receiver(pre_delete, sender=CompetencyCriteriaGroup)
def _remember_object_tag_ids_before_course_group_deleted(
    instance: CompetencyCriteriaGroup, origin=None, **kwargs
) -> None:
    """Remember which ``ObjectTag`` ids a course-level group's criteria use, before they are deleted."""
    if not _is_delete_of(origin, CourseRun) or instance.course_id is None:
        return
    instance._cleanup_object_tag_ids = set(  # type: ignore[attr-defined]  # pylint: disable=protected-access
        CompetencyCriterion.objects.filter(group__parent_id=instance.pk).values_list("object_tag_id", flat=True)
    )


@receiver(post_delete, sender=CompetencyCriteriaGroup)
def _clean_up_root_and_object_tags_after_course_group_deleted(
    instance: CompetencyCriteriaGroup, origin=None, **kwargs
) -> None:
    """
    Clean up after a course-level group is deleted with its ``CourseRun``.

    Two cleanups run after the delete commits, each in a transaction of its own. The root cleanup deletes or
    archives the root group if nothing live is left under it. The object tag cleanup takes the ``ObjectTag`` ids
    the ``pre_delete`` receiver remembered on the instance and archives or deletes each one that no active
    criterion uses.

    The two cleanups are independent and best-effort. The object tags are cleaned up even when the root
    cleanup fails or finds nothing to do.
    """
    if not _is_delete_of(origin, CourseRun) or instance.course_id is None:
        return
    # Django sets instance.pk to None once the delete finishes, so every argument is read here and not at commit.
    trigger = f"CompetencyCriteriaGroup {instance.pk} deleted with CourseRun {instance.course_id}"
    if instance.parent_id is not None:
        transaction.on_commit(partial(_delete_or_archive_emptied_groups_upward_from, instance.parent_id, trigger))
    remembered_ids: set[int] = getattr(instance, "_cleanup_object_tag_ids", set())
    transaction.on_commit(partial(_archive_or_delete_object_tags_left_unused, remembered_ids, instance.tag_id, trigger))
