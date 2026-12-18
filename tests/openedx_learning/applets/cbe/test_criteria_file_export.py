"""Tests for export_competency_criteria_for_course: a course run's live competency criteria as versioned JSON."""
import json
import logging
from datetime import datetime, timezone
from typing import cast

import pytest
from django.contrib.auth import get_user_model
from opaque_keys.edx.keys import CourseKey

import openedx_learning.api
from openedx_catalog.models import CourseRun
from openedx_learning.api import export_competency_criteria_for_course
from openedx_learning.applets.cbe.api import _create_leaf_group
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    LogicOperator,
    MasteryStatus,
    RuleType,
    StudentCompetencyCriterionStatus,
)
from openedx_tagging.models import ObjectTag, Tag, Taxonomy

from .utils import make_course_run, make_criterion, make_tag, usage_key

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
    return make_criterion(group=group, object_tag=object_tag, rule_profile=profile, override=override)


def _skip_records(caplog) -> list[logging.LogRecord]:
    """Return the info records the export logged for skipped criteria."""
    return [r for r in caplog.records if r.name == "openedx_learning.applets.cbe.api" and r.levelno == logging.INFO]


def _ids(run: CourseRun, *block_ids: str) -> set[str]:
    """Return the object ids a course export holds: the course key and the given blocks' usage keys."""
    return {str(run.course_key), *(usage_key(run, b) for b in block_ids)}


def test_single_tree_exports_expected_document(tag, course_run, default_rule_profile):
    tag.external_id = "writing-poetry"
    tag.save()
    leaf = _bottom_tier(tag, course_run, operator="AND", name="Essays", ordering=0)
    _rule(leaf, course_run, "s1", profile=default_rule_profile)
    CompetencyCriteriaGroup.objects.filter(pk=leaf.parent.parent_id).update(logic_operator=LogicOperator.OR)
    text = export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1"))
    assert json.loads(text) == {
        "version": 1,
        "competencies": [{
            "taxonomy_export_id": "nursing-v1",
            "tag_external_id": "writing-poetry",
            "tag_value": "Writing Poetry",
            "root_logic_operator": "OR",
            "course_group": {
                "name": "Writing Poetry \u2014 Python100", "ordering": 0, "logic_operator": None,
                "groups": [{
                    "name": "Essays", "ordering": 0, "logic_operator": "AND",
                    "criteria": [{
                        "block_type": "sequential", "block_id": "s1",
                        "rule": {"source": "rule_profile", "rule_type": "Grade",
                                 "rule_payload": {"op": "gte", "scale": "percent", "value": 0.8}},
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


def test_non_competency_taxonomy_tags_only_returns_none(course_run, default_rule_profile):
    taxonomy = Taxonomy.objects.create(name="Plain", export_id="plain")
    plain_tag = Tag.objects.create(taxonomy=taxonomy, value="Plain tag")
    _rule(_bottom_tier(plain_tag, course_run), course_run, "s1", profile=default_rule_profile)
    assert export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1")) is None


def test_plain_taxonomy_tree_left_out_beside_a_competency(tag, course_run, default_rule_profile):
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    taxonomy = Taxonomy.objects.create(name="Plain", export_id="plain")
    plain_tag = Tag.objects.create(taxonomy=taxonomy, value="Plain tag")
    _rule(_bottom_tier(plain_tag, course_run), course_run, "s2", profile=default_rule_profile)
    text = export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1", "s2")) or ""
    assert text
    competencies = json.loads(text)["competencies"]
    assert [c["tag_value"] for c in competencies] == ["Writing Poetry"]
    criteria = competencies[0]["course_group"]["groups"][0]["criteria"]
    assert [c["block_id"] for c in criteria] == ["s1"]
    assert '"plain"' not in text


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
    # One-shot iterator yielding the ids in reverse order: the first criterion checked (s1) is yielded last, so an
    # export that checks ids against the iterator itself, rather than a collection it built, loses the rest.
    from_generator = export_competency_criteria_for_course(course_run.course_key, iter(sorted(ids, reverse=True)))
    from_list = export_competency_criteria_for_course(course_run.course_key, list(ids))
    from_set = export_competency_criteria_for_course(course_run.course_key, ids)
    assert from_generator == from_set
    assert from_list == from_set
    doc = json.loads(from_set)
    group = doc["competencies"][0]["course_group"]["groups"][0]
    assert [c["block_id"] for c in group["criteria"]] == ["s1", "s2", "s3"]


def test_file_name_constant_is_public():
    assert openedx_learning.api.COMPETENCY_CRITERIA_FILE_NAME == "competency_criteria.json"


def _export(run: CourseRun, *block_ids: str) -> dict:
    """Export `run`'s criteria for the given blocks and return the parsed document."""
    assert run.course_key is not None
    text = export_competency_criteria_for_course(run.course_key, _ids(run, *block_ids))
    assert text is not None
    return json.loads(text)


def test_archived_rule_is_left_out(tag, course_run, default_rule_profile):
    group = _bottom_tier(tag, course_run)
    _rule(group, course_run, "s1", profile=default_rule_profile)
    archived = _rule(group, course_run, "s2", profile=default_rule_profile)
    CompetencyCriterion.objects.filter(pk=archived.pk).update(archived=True)
    doc = _export(course_run, "s1", "s2")
    criteria = doc["competencies"][0]["course_group"]["groups"][0]["criteria"]
    assert [c["block_id"] for c in criteria] == ["s1"]


def test_archived_bottom_tier_group_is_left_out(tag, course_run, default_rule_profile):
    group_a = _bottom_tier(tag, course_run, name="A", ordering=0)
    group_b = _bottom_tier(tag, course_run, name="B", ordering=1)
    _rule(group_a, course_run, "s1", profile=default_rule_profile)
    _rule(group_b, course_run, "s2", profile=default_rule_profile)
    CompetencyCriteriaGroup.objects.filter(pk=group_b.pk).update(archived=True)
    doc = _export(course_run, "s1", "s2")
    assert [g["name"] for g in doc["competencies"][0]["course_group"]["groups"]] == ["A"]


def test_only_bottom_tier_group_archived_returns_none(tag, course_run, default_rule_profile):
    group = _bottom_tier(tag, course_run)
    _rule(group, course_run, "s1", profile=default_rule_profile)
    CompetencyCriteriaGroup.objects.filter(pk=group.pk).update(archived=True)
    assert export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1")) is None


def test_archived_course_level_group_is_left_out(tag, course_run, competency_taxonomy, default_rule_profile):
    other_tag = make_tag(competency_taxonomy, "Reading")
    group_x = _bottom_tier(tag, course_run)
    group_y = _bottom_tier(other_tag, course_run)
    _rule(group_x, course_run, "s1", profile=default_rule_profile)
    _rule(group_y, course_run, "s2", profile=default_rule_profile)
    CompetencyCriteriaGroup.objects.filter(pk=group_x.parent_id).update(archived=True)
    doc = _export(course_run, "s1", "s2")
    assert [c["tag_value"] for c in doc["competencies"]] == ["Reading"]


def test_all_rules_archived_returns_none(tag, course_run, default_rule_profile):
    group = _bottom_tier(tag, course_run)
    rules = [_rule(group, course_run, block, profile=default_rule_profile) for block in ("s1", "s2")]
    CompetencyCriterion.objects.filter(pk__in=[r.pk for r in rules]).update(archived=True)
    assert export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1", "s2")) is None


def test_criterion_with_archived_object_tag_is_left_out(tag, course_run, default_rule_profile, caplog):
    caplog.set_level(logging.INFO, logger="openedx_learning.applets.cbe.api")
    group = _bottom_tier(tag, course_run)
    _rule(group, course_run, "s1", profile=default_rule_profile)
    stale = _rule(group, course_run, "s2", profile=default_rule_profile)
    ObjectTag.objects.filter(pk=stale.object_tag_id).update(archived=True)
    doc = _export(course_run, "s1", "s2")
    criteria = doc["competencies"][0]["course_group"]["groups"][0]["criteria"]
    assert [c["block_id"] for c in criteria] == ["s1"]
    (record,) = _skip_records(caplog)
    message = record.getMessage()
    assert f"{tag.taxonomy.export_id}={tag.value}" in message
    assert usage_key(course_run, "s2") in message
    assert ": object tag is archived." in message


def test_competency_with_archived_tag_is_left_out(
    tag, course_run, competency_taxonomy, default_rule_profile, caplog,
):
    caplog.set_level(logging.INFO, logger="openedx_learning.applets.cbe.api")
    other_tag = make_tag(competency_taxonomy, "Reading")
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    _rule(_bottom_tier(other_tag, course_run), course_run, "s2", profile=default_rule_profile)
    Tag.objects.filter(pk=tag.pk).update(archived=True)
    doc = _export(course_run, "s1", "s2")
    assert [c["tag_value"] for c in doc["competencies"]] == ["Reading"]
    (record,) = _skip_records(caplog)
    message = record.getMessage()
    assert f"{tag.taxonomy.export_id}={tag.value}" in message
    assert usage_key(course_run, "s1") in message
    assert ": tag is archived." in message


def test_competency_with_archived_taxonomy_is_left_out(tag, course_run, default_rule_profile, caplog):
    caplog.set_level(logging.INFO, logger="openedx_learning.applets.cbe.api")
    other_taxonomy = CompetencyTaxonomy.objects.create(name="Other", export_id="other-tax")
    other_tag = Tag.objects.create(taxonomy=other_taxonomy, value="Listening", external_id="listening")
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    _rule(_bottom_tier(other_tag, course_run), course_run, "s2", profile=default_rule_profile)
    Taxonomy.objects.filter(pk=tag.taxonomy_id).update(archived=True)
    doc = _export(course_run, "s1", "s2")
    assert [c["tag_value"] for c in doc["competencies"]] == ["Listening"]
    (record,) = _skip_records(caplog)
    message = record.getMessage()
    assert f"{tag.taxonomy.export_id}={tag.value}" in message
    assert usage_key(course_run, "s1") in message
    assert ": taxonomy is archived." in message


def test_only_exported_runs_groups_are_written(
    tag, course_run, organization, competency_taxonomy, default_rule_profile,
):
    other_run = make_course_run(organization, "Python200", "Spring2027")
    other_tag = make_tag(competency_taxonomy, "Reading")
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    _rule(_bottom_tier(tag, other_run), other_run, "s9", profile=default_rule_profile)
    _rule(_bottom_tier(other_tag, course_run), course_run, "s2", profile=default_rule_profile)
    _rule(_bottom_tier(other_tag, other_run), other_run, "s8", profile=default_rule_profile)
    text = export_competency_criteria_for_course(
        course_run.course_key, _ids(course_run, "s1", "s2") | _ids(other_run, "s8", "s9"),
    )
    assert text is not None
    doc = json.loads(text)
    found = {}
    for competency in doc["competencies"]:
        groups = competency["course_group"]["groups"]
        found[competency["tag_value"]] = [c["block_id"] for g in groups for c in g["criteria"]]
    assert found == {"Writing Poetry": ["s1"], "Reading": ["s2"]}


def test_file_text_is_ascii(tag, course_run, default_rule_profile):
    _rule(_bottom_tier(tag, course_run, name="\u00c9criture cr\u00e9ative"), course_run, "s1",
          profile=default_rule_profile)
    text = export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1"))
    assert text is not None
    assert text.isascii()
    assert json.loads(text)["competencies"][0]["course_group"]["groups"][0]["name"] == "\u00c9criture cr\u00e9ative"


def test_block_not_in_object_ids_is_skipped(tag, course_run, default_rule_profile, caplog):
    caplog.set_level(logging.INFO, logger="openedx_learning.applets.cbe.api")
    group = _bottom_tier(tag, course_run)
    _rule(group, course_run, "s1", profile=default_rule_profile)
    _rule(group, course_run, "s2", profile=default_rule_profile)
    doc = _export(course_run, "s1")
    criteria = doc["competencies"][0]["course_group"]["groups"][0]["criteria"]
    assert [c["block_id"] for c in criteria] == ["s1"]
    (record,) = _skip_records(caplog)
    message = record.getMessage()
    assert f"{tag.taxonomy.export_id}={tag.value}" in message
    assert usage_key(course_run, "s2") in message
    assert "not in the export" in message


def test_object_id_that_is_not_a_usage_key_is_skipped(tag, course_run, default_rule_profile, caplog):
    caplog.set_level(logging.INFO, logger="openedx_learning.applets.cbe.api")
    group = _bottom_tier(tag, course_run)
    _rule(group, course_run, "s1", profile=default_rule_profile)
    course_key_str = str(course_run.course_key)
    # The public API lets a criterion sit on the course itself. The course key is in object_ids, so the
    # criterion passes the "in the export" check, but it isn't a usage key, so it has no block type or id to write.
    course_object_tag = ObjectTag.objects.create(object_id=course_key_str, taxonomy=tag.taxonomy, tag=tag)
    CompetencyCriterion.objects.create(group=group, object_tag=course_object_tag, rule_profile=default_rule_profile)
    doc = _export(course_run, "s1")
    criteria = doc["competencies"][0]["course_group"]["groups"][0]["criteria"]
    assert [c["block_id"] for c in criteria] == ["s1"]
    (record,) = _skip_records(caplog)
    message = record.getMessage()
    assert course_key_str in message
    assert "not a usage key" in message


def test_group_left_empty_is_dropped(tag, course_run, default_rule_profile):
    group_a = _bottom_tier(tag, course_run, name="A", ordering=0)
    group_b = _bottom_tier(tag, course_run, name="B", ordering=1)
    _rule(group_a, course_run, "s1", profile=default_rule_profile)
    _rule(group_b, course_run, "s2", profile=default_rule_profile)
    doc = _export(course_run, "s1")
    assert [g["name"] for g in doc["competencies"][0]["course_group"]["groups"]] == ["A"]


def test_competency_with_only_skipped_blocks_is_dropped(tag, course_run, competency_taxonomy, default_rule_profile):
    other_tag = make_tag(competency_taxonomy, "Reading")
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    _rule(_bottom_tier(other_tag, course_run), course_run, "s2", profile=default_rule_profile)
    doc = _export(course_run, "s2")
    assert [c["tag_value"] for c in doc["competencies"]] == ["Reading"]


def test_profile_rule_exports_current_profile_values(tag, course_run, default_rule_profile):
    _rule(_bottom_tier(tag, course_run), course_run, "s1", profile=default_rule_profile)
    new_payload = {"op": "gte", "value": 0.6, "scale": "percent"}
    default_rule_profile.rule_payload = new_payload
    default_rule_profile.save()
    doc = _export(course_run, "s1")
    rule = doc["competencies"][0]["course_group"]["groups"][0]["criteria"][0]["rule"]
    assert rule["rule_payload"] == new_payload


def _shape(value):
    """Return `value` with its keys and nesting kept and every other value replaced by `...`."""
    if isinstance(value, dict):
        return {key: _shape(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_shape(child) for child in value]
    return ...


def test_no_ids_learner_data_or_history_in_file(tag, course_run, default_rule_profile):
    group = _bottom_tier(tag, course_run)
    criterion = _rule(group, course_run, "s1", profile=default_rule_profile)
    now = datetime.now(timezone.utc)
    user = get_user_model().objects.create_user(username="learner")
    StudentCompetencyCriterionStatus.objects.create(
        user=user, criterion=criterion, status_id=MasteryStatus.DEMONSTRATED, created=now, modified=now,
    )
    criterion.rule_profile = None
    criterion.rule_type_override = RuleType.GRADE
    criterion.rule_payload_override = {"op": "gte", "value": 0.5, "scale": "percent"}
    criterion.save()
    # A criterion directly on the course-level group, so that one group carries both "criteria" and "groups". The
    # authoring API and UI only put criteria in bottom-tier groups today, but the export writes this shape when it
    # meets it, and this pins that its keys are still the allowed set.
    _rule(group.parent, course_run, "s2", profile=default_rule_profile)
    text = export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1", "s2")) or ""
    assert text
    for record in (group, group.parent, criterion):
        assert str(record.uuid) not in text
    criterion_shape = {
        "block_type": ..., "block_id": ...,
        "rule": {"source": ..., "rule_type": ..., "rule_payload": {"op": ..., "value": ..., "scale": ...}},
    }
    assert _shape(json.loads(text)) == {
        "version": ...,
        "competencies": [{
            "taxonomy_export_id": ..., "tag_external_id": ..., "tag_value": ..., "root_logic_operator": ...,
            "course_group": {
                "name": ..., "ordering": ..., "logic_operator": ...,
                "criteria": [criterion_shape],
                "groups": [{"name": ..., "ordering": ..., "logic_operator": ..., "criteria": [criterion_shape]}],
            },
        }],
    }


def test_competencies_sorted_by_taxonomy_then_external_id(course_run, default_rule_profile):
    b_taxonomy = CompetencyTaxonomy.objects.create(name="B", export_id="b-tax")
    a_taxonomy = CompetencyTaxonomy.objects.create(name="A", export_id="a-tax")
    # In a-tax the external ids sort opposite to the values, so a sort on value would give the wrong order.
    tags = [
        Tag.objects.create(taxonomy=b_taxonomy, value="Mid", external_id="a"),
        Tag.objects.create(taxonomy=a_taxonomy, value="Alpha", external_id="z"),
        Tag.objects.create(taxonomy=a_taxonomy, value="Zeta", external_id="a"),
    ]
    for index, competency_tag in enumerate(tags):
        _rule(_bottom_tier(competency_tag, course_run), course_run, f"s{index}", profile=default_rule_profile)
    doc = _export(course_run, "s0", "s1", "s2")
    assert [(c["taxonomy_export_id"], c["tag_external_id"]) for c in doc["competencies"]] == [
        ("a-tax", "a"), ("a-tax", "z"), ("b-tax", "a"),
    ]


def test_sibling_groups_sorted_by_ordering_then_name(tag, course_run, default_rule_profile):
    for index, (ordering, name) in enumerate([(1, "A"), (0, "B"), (0, "A")]):
        _rule(_bottom_tier(tag, course_run, name=name, ordering=ordering), course_run, f"s{index}",
              profile=default_rule_profile)
    doc = _export(course_run, "s0", "s1", "s2")
    groups = doc["competencies"][0]["course_group"]["groups"]
    assert [(g["ordering"], g["name"]) for g in groups] == [(0, "A"), (0, "B"), (1, "A")]


def test_export_does_not_depend_on_creation_order(tag, course_run, default_rule_profile):
    other_run = CourseRun.objects.create(catalog_course=course_run.catalog_course, run_code="Spring2027")
    # First run: the s1 and s2 group is created first, and its rules in order.
    first_group = _bottom_tier(tag, course_run)
    _rule(first_group, course_run, "s1", profile=default_rule_profile)
    _rule(first_group, course_run, "s2", profile=default_rule_profile)
    _rule(_bottom_tier(tag, course_run), course_run, "s3", profile=default_rule_profile)
    # Second run: the s3 group is created first, and the s2 and s1 rules in reverse order.
    _rule(_bottom_tier(tag, other_run), other_run, "s3", profile=default_rule_profile)
    second_group = _bottom_tier(tag, other_run)
    _rule(second_group, other_run, "s2", profile=default_rule_profile)
    _rule(second_group, other_run, "s1", profile=default_rule_profile)
    # The generated course-level group name includes the run title, so make the two names equal.
    for run in (course_run, other_run):
        course_level_group = CompetencyCriteriaGroup.objects.get(tag=tag, course=run, parent__parent__isnull=True,
                                                                 parent__isnull=False)
        course_level_group.name = "Course level"
        course_level_group.save()
    first = export_competency_criteria_for_course(course_run.course_key, _ids(course_run, "s1", "s2", "s3"))
    second = export_competency_criteria_for_course(other_run.course_key, _ids(other_run, "s1", "s2", "s3"))
    assert first is not None
    assert first == second


def test_and_or_bottom_tier_groups_keep_their_operators(tag, course_run, default_rule_profile):
    _rule(_bottom_tier(tag, course_run, operator="AND", name="And group", ordering=0), course_run, "s1",
          profile=default_rule_profile)
    _rule(_bottom_tier(tag, course_run, operator="OR", name="Or group", ordering=1), course_run, "s2",
          profile=default_rule_profile)
    doc = _export(course_run, "s1", "s2")
    groups = doc["competencies"][0]["course_group"]["groups"]
    assert [(g["name"], g["logic_operator"]) for g in groups] == [("And group", "AND"), ("Or group", "OR")]


def test_criteria_sorted_by_block(tag, course_run, default_rule_profile):
    group = _bottom_tier(tag, course_run)
    for block_id in ("s3", "s1", "s2"):
        _rule(group, course_run, block_id, profile=default_rule_profile)
    doc = _export(course_run, "s2", "s3", "s1")
    criteria = doc["competencies"][0]["course_group"]["groups"][0]["criteria"]
    assert [c["block_id"] for c in criteria] == ["s1", "s2", "s3"]


def test_root_and_course_level_operators_are_written_separately(tag, course_run, default_rule_profile):
    leaf = _bottom_tier(tag, course_run)
    _rule(leaf, course_run, "s1", profile=default_rule_profile)
    course_level_group = cast(CompetencyCriteriaGroup, leaf.parent)
    CompetencyCriteriaGroup.objects.filter(pk=course_level_group.parent_id).update(logic_operator=LogicOperator.OR)
    CompetencyCriteriaGroup.objects.filter(pk=course_level_group.pk).update(logic_operator=LogicOperator.AND)
    competency = _export(course_run, "s1")["competencies"][0]
    assert competency["root_logic_operator"] == "OR"
    assert competency["course_group"]["logic_operator"] == "AND"


def _build_small(tag: Tag, run: CourseRun, profile: CompetencyRuleProfile) -> list[str]:
    """One competency, one course-level group, and two bottom-tier groups with one rule each."""
    _rule(_bottom_tier(tag, run, name="A", ordering=0), run, "s1", profile=profile)
    _rule(_bottom_tier(tag, run, name="B", ordering=1), run, "s2", profile=profile)
    return ["s1", "s2"]


def _build_large(tag: Tag, run: CourseRun, profile: CompetencyRuleProfile) -> list[str]:
    """Three competencies in two taxonomies, each with three bottom-tier groups of three rules: 27 criteria."""
    other_taxonomy = CompetencyTaxonomy.objects.create(name="Other", export_id="other-tax")
    tags = [
        tag,
        make_tag(cast(CompetencyTaxonomy, tag.taxonomy), "Reading"),
        Tag.objects.create(taxonomy=other_taxonomy, value="Listening", external_id="listening"),
    ]
    override = (RuleType.GRADE, {"op": "gte", "value": 0.5, "scale": "percent"})
    block_ids = []
    for tag_index, competency_tag in enumerate(tags):
        for group_index in range(3):
            group = _bottom_tier(competency_tag, run, name=f"G{group_index}", ordering=group_index)
            for rule_index in range(3):
                block_id = f"b{tag_index}{group_index}{rule_index}"
                block_ids.append(block_id)
                if rule_index == 1:
                    _rule(group, run, block_id, override=override)
                else:
                    _rule(group, run, block_id, profile=profile)
    return block_ids


def _build_deeper(tag: Tag, run: CourseRun, profile: CompetencyRuleProfile) -> list[str]:
    """Like small, with a middle group between the course-level group and the bottom-tier groups."""
    leaf = _create_leaf_group(tag, run)  # creates the root and course-level groups
    course_level_group = cast(CompetencyCriteriaGroup, leaf.parent)
    leaf.delete()
    middle = CompetencyCriteriaGroup.objects.create(tag=tag, parent=course_level_group, name="Middle")
    for name, block_id in (("A", "s1"), ("B", "s2")):
        group = CompetencyCriteriaGroup.objects.create(tag=tag, parent=middle, name=name)
        _rule(group, run, block_id, profile=profile)
    return ["s1", "s2"]


@pytest.mark.parametrize(
    ("build", "expected_queries"),
    [
        pytest.param(_build_small, 5, id="small"),
        pytest.param(_build_large, 5, id="large"),
        pytest.param(_build_deeper, 6, id="deeper"),
    ],
)
def test_query_count_is_fixed(
    *, build, expected_queries, tag, course_run, default_rule_profile, django_assert_num_queries,
):
    ids = _ids(course_run, *build(tag, course_run, default_rule_profile))
    # The course run, the course-level groups, the bottom tier, the empty next level, and the criteria.
    # The deeper case adds one query for its extra level of groups.
    with django_assert_num_queries(expected_queries):
        text = export_competency_criteria_for_course(course_run.course_key, ids)
    assert text is not None


def test_deeper_tree_nests_groups_and_criteria_under_the_middle_group(tag, course_run, default_rule_profile):
    block_ids = _build_deeper(tag, course_run, default_rule_profile)
    course_group = _export(course_run, *block_ids)["competencies"][0]["course_group"]
    assert "criteria" not in course_group
    (middle,) = course_group["groups"]
    assert middle["name"] == "Middle"
    assert [g["name"] for g in middle["groups"]] == ["A", "B"]
    assert [[c["block_id"] for c in g["criteria"]] for g in middle["groups"]] == [["s1"], ["s2"]]
