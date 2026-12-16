"""
Models for passing a course run as a way to fulfill a Pathway Item.

This is one concrete type of :class:`~openedx_learning.applets.pathways.models.FulfillmentOption`, plugged in the same
way any other type would be. The ``pathways`` applet knows nothing about it.
"""

from __future__ import annotations

from collections import Counter
from typing import override

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from openedx_catalog.models_api import CourseRun
from openedx_django_lib.fields import case_sensitive_char_field

from ..pathways.models import FulfillmentOption

__all__ = [
    "CourseRunFulfillmentOption",
]


@FulfillmentOption.register_subclass
class CourseRunFulfillmentOption(FulfillmentOption):
    """
    A :class:`~openedx_learning.applets.pathways.models.FulfillmentOption` met by passing a course run.

    An Item's course runs may belong to different catalog courses. They are listed explicitly, rather than as "any run
    of this catalog course", because we don't necessarily want every older run of a course to count. The cost is that
    authors must update the list by hand when new runs are created. Adding a newer run ahead of an older one is how an
    author gives a learner who failed the older run another attempt.

    "Passing" is determined by each course's own grading policy. Pathways define no grading of their own.

    A run is listed at most once per Item version, so that its priority is unambiguous. The database can't enforce that,
    because the run lives on this table and the version on :class:`FulfillmentOption`'s, so `validate_options()` does.

    .. no_pii:
    """

    type_code = "course_run"
    select_related_fields = ("course_run",)

    fulfillment_option = models.OneToOneField(
        FulfillmentOption,
        on_delete=models.CASCADE,
        parent_link=True,
        primary_key=True,
        related_name="course_run_option",
    )
    course_run = models.ForeignKey(
        CourseRun,
        on_delete=models.RESTRICT,
        related_name="+",
    )
    enrollment_track = case_sensitive_char_field(
        max_length=100,
        blank=True,
        default="",
        help_text=_(
            "If this run uses multiple enrollment tracks, the track to enroll the learner in. Leave blank otherwise."
        ),
    )

    @override
    @classmethod
    def validate_options(cls, options: list[CourseRunFulfillmentOption]) -> None:
        """
        Reject a run listed twice, which would make its priority ambiguous.
        """
        counts = Counter(option.course_run_id for option in options)  # type: ignore[attr-defined]
        for option in options:
            if counts[option.course_run_id] > 1:  # type: ignore[attr-defined]
                raise ValidationError(
                    f'Course run "{option.course_run}" is listed more than once for this Pathway Item.'
                )

    def __str__(self) -> str:
        if self.enrollment_track:
            return f"{self.course_run} ({self.enrollment_track})"
        return str(self.course_run)

    class Meta:  # type: ignore
        verbose_name = _("Course Run Fulfillment Option")
        verbose_name_plural = _("Course Run Fulfillment Options")
        # The priority order is inherited from FulfillmentOption.
