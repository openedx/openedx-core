"""Tests for export_competency_criteria_for_course: a course run's live competency criteria as versioned JSON."""
import json

import pytest
from opaque_keys.edx.keys import CourseKey

import openedx_learning.api
from openedx_catalog.models import CourseRun
from openedx_learning.api import export_competency_criteria_for_course
from openedx_learning.applets.cbe.api import _create_leaf_group
from openedx_learning.models import CompetencyCriteriaGroup, CompetencyCriterion, CompetencyRuleProfile, RuleType
from openedx_tagging.models import ObjectTag, Tag, Taxonomy

from .utils import usage_key

pytestmark = pytest.mark.django_db


def _bottom_tier(
    tag: Tag, run: CourseRun, *, operator: str = "AND", name: str = "", ordering: int = 0,
) -> CompetencyCriteriaGroup:
    """Create a bottom-tier group under `tag`'s course-level group for `run`, with the given name and ordering."""
    group = _create_leaf_group(tag, run, operator)
    group.name = name
    group.ordering = ordering
    group.save()
    return group


def _rule(
    group: CompetencyCriteriaGroup,
    run: CourseRun,
    block_id: str,
    *,
    profile: CompetencyRuleProfile | None = None,
    override: tuple[str, dict] | None = None,
) -> CompetencyCriterion:
    """Create a criterion in `group` on the block `block_id` of `run`, using a profile or an override rule."""
    object_tag = ObjectTag.objects.create(
        object_id=usage_key(run, block_id), taxonomy=group.tag.taxonomy, tag=group.tag,
    )
    if override is not None:
        return CompetencyCriterion.objects.create(
            group=group, object_tag=object_tag, rule_type_override=override[0], rule_payload_override=override[1],
        )
    return CompetencyCriterion.objects.create(group=group, object_tag=object_tag, rule_profile=profile)


def _ids(run: CourseRun, *block_ids: str) -> set[str]:
    """Return the object ids a course export holds: the course key and the given blocks' usage keys."""
    return {str(run.course_key), *(usage_key(run, b) for b in block_ids)}


def test_single_tree_exports_expected_document(tag, course_run, default_rule_profile):
    tag.external_id = "writing-poetry"
    tag.save()
    leaf = _bottom_tier(tag, course_run, operator="AND", name="Essays", ordering=0)
    _rule(leaf, course_run, "s1", profile=default_rule_profile)
    course_group = leaf.parent
    text = export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1"))
    assert json.loads(text) == {
        "version": 1,
        "competencies": [{
            "taxonomy_export_id": "nursing-v1",
            "tag_external_id": "writing-poetry",
            "tag_value": "Writing Poetry",
            "root_logic_operator": course_group.parent.logic_operator,
            "course_group": {
                "name": course_group.name, "ordering": course_group.ordering,
                "logic_operator": course_group.logic_operator,
                "groups": [{
                    "name": "Essays", "ordering": 0, "logic_operator": "AND",
                    "criteria": [{
                        "block_type": "sequential", "block_id": "s1",
                        "rule": {"source": "rule_profile", "rule_type": default_rule_profile.rule_type,
                                 "rule_payload": default_rule_profile.rule_payload},
                    }],
                }],
            },
        }],
    }
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True)


def test_unknown_course_returns_none():
    assert export_competency_criteria_for_course(CourseKey.from_string("course-v1:Nope+X+Y"), set()) is None


def test_course_without_rules_returns_none(course_run):
    assert export_competency_criteria_for_course(course_run.course_key, _ids(course_run)) is None


def test_non_competency_taxonomy_tags_only_returns_none(course_run):
    taxonomy = Taxonomy.objects.create(name="Plain", export_id="plain")
    ObjectTag.objects.create(object_id=usage_key(course_run, "s1"), taxonomy=taxonomy,
                             tag=Tag.objects.create(taxonomy=taxonomy, value="Plain tag"))
    assert export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1")) is None


def test_override_rule_exported_verbatim(tag, course_run):
    payload = {"op": "gte", "value": 0.85, "scale": "percent"}
    _rule(_bottom_tier(tag, course_run), course_run, "s1", override=(RuleType.GRADE, payload))
    doc = json.loads(export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1")))
    rule = doc["competencies"][0]["course_group"]["groups"][0]["criteria"][0]["rule"]
    assert rule == {"source": "override", "rule_type": "Grade", "rule_payload": payload}


def test_blank_external_id_written_as_taxonomy_export_writes_it(tag, course_run, default_rule_profile):
    Tag.objects.filter(pk=tag.pk).update(external_id="")  # legacy data: add_tag_to_taxonomy always sets one
    tag.refresh_from_db()
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    doc = json.loads(export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1")))
    assert doc["competencies"][0]["tag_external_id"] == str(tag.id)


def test_rule_directly_on_course_level_group_is_written(tag, course_run, default_rule_profile):
    leaf = _bottom_tier(tag, course_run, name="Essays")
    _rule(leaf, course_run, "s1", profile=default_rule_profile)
    _rule(leaf.parent, course_run, "s2", profile=default_rule_profile)
    doc = json.loads(export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1", "s2")))
    course_group = doc["competencies"][0]["course_group"]
    assert [c["block_id"] for c in course_group["criteria"]] == ["s2"]
    assert [c["block_id"] for c in course_group["groups"][0]["criteria"]] == ["s1"]


def test_object_ids_may_be_any_iterable(tag, course_run, default_rule_profile):
    leaf = _bottom_tier(tag, course_run)
    for block_id in ("s1", "s2", "s3"):
        _rule(leaf, course_run, block_id, profile=default_rule_profile)
    ids = _ids(course_run, "s1", "s2", "s3")
    from_generator = export_competency_criteria_for_course(course_run.course_key, (i for i in ids))
    from_list = export_competency_criteria_for_course(course_run.course_key, list(ids))
    from_set = export_competency_criteria_for_course(course_run.course_key, ids)
    assert from_generator == from_set
    assert from_list == from_set
    doc = json.loads(from_set)
    group = doc["competencies"][0]["course_group"]["groups"][0]
    assert [c["block_id"] for c in group["criteria"]] == ["s1", "s2", "s3"]


def test_file_name_constant_is_public():
    assert openedx_learning.api.COMPETENCY_CRITERIA_FILE_NAME == "competency_criteria.json"
    assert openedx_learning.api.export_competency_criteria_for_course is export_competency_criteria_for_course
