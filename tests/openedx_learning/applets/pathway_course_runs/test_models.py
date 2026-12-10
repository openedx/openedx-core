"""
Tests of the database-level guarantees the course-run option model makes.
"""

from __future__ import annotations

import pytest
from django.db import transaction
from django.db.models import RestrictedError

from openedx_learning import api as learning_api

from .test_api import CourseRunTestCase


class CourseRunFulfillmentOptionTest(CourseRunTestCase):
    """
    Constraints on course-run options.
    """

    def test_a_run_in_use_cannot_be_deleted(self):
        """RESTRICT, so a run can't vanish out of an Item's list of options."""
        self.create_item_with_runs("item-1", [self.run_a1])
        with pytest.raises(RestrictedError), transaction.atomic():
            self.run_a1.delete()

    def test_string_representation(self):
        """A course-run option reads as the run it lists, and its enrollment track if it has one."""
        _item, version = self.create_item_with_runs(
            "item-1",
            [self.run_a1, learning_api.FulfillingCourseRun(course_run=self.run_a2, enrollment_track="verified")],
        )
        options = [option.get_concrete_option() for option in version.fulfillment_options.all()]
        assert [str(option) for option in options] == [str(self.run_a1), f"{self.run_a2} (verified)"]
