"""
Public API for course runs as a way to fulfill Pathway Items.

The ``pathways`` API is generic: it takes and returns fulfillment options of any registered type. This module is the
course-run specialization on top of it - building course-run options, setting an Item's course runs, and finding what a
course run counts towards.

Whether a learner passed a course run is determined by that course's own grading policy; nothing here defines grading.

None of these functions check permissions; that is up to their callers.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.db.transaction import atomic

from openedx_catalog.models_api import CourseRun

from ..pathways import api as pathways_api
from ..pathways.models import Pathway, PathwayItem, PathwayItemVersion
from .models import CourseRunFulfillmentOption

__all__ = [
    "FulfillingCourseRun",
    "build_course_run_options",
    "get_pathway_items_fulfilled_by_course_run",
    "get_pathways_containing_course_run",
    "set_course_runs_for_pathway_item",
]


@dataclass(frozen=True)
class FulfillingCourseRun:
    """
    A course run to pass, as one of the options in the author-defined list that fulfills a Pathway Item.

    Position in that list is a priority, and priority says nothing about fulfillment: fulfilling any one of an Item's
    options fulfills it. It only decides which option a learner starts on or is shown, and ``enrollment_track`` is the
    track to enroll them in if this run uses several.
    """

    course_run: CourseRun
    enrollment_track: str = ""


def build_course_run_options(
    course_runs: Iterable[FulfillingCourseRun | CourseRun],
) -> list[CourseRunFulfillmentOption]:
    """
    Build unsaved options requiring ``course_runs``, in the same order, to pass to the ``pathways`` API.

    A bare `CourseRun` is shorthand for one with no enrollment track. Nothing is saved: pass the result as the
    ``fulfillment_options`` of e.g. `create_pathway_item_and_version()`, alone or mixed with options of other types.

    ⚠️ Does not check permissions.
    """
    options = []
    for course_run in course_runs:
        spec = course_run if isinstance(course_run, FulfillingCourseRun) else FulfillingCourseRun(course_run=course_run)
        options.append(
            CourseRunFulfillmentOption(course_run=spec.course_run, enrollment_track=spec.enrollment_track),
        )
    return options


def set_course_runs_for_pathway_item(
    pathway_item: PathwayItem | PathwayItem.ID,
    /,
    course_runs: Iterable[FulfillingCourseRun | CourseRun],
    *,
    created: datetime | None = None,
    created_by: int | None = None,
) -> PathwayItemVersion:
    """
    Create the next version of a `PathwayItem`, fulfilled by exactly ``course_runs``, highest priority first.

    A shortcut for `create_next_pathway_item_version()` for Items fulfilled only by course runs. Everything else about
    the Item is kept. ``created`` defaults to now.

    Raises `ValidationError` if a run is listed twice, or if the Item's latest version lists options of other types,
    which this would drop. To edit a list that mixes types, use `create_next_pathway_item_version()`.

    ⚠️ Does not check permissions.
    """
    with atomic():
        if isinstance(pathway_item, int):
            pathway_item = pathways_api.get_pathway_item(pathway_item)
        # The latest version, not the draft: that is what the next version follows, even if the draft was deleted.
        latest_version = pathway_item.versioning.latest
        current_options = []
        if latest_version is not None:
            assert isinstance(latest_version, PathwayItemVersion)
            current_options = pathways_api.get_fulfillment_options_for_item_version(latest_version)
        if any(not isinstance(option, CourseRunFulfillmentOption) for option in current_options):
            raise ValidationError(
                f'Pathway Item "{pathway_item.item_code}" has fulfillment options other than course runs, which this '
                "would drop. Use create_next_pathway_item_version() to edit them."
            )
        return pathways_api.create_next_pathway_item_version(
            pathway_item,
            fulfillment_options=build_course_run_options(course_runs),
            created=created,
            created_by=created_by,
        )


def get_pathway_items_fulfilled_by_course_run(
    course_run: CourseRun | CourseRun.ID,
    *,
    published: bool,
) -> QuerySet[PathwayItem]:
    """
    Get the Items whose draft or published version lists this course run, i.e. that passing it would fulfill.

    It answers for the whole site; narrowing to one learner's Pathways is the caller's job.

    ⚠️ Does not check permissions.
    """
    course_run_id = course_run.id if isinstance(course_run, CourseRun) else course_run
    return pathways_api.get_pathway_items_with_fulfillment_options(
        CourseRunFulfillmentOption.objects.filter(course_run_id=course_run_id),
        published=published,
    )


def get_pathways_containing_course_run(
    course_run: CourseRun | CourseRun.ID,
    *,
    published: bool,
) -> QuerySet[Pathway]:
    """
    Get the Pathways whose draft or published definition this course run counts towards.

    Items are never shared between Pathways, but course runs are, so one run may count towards several Pathways through
    different Items. Narrow the result to the Pathways a learner is enrolled in, then find their Items with
    `get_pathway_items_fulfilled_by_course_run()`.

    Both the Pathway and its Items are resolved in the requested state, so an Item that is no longer listed in the
    Pathway's version, or whose version no longer lists the run, doesn't count, even though the Item still belongs to
    the Pathway.

    ⚠️ Does not check permissions.
    """
    course_run_id = course_run.id if isinstance(course_run, CourseRun) else course_run
    return pathways_api.get_pathways_with_fulfillment_options(
        CourseRunFulfillmentOption.objects.filter(course_run_id=course_run_id),
        published=published,
    )
