"""
Tests for validate_tag_import_competency_criteria_dominance(), the competency dominance check on taxonomy re-imports.
"""
import json
from io import BytesIO

import pytest

from openedx_catalog.models import CourseRun
from openedx_learning.applets.cbe.api import (
    _course_keys_by_tag_id,
    create_competency_criterion,
    get_blocked_courses,
    validate_tag_import_competency_criteria_dominance,
)
from openedx_learning.models import CompetencyCriteriaGroup, CompetencyCriterion, CompetencyTaxonomy
from openedx_tagging.import_export import ParserFormat
from openedx_tagging.import_export.api import import_tags
from openedx_tagging.import_export.import_plan import TagImportPlan, TagItem
from openedx_tagging.models import Tag, TagImportTaskState, Taxonomy

from .utils import make_course_run, make_leaf_criterion, usage_key

pytestmark = pytest.mark.django_db

THINKING_SKILLS_TAGS = [  # (identifier, value, parent identifier): file row N is position N in this list
    ("cognitive-skills", "Cognitive Skills", None),  # row 1
    ("critical-thinking", "Critical Thinking", "cognitive-skills"),  # row 2
    ("inference", "Inference", "critical-thinking"),  # row 3
    ("analysis", "Analysis", "critical-thinking"),  # row 4
    ("evaluation", "Evaluation", None),  # row 5
    ("deduction", "Deduction", "evaluation"),  # row 6
    ("synthesis", "Synthesis", None),  # row 7
]

COGNITIVE_SKILLS = ("Cognitive Skills", "cognitive-skills")
CRITICAL_THINKING = ("Critical Thinking", "critical-thinking")
INFERENCE = ("Inference", "inference")
DEDUCTION = ("Deduction", "deduction")
SYNTHESIS = ("Synthesis", "synthesis")


def create_thinking_skills_tags_on_taxonomy(taxonomy: Taxonomy) -> dict[str, Tag]:
    """Create the Thinking Skills tags on `taxonomy`, keyed by identifier."""
    tags: dict[str, Tag] = {}
    for identifier, value, parent in THINKING_SKILLS_TAGS:
        tags[identifier] = Tag.objects.create(
            taxonomy=taxonomy, value=value, external_id=identifier, parent=tags[parent] if parent else None,
        )
    return tags


@pytest.fixture(name="thinking_skills_tags_on_competency_taxonomy")
def _create_thinking_skills_tags_on_competency_taxonomy(competency_taxonomy: CompetencyTaxonomy) -> dict[str, Tag]:
    """Create the Thinking Skills tags, keyed by identifier."""
    return create_thinking_skills_tags_on_taxonomy(competency_taxonomy)


@pytest.fixture(name="course_x")
def _course_x(organization) -> CourseRun:
    """Course run X, in `organization`."""
    return make_course_run(organization, "CT101", "2026")


@pytest.fixture(name="course_y")
def _course_y(organization2) -> CourseRun:
    """Course run Y, in `organization2`."""
    return make_course_run(organization2, "CT201", "2026")


def create_file_rows_with_changes(changes_by_identifier: dict[str, dict] | None = None) -> list[dict]:
    """
    Return THINKING_SKILLS_TAGS as file rows ({"id", "value", "parent_id"}), with
    `changes_by_identifier[identifier]` merged into that tag's row.
    """
    changes_by_identifier = changes_by_identifier or {}
    result = []
    for identifier, value, parent in THINKING_SKILLS_TAGS:
        row = {"id": identifier, "value": value, "parent_id": parent}
        if identifier in changes_by_identifier:
            row.update(changes_by_identifier[identifier])
        result.append(row)
    return result


def reimport(
    taxonomy, file_rows, *, plan_only=True, replace=True,
    validators=(validate_tag_import_competency_criteria_dominance,),
):
    """Run import_tags() on a JSON file of `file_rows` and return (success, task, plan)."""
    file = BytesIO(json.dumps({"tags": file_rows}).encode())
    return import_tags(taxonomy, file, ParserFormat.JSON, replace=replace, plan_only=plan_only, validators=validators)


def expected_conflict_error_message(row, descendant, ancestor, course_run) -> str:
    """Return the exact error message for a (value, identifier) descendant and ancestor."""
    message = (
        f'Competency "{descendant[0]}" ({descendant[1]}) and its ancestor "{ancestor[0]}" ({ancestor[1]}) '
        f"both have criteria in course {course_run.course_key}. "
        f'Change the file so that "{ancestor[0]}" is not an ancestor of "{descendant[0]}", '
        "or archive or remove the criteria of one of the two competencies in that course first."
    )
    return message if row is None else f"Row {row}: {message}"


def assert_preview_fails_with_errors(taxonomy, file_rows, expected, **kwargs) -> None:
    """Assert the preview of `file_rows` fails with exactly the `expected` error messages, in order."""
    success, _task, plan = reimport(taxonomy, file_rows, **kwargs)
    assert success is False
    assert [str(e) for e in plan.errors] == expected


def assert_preview_and_import_succeed(taxonomy, file_rows) -> None:
    """Assert the preview and then the import of `file_rows` both succeed with no errors."""
    for plan_only in (True, False):
        success, _task, plan = reimport(taxonomy, file_rows, plan_only=plan_only)
        assert success is True
        assert not plan.errors


def get_stored_parent_identifier(tag: Tag) -> str | None:
    """Return the stored parent identifier of `tag`, re-read from the database."""
    tag.refresh_from_db()
    return tag.parent.external_id if tag.parent else None


# ---------------------------------------------------------------------------------------------
# Rejected re-imports


@pytest.mark.parametrize(
    ("change_to_deduction_row", "expected_descendant_value_and_identifier"),
    [
        # The row only changes Deduction's parent to Critical Thinking.
        pytest.param({"parent_id": "critical-thinking"}, DEDUCTION, id="moved_under_tag_with_criteria"),
        # The row changes Deduction's identifier to deductive-reasoning and moves it under Critical Thinking.
        pytest.param(
            {"id": "deductive-reasoning", "previous_id": "deduction", "parent_id": "critical-thinking"},
            ("Deduction", "deductive-reasoning"),
            id="identifier_change_and_move",
        ),
        # The row renames Deduction to Deductive Logic and moves it under Critical Thinking.
        pytest.param(
            {"parent_id": "critical-thinking", "value": "Deductive Logic"},
            ("Deductive Logic", "deduction"),
            id="value_change_is_named_from_the_file",
        ),
        # The row moves Deduction under Critical Thinking, writing the parent identifier in a different case.
        pytest.param({"parent_id": "Critical-Thinking"}, DEDUCTION, id="parent_identifier_differs_by_case"),
    ],
)
def test_move_under_tag_with_criteria_is_rejected(  # pylint: disable=too-many-positional-arguments
    change_to_deduction_row, expected_descendant_value_and_identifier,
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    #        Deduction is a child of Evaluation.
    # File:  moves Deduction (row 6) under Critical Thinking; each case adds its own variation.
    # Expected: the preview fails with one error on row 6, naming Deduction
    #           as the file does and its new ancestor Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({"deduction": change_to_deduction_row}),
        [expected_conflict_error_message(6, expected_descendant_value_and_identifier, CRITICAL_THINKING, course_x)],
    )


def test_conflict_message_the_administrator_sees(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    #        Deduction is a child of Evaluation.
    # File:  moves Deduction (row 6) under Critical Thinking.
    # Expected: the preview fails with exactly the message written out below.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}}),
        [
            'Row 6: Competency "Deduction" (deduction) and its ancestor "Critical Thinking" (critical-thinking) '
            "both have criteria in course course-v1:Org1+CT101+2026. "
            'Change the file so that "Critical Thinking" is not an ancestor of "Deduction", '
            "or archive or remove the criteria of one of the two competencies in that course first."
        ],
    )


def test_descendant_of_moved_tag_holds_criteria(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    #        Deduction is a child of Evaluation.
    # File:  moves Evaluation (row 5) under Critical Thinking; Deduction (row 6) moves with it.
    # Expected: the preview fails with one error on row 6, naming Deduction
    #           and Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({"evaluation": {"parent_id": "critical-thinking"}}),
        [expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x)],
    )


def test_conflict_with_a_grandparent_is_reported(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Cognitive Skills and Deduction hold criteria in Course X.
    #        Deduction is a child of Evaluation.
    # File:  moves Deduction (row 6) under Inference, which is two levels below Cognitive Skills.
    # Expected: the preview fails with one error on row 6, naming Deduction
    #           and Cognitive Skills, an ancestor above its new parent, in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["cognitive-skills"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({"deduction": {"parent_id": "inference"}}),
        [expected_conflict_error_message(6, DEDUCTION, COGNITIVE_SKILLS, course_x)],
    )


def test_new_tag_linking_a_pair_is_rejected(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    #        Deduction is a child of Evaluation.
    # File:  adds Argumentation (row 8) under Critical Thinking and moves Deduction (row 6) under it.
    # Expected: the preview fails with one error on row 6, naming Deduction
    #           and Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    file_rows = create_file_rows_with_changes({"deduction": {"parent_id": "argumentation"}}) + [
        {"id": "argumentation", "value": "Argumentation", "parent_id": "critical-thinking"},
    ]
    assert_preview_fails_with_errors(
        competency_taxonomy,
        file_rows,
        [expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x)],
    )


def test_two_moves_creating_a_pair_together_are_rejected(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Synthesis hold criteria in Course X.
    #        Evaluation and Synthesis are root tags.
    # File:  moves Evaluation (row 5) under Critical Thinking and Synthesis (row 7) under Evaluation.
    # Expected: the preview fails with one error on row 7, naming Synthesis
    #           and Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["synthesis"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({
            "evaluation": {"parent_id": "critical-thinking"},
            "synthesis": {"parent_id": "evaluation"},
        }),
        [expected_conflict_error_message(7, SYNTHESIS, CRITICAL_THINKING, course_x)],
    )


def test_every_conflict_is_reported(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, course_y, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Courses X and Y,
    #        and Synthesis holds criteria in Course X.
    # File:  moves Deduction (row 6) under Critical Thinking and Synthesis (row 7) under Analysis.
    # Expected: the preview fails with three errors, each against Critical Thinking:
    #           Deduction in Course X, Deduction in Course Y, then Synthesis in Course X.
    for course_run in (course_x, course_y):
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_run, default_rule_profile, "b1",
        )
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy["deduction"], course_run, default_rule_profile, "b1",
        )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["synthesis"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({
            "deduction": {"parent_id": "critical-thinking"},
            "synthesis": {"parent_id": "analysis"},
        }),
        [
            expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x),
            expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_y),
            expected_conflict_error_message(7, SYNTHESIS, CRITICAL_THINKING, course_x),
        ],
    )


@pytest.mark.parametrize(
    ("changes_by_identifier", "expected_ancestor_value_and_identifier"),
    [
        # The rows only rename Synthesis, which holds no criteria.
        pytest.param({"synthesis": {"value": "Creative Synthesis"}}, CRITICAL_THINKING, id="rename_only_file"),
        # The rows change Critical Thinking's identifier to crit-think and point its two children at it.
        pytest.param(
            {
                "critical-thinking": {"id": "crit-think", "previous_id": "critical-thinking"},
                "inference": {"parent_id": "crit-think"},
                "analysis": {"parent_id": "crit-think"},
            },
            ("Critical Thinking", "crit-think"),
            id="ancestor_identifier_changes",
        ),
    ],
)
def test_existing_pair_is_rejected(  # pylint: disable=too-many-positional-arguments
    changes_by_identifier, expected_ancestor_value_and_identifier,
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and its child Inference hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  keeps Inference (row 3) under Critical Thinking; each case changes something else.
    # Expected: the preview fails with one error on row 3, naming Inference
    #           and Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["inference"], course_x, default_rule_profile, "b1")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes(changes_by_identifier),
        [expected_conflict_error_message(3, INFERENCE, expected_ancestor_value_and_identifier, course_x)],
    )


# ---------------------------------------------------------------------------------------------
# Allowed re-imports


def test_archived_criteria_do_not_block(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Deduction holds a criterion in Course X; Critical Thinking's criterion there is archived.
    # File:  moves Deduction (row 6) under Critical Thinking.
    # Expected: the preview and the import succeed, and Deduction is moved.
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    criterion = make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    criterion.archived = True
    criterion.save()
    assert_preview_and_import_succeed(
        competency_taxonomy, create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}}),
    )
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "critical-thinking"


def test_archived_association_does_not_block(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    #        Critical Thinking's course-level group, its association with Course X, is archived.
    # File:  moves Deduction (row 6) under Critical Thinking.
    # Expected: the preview and the import succeed, and Deduction is moved.
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    criterion = make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    course_level_group = criterion.group.parent
    assert course_level_group is not None
    course_level_group.archived = True
    course_level_group.save()
    assert_preview_and_import_succeed(
        competency_taxonomy, create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}}),
    )
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "critical-thinking"


def test_different_course_runs_do_not_block(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, course_y, default_rule_profile,
) -> None:
    # Start: Critical Thinking holds a criterion in Course X, and Deduction holds one in Course Y.
    # File:  moves Deduction (row 6) under Critical Thinking.
    # Expected: the preview and the import succeed, and Deduction is moved.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_y, default_rule_profile, "b1")
    assert_preview_and_import_succeed(
        competency_taxonomy, create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}}),
    )
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "critical-thinking"


def test_siblings_do_not_block(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Analysis, a child of Critical Thinking, and Deduction hold criteria in Course X.
    # File:  moves Deduction (row 6) under Critical Thinking, beside Analysis.
    # Expected: the preview and the import succeed, and the two tags are siblings.
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["analysis"], course_x, default_rule_profile, "b1")
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    assert_preview_and_import_succeed(
        competency_taxonomy, create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}}),
    )
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "critical-thinking"
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["analysis"]) == "critical-thinking"


def test_new_tag_under_tag_with_criteria(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking holds a criterion in Course X.
    # File:  adds Argumentation (row 8) under Critical Thinking.
    # Expected: the preview and the import succeed, and Argumentation is created there.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    assert_preview_and_import_succeed(
        competency_taxonomy,
        create_file_rows_with_changes()
        + [{"id": "argumentation", "value": "Argumentation", "parent_id": "critical-thinking"}],
    )
    argumentation = Tag.objects.get(taxonomy=competency_taxonomy, value="Argumentation")
    assert get_stored_parent_identifier(argumentation) == "critical-thinking"


def test_no_tag_with_criteria_moves(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    # File:  moves Analysis (row 4) under Evaluation, renames Synthesis (row 7),
    #        and adds Induction (row 8) under Evaluation.
    # Expected: the preview and the import succeed, and the stored tags match the file.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    file_rows = create_file_rows_with_changes({
        "synthesis": {"value": "Creative Synthesis"},
        "analysis": {"parent_id": "evaluation"},
    }) + [
        {"id": "induction", "value": "Induction", "parent_id": "evaluation"},
    ]
    assert_preview_and_import_succeed(competency_taxonomy, file_rows)
    stored = {
        (tag.external_id, tag.value, tag.parent.external_id if tag.parent else None)
        for tag in Tag.objects.filter(taxonomy=competency_taxonomy).select_related("parent")
    }
    assert stored == {(row["id"], row["value"], row["parent_id"]) for row in file_rows}


def test_existing_pair_moved_to_root_clears_it(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and its child Inference hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  makes Inference (row 3) a root tag.
    # Expected: the preview and the import succeed, and Inference has no parent.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["inference"], course_x, default_rule_profile, "b1")
    assert_preview_and_import_succeed(
        competency_taxonomy, create_file_rows_with_changes({"inference": {"parent_id": None}}),
    )
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["inference"]) is None


def test_plain_taxonomy_without_criteria_passes() -> None:
    # Start: the Thinking Skills tags on a taxonomy that is not a competency taxonomy, with no criteria.
    # File:  moves Deduction (row 6) under Critical Thinking.
    # Expected: the preview and the import succeed, and Deduction is moved.
    taxonomy = Taxonomy.objects.create(name="Thinking Skills", export_id="thinking-skills")
    thinking_skills_tags = create_thinking_skills_tags_on_taxonomy(taxonomy)
    assert_preview_and_import_succeed(
        taxonomy, create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}}),
    )
    assert get_stored_parent_identifier(thinking_skills_tags["deduction"]) == "critical-thinking"


# ---------------------------------------------------------------------------------------------
# Import behavior around the check


def test_rejected_import_applies_none_of_the_file(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Deduction hold criteria in Course X.
    #        Deduction is a child of Evaluation.
    # File:  moves Deduction (row 6) under Critical Thinking and renames Synthesis (row 7).
    # Expected: the import fails with the error for row 6, and neither the tags nor the criteria change.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    file_rows = create_file_rows_with_changes({
        "deduction": {"parent_id": "critical-thinking"},
        "synthesis": {"value": "Creative Synthesis"},
    })
    criteria = CompetencyCriterion.objects.order_by("pk").values_list("pk", "group_id", "object_tag_id")
    criteria_before = list(criteria)
    success, task, _plan = reimport(competency_taxonomy, file_rows, plan_only=False)
    assert not success and task.status == TagImportTaskState.ERROR.value
    assert expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x) in task.log
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "evaluation"
    thinking_skills_tags_on_competency_taxonomy["synthesis"].refresh_from_db()
    assert thinking_skills_tags_on_competency_taxonomy["synthesis"].value == "Synthesis"
    # The same number of criteria, each with the same group and object tag.
    assert list(criteria.all()) == criteria_before


def test_criterion_added_between_preview_and_import_is_caught(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Deduction holds a criterion in Course X. Critical Thinking holds none until after the preview.
    # File:  moves Deduction (row 6) under Critical Thinking.
    # Expected: the preview succeeds; the import then fails with one error on row 6, naming
    #           Deduction and Critical Thinking in Course X.
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    file_rows = create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}})
    success, _task, _plan = reimport(competency_taxonomy, file_rows)
    assert success is True
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    assert_preview_fails_with_errors(
        competency_taxonomy,
        file_rows,
        [expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x)],
        plan_only=False,
    )
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "evaluation"


def test_allowed_move_keeps_criteria_and_blocks_no_course(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Deduction holds a criterion in Course X.
    # File:  moves Deduction (row 6) under Inference.
    # Expected: the import succeeds, the criteria are unchanged, no course is blocked for
    #           Deduction, and another criterion for it can be added in Course X.
    criterion = make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1",
    )
    criterion_count = CompetencyCriterion.objects.count()
    file_rows = create_file_rows_with_changes({"deduction": {"parent_id": "inference"}})
    success, _task, _plan = reimport(competency_taxonomy, file_rows, plan_only=False)
    assert success is True
    assert get_stored_parent_identifier(thinking_skills_tags_on_competency_taxonomy["deduction"]) == "inference"
    stored = CompetencyCriterion.objects.get(pk=criterion.pk)
    assert (stored.group_id, stored.object_tag_id) == (criterion.group_id, criterion.object_tag_id)
    assert get_blocked_courses(thinking_skills_tags_on_competency_taxonomy["deduction"]) == []
    assert CompetencyCriterion.objects.count() == criterion_count
    group = CompetencyCriteriaGroup.objects.get(pk=criterion.group_id)
    added = create_competency_criterion(group, usage_key(course_x, "b2"), course_run=course_x)
    assert added.object_tag.tag_id == thinking_skills_tags_on_competency_taxonomy["deduction"].pk


def test_unknown_parent_and_conflict_are_reported_together(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking, Deduction and Synthesis hold criteria in Course X.
    # File:  moves Deduction (row 6) under Critical Thinking and gives Synthesis (row 7)
    #        the parent metacognition, which does not exist.
    # Expected: the preview fails with two errors: the unknown parent, and Deduction
    #           with Critical Thinking in Course X.
    for identifier in ("critical-thinking", "deduction", "synthesis"):
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy[identifier], course_x, default_rule_profile, "b1",
        )
    success, _task, plan = reimport(
        competency_taxonomy,
        create_file_rows_with_changes({
            "deduction": {"parent_id": "critical-thinking"},
            "synthesis": {"parent_id": "metacognition"},
        }),
    )
    assert success is False
    messages = [str(e) for e in plan.errors]
    assert len(messages) == 2
    assert expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x) in messages
    assert len([message for message in messages if "metacognition" in message]) == 1


def test_parent_cycle_still_gets_a_complete_preview(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Synthesis hold criteria in Course X.
    # File:  moves Evaluation (row 5) under its child Deduction, making a cycle,
    #        and moves Synthesis (row 7) under Analysis.
    # Expected: the preview fails with a cycle error and the error for row 7, naming
    #           Synthesis and Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["synthesis"], course_x, default_rule_profile, "b1")
    success, _task, plan = reimport(
        competency_taxonomy,
        create_file_rows_with_changes({
            "evaluation": {"parent_id": "deduction"},
            "synthesis": {"parent_id": "analysis"},
        }),
    )
    assert success is False
    messages = [str(e) for e in plan.errors]
    assert len([message for message in messages if "creates a parent cycle" in message]) == 1
    assert expected_conflict_error_message(7, SYNTHESIS, CRITICAL_THINKING, course_x) in messages


def test_tag_with_criteria_on_a_cycle_is_skipped(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Evaluation and its child Deduction hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  moves Evaluation (row 5) under Deduction, making a cycle.
    # Expected: the preview fails with only the cycle error.
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["evaluation"], course_x, default_rule_profile, "b1")
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    success, _task, plan = reimport(
        competency_taxonomy,
        create_file_rows_with_changes({
            "evaluation": {"parent_id": "deduction"},
        }),
    )
    assert success is False
    messages = [str(e) for e in plan.errors]
    assert len(messages) == 1
    assert "creates a parent cycle" in messages[0]


def test_tag_below_a_cycle_keeps_its_conflicts(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and Synthesis hold criteria in Course X.
    # File:  moves Critical Thinking (row 2) under Evaluation and Evaluation (row 5) under
    #        Critical Thinking, making a cycle, and moves Synthesis (row 7) under Critical Thinking.
    # Expected: the preview fails with a cycle error and the error for row 7, naming
    #           Synthesis and Critical Thinking in Course X.
    make_leaf_criterion(
        thinking_skills_tags_on_competency_taxonomy["critical-thinking"], course_x, default_rule_profile, "b1",
    )
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["synthesis"], course_x, default_rule_profile, "b1")
    success, _task, plan = reimport(
        competency_taxonomy,
        create_file_rows_with_changes({
            "critical-thinking": {"parent_id": "evaluation"},
            "evaluation": {"parent_id": "critical-thinking"},
            "synthesis": {"parent_id": "critical-thinking"},
        }),
    )
    assert success is False
    messages = [str(e) for e in plan.errors]
    assert len([message for message in messages if "creates a parent cycle" in message]) == 1
    assert expected_conflict_error_message(7, SYNTHESIS, CRITICAL_THINKING, course_x) in messages


def test_nearest_ancestor_is_reported_first(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Cognitive Skills, its child Critical Thinking, and Deduction hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  moves Deduction (row 6) under Inference.
    # Expected: the preview fails with three errors in Course X, in this order: row 2, Critical
    #           Thinking with Cognitive Skills; row 6, Deduction with Critical Thinking; row 6,
    #           Deduction with Cognitive Skills.
    for identifier in ("cognitive-skills", "critical-thinking", "deduction"):
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy[identifier], course_x, default_rule_profile, "b1",
        )
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes({"deduction": {"parent_id": "inference"}}),
        [
            expected_conflict_error_message(2, CRITICAL_THINKING, COGNITIVE_SKILLS, course_x),
            expected_conflict_error_message(6, DEDUCTION, CRITICAL_THINKING, course_x),
            expected_conflict_error_message(6, DEDUCTION, COGNITIVE_SKILLS, course_x),
        ],
    )


def test_conflicts_are_reported_in_file_row_order(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking and its children Inference and Analysis hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  changes nothing.
    # Expected: the preview fails with two errors against Critical Thinking in Course X:
    #           Inference (row 3), then Analysis (row 4).
    for identifier in ("critical-thinking", "inference", "analysis"):
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy[identifier], course_x, default_rule_profile, "b1",
        )
    assert_preview_fails_with_errors(
        competency_taxonomy,
        create_file_rows_with_changes(),
        [
            expected_conflict_error_message(3, INFERENCE, CRITICAL_THINKING, course_x),
            expected_conflict_error_message(4, ("Analysis", "analysis"), CRITICAL_THINKING, course_x),
        ],
    )


def test_tags_without_a_row_are_reported_after_tags_with_one(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Critical Thinking, its child Inference, and Deduction hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  omits Inference and moves Deduction (now row 5) under Critical Thinking; replace=False
    #        keeps Inference.
    # Expected: the preview fails with two errors against Critical Thinking in Course X:
    #           Deduction (row 5), then Inference (no row number).
    for identifier in ("critical-thinking", "inference", "deduction"):
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy[identifier], course_x, default_rule_profile, "b1",
        )
    file_rows_with_deduction_moved_and_without_inference = [
        row for row in create_file_rows_with_changes({"deduction": {"parent_id": "critical-thinking"}})
        if row["id"] != "inference"
    ]
    assert_preview_fails_with_errors(
        competency_taxonomy,
        file_rows_with_deduction_moved_and_without_inference,
        [
            expected_conflict_error_message(5, DEDUCTION, CRITICAL_THINKING, course_x),
            expected_conflict_error_message(None, INFERENCE, CRITICAL_THINKING, course_x),
        ],
        replace=False,
    )


def test_tags_without_a_row_are_reported_in_key_order(
    competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Reasoning and its children Zeta and Alpha hold criteria in Course X.
    #        The criterion-creation check refuses this pair, so the test writes it directly.
    # File:  lists only Reasoning (row 1); replace=False keeps the children.
    # Expected: the preview fails with two errors against Reasoning in Course X, without row
    #           numbers: Alpha, then Zeta.
    ancestor = Tag.objects.create(taxonomy=competency_taxonomy, value="Reasoning", external_id="reasoning")
    zeta = Tag.objects.create(taxonomy=competency_taxonomy, value="Zeta", external_id="zeta", parent=ancestor)
    alpha = Tag.objects.create(taxonomy=competency_taxonomy, value="Alpha", external_id="alpha", parent=ancestor)
    for tag in (ancestor, zeta, alpha):
        make_leaf_criterion(tag, course_x, default_rule_profile, "b1")
    reasoning = ("Reasoning", "reasoning")
    assert_preview_fails_with_errors(
        competency_taxonomy,
        [{"id": "reasoning", "value": "Reasoning", "parent_id": None}],
        [
            expected_conflict_error_message(None, ("Alpha", "alpha"), reasoning, course_x),
            expected_conflict_error_message(None, ("Zeta", "zeta"), reasoning, course_x),
        ],
        replace=False,
    )


def test_validator_makes_one_query(
    thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile, django_assert_num_queries,
) -> None:
    # Start: Critical Thinking, Deduction and Synthesis hold criteria in Course X.
    # File:  moves Deduction (row 6) and Synthesis (row 7) under Critical Thinking.
    # Expected: the validator, run on the generated plan, makes exactly one query.
    for identifier in ("critical-thinking", "deduction", "synthesis"):
        make_leaf_criterion(
            thinking_skills_tags_on_competency_taxonomy[identifier], course_x, default_rule_profile, "b1",
        )
    file_rows = create_file_rows_with_changes({
        "deduction": {"parent_id": "critical-thinking"},
        "synthesis": {"parent_id": "critical-thinking"},
    })
    tag_items = [TagItem(index=index, **row) for index, row in enumerate(file_rows)]
    plan = TagImportPlan(thinking_skills_tags_on_competency_taxonomy["deduction"].taxonomy)
    plan.generate_actions(tag_items, replace=True)
    with django_assert_num_queries(1):
        validate_tag_import_competency_criteria_dominance(plan)


def test_criteria_of_another_taxonomy_are_not_read(
    competency_taxonomy, thinking_skills_tags_on_competency_taxonomy, course_x, default_rule_profile,
) -> None:
    # Start: Deduction, and Titration in a second competency taxonomy, hold criteria in Course X.
    # File:  none; the test calls the query that the validator uses for the imported taxonomy.
    # Expected: the result has Deduction only.
    other_taxonomy = CompetencyTaxonomy.objects.create(name="Lab Skills", export_id="lab-skills")
    titration = Tag.objects.create(taxonomy=other_taxonomy, value="Titration", external_id="titration")
    make_leaf_criterion(thinking_skills_tags_on_competency_taxonomy["deduction"], course_x, default_rule_profile, "b1")
    make_leaf_criterion(titration, course_x, default_rule_profile, "b1")
    deduction = thinking_skills_tags_on_competency_taxonomy["deduction"]
    assert _course_keys_by_tag_id(competency_taxonomy.pk) == {deduction.pk: {str(course_x.course_key)}}
