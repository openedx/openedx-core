"""
Value objects passed across the CBE applet's public API boundary.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal


@dataclass(frozen=True, kw_only=True, slots=True)
class GradedObjectScore:
    """
    One learner's final, override-adjusted fraction earned on one graded object.

    ``fraction`` is the caller's final answer for how much of ``object_id`` this learner earned;
    this library cannot detect whether an override was already folded into it. Leave an object
    worth zero possible points out of the list entirely rather than passing it with a
    ``Decimal("0")`` fraction, since it has no meaningful fraction to evaluate. ``Decimal("0")``
    itself is a valid, meaningful input: it means the learner attempted the object and earned
    nothing on it.

    ``fraction`` must be built from a string or from ``Decimal`` arithmetic, never from a
    ``float``: ``Decimal(0.7)`` is a ``Decimal`` instance, so it passes this class's own type
    check, but its value is ``0.69999999999999995559...``, not ``0.7``.
    """

    object_id: str
    fraction: Decimal

    def __post_init__(self) -> None:
        """Enforce this class's type and range contract once, at construction time."""
        if not isinstance(self.fraction, Decimal):
            raise TypeError(f"fraction must be a Decimal, not {type(self.fraction)!r}")
        # is_finite() must run first: 0 <= Decimal("NaN") raises decimal.InvalidOperation, not
        # ValueError, so checking finiteness first is what makes every invalid input, including
        # NaN and Infinity, actually raise the documented ValueError.
        if not self.fraction.is_finite() or not 0 <= self.fraction <= 1:
            raise ValueError(f"fraction must be finite and between 0 and 1 inclusive, not {self.fraction!r}")


@dataclass(frozen=True, kw_only=True, slots=True)
class CompetencyCriteriaCopyResult:
    """
    How many rows :func:`copy_competency_criteria_for_course_rerun` created.

    UNSTABLE: the criteria-authoring family is incomplete, so this shape may change without a deprecation cycle.
    """

    groups_created: int
    criteria_created: int


@dataclass(frozen=True, kw_only=True, slots=True)
class CriterionDeletionResult:
    """
    The outcome of removing a CompetencyCriterion: whether its row was hard-deleted or archived.

    UNSTABLE: the criteria-authoring family is incomplete, so this shape may change without a
    deprecation cycle.
    """

    id: int
    archived: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class GroupDeletionResult:
    """
    The outcome of removing a CompetencyCriteriaGroup subtree: hard-deleted or archived, with counts.

    The counts cover the target subtree only: ``cascaded_group_count`` counts the target's descendant
    groups, not the target itself and not the ancestors the removal cascaded to, and
    ``cascaded_criteria_count`` is the number of criteria in the subtree.

    UNSTABLE: the criteria-authoring family is incomplete, so this shape may change without a
    deprecation cycle.
    """

    id: int
    archived: bool
    cascaded_group_count: int
    cascaded_criteria_count: int


@dataclass(frozen=True, kw_only=True, slots=True)
class EffectiveRule:
    """
    The mastery rule a CompetencyCriterion is graded against, and where it comes from.

    ``source`` is ``"profile"`` when the rule is read from the criterion's CompetencyRuleProfile, in
    which case ``rule_profile_id`` names that profile, or ``"override"`` when the criterion carries its
    own rule, in which case ``rule_profile_id`` is None. A profile-sourced rule changes whenever its
    profile's rule changes, with no write to the criterion row.

    ``rule_payload`` is the stored payload itself, not a copy, so it is typed as a read-only
    ``Mapping``: writing to it would change the profile or criterion it was read from.

    UNSTABLE: the rule types and the scopes a profile may resolve from are still growing (ADR-0002),
    so this shape may change without a deprecation cycle.
    """

    rule_type: str
    rule_payload: Mapping[str, Any]
    source: Literal["profile", "override"]
    rule_profile_id: int | None
