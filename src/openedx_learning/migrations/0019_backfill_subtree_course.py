"""
Backfill CompetencyCriteriaGroup.subtree_course for existing groups.
"""
from django.db import migrations

# Keeps each pk__in list under SQLite's historical 999-variable limit.
BACKFILL_BATCH_SIZE = 500


def backfill_subtree_courses(apps, schema_editor):
    """
    Set subtree_course on every group: its parent's subtree course if it has one, else its own course.

    Groups above any course stay null. The historical model has no custom save(), so the derivation is applied
    here.
    """
    CompetencyCriteriaGroup = apps.get_model("openedx_learning", "CompetencyCriteriaGroup")
    child_group_ids_by_parent_id = {}
    own_course_id_by_group_id = {}
    root_group_ids = []
    for group_id, parent_id, course_id in CompetencyCriteriaGroup.objects.values_list("id", "parent_id", "course_id"):
        own_course_id_by_group_id[group_id] = course_id
        if parent_id is None:
            root_group_ids.append(group_id)
        else:
            child_group_ids_by_parent_id.setdefault(parent_id, []).append(group_id)

    group_ids_by_subtree_course_id = {}
    # Each entry is (id of a group to visit, subtree course id of that group's parent, or None).
    group_id_and_parent_subtree_course_id_pairs_to_visit = [(group_id, None) for group_id in root_group_ids]
    while group_id_and_parent_subtree_course_id_pairs_to_visit:
        group_id, parent_subtree_course_id = group_id_and_parent_subtree_course_id_pairs_to_visit.pop()
        if parent_subtree_course_id is not None:
            subtree_course_id = parent_subtree_course_id
        else:
            subtree_course_id = own_course_id_by_group_id[group_id]
        if subtree_course_id is not None:
            group_ids_by_subtree_course_id.setdefault(subtree_course_id, []).append(group_id)
        for child_group_id in child_group_ids_by_parent_id.get(group_id, ()):
            group_id_and_parent_subtree_course_id_pairs_to_visit.append((child_group_id, subtree_course_id))

    for subtree_course_id, group_ids in group_ids_by_subtree_course_id.items():
        for start in range(0, len(group_ids), BACKFILL_BATCH_SIZE):
            CompetencyCriteriaGroup.objects.filter(pk__in=group_ids[start:start + BACKFILL_BATCH_SIZE]).update(
                subtree_course_id=subtree_course_id
            )


class Migration(migrations.Migration):

    dependencies = [
        ("openedx_learning", "0018_criteria_group_subtree_course"),
    ]

    operations = [
        migrations.RunPython(backfill_subtree_courses, migrations.RunPython.noop),
    ]
