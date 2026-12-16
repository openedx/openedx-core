"""
Tests of the course-run API for Pathways: passing a course run as a way to fulfill a Pathway Item.
"""
# mypy: disable-error-code="misc"
# (Ignore 'Unexpected attribute "org_code" for model "CatalogCourse"' until
#  https://github.com/typeddjango/django-stubs/issues/1034 is fixed.)

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from opaque_keys.edx.locator import CourseLocator

from openedx_catalog.models import CatalogCourse, CourseRun
from openedx_content.applets.publishing import api as publishing_api
from openedx_learning import api as learning_api
from openedx_learning.models_api import CourseRunFulfillmentOption, PathwayItemVersion
from tests.test_django_app.models import TestFulfillmentOption

from ..pathways.test_api import PathwaysTestCase, labels


class CourseRunTestCase(PathwaysTestCase):
    """
    Base class adding some course runs, of two catalog courses, to a Pathway to list them in.
    """

    run_a1: CourseRun
    run_a2: CourseRun
    run_b1: CourseRun

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        course_a = CatalogCourse.objects.create(org_code="Org1", course_code="CourseA")
        course_b = CatalogCourse.objects.create(org_code="Org1", course_code="CourseB")
        cls.run_a1 = cls._make_run(course_a, "2026")
        cls.run_a2 = cls._make_run(course_a, "2025")
        cls.run_b1 = cls._make_run(course_b, "2026")

    @classmethod
    def _make_run(cls, catalog_course: CatalogCourse, run_code: str) -> CourseRun:
        """Create a CourseRun of the given catalog course."""
        return CourseRun.objects.create(
            catalog_course=catalog_course,
            run_code=run_code,
            course_key=CourseLocator(
                org=catalog_course.org_code,
                course=catalog_course.course_code,
                run=run_code,
            ),
        )

    def create_item_with_runs(self, item_code: str, course_runs=(), **kwargs):
        """Helper to create an Item fulfilled by ``course_runs``, in priority order."""
        return self.create_item(
            item_code, fulfillment_options=learning_api.build_course_run_options(course_runs), **kwargs
        )

    @staticmethod
    def course_runs(item_version: PathwayItemVersion) -> list[CourseRun]:
        """The runs of an Item version's options, in priority order. Every option is a course run here."""
        runs = []
        for option in item_version.fulfillment_options.all():  # type: ignore
            concrete = option.get_concrete_option()
            assert isinstance(concrete, CourseRunFulfillmentOption)
            runs.append(concrete.course_run)
        return runs


class CourseRunOptionsTest(CourseRunTestCase):
    """
    Listing course runs as the options that fulfill an Item.
    """

    def test_an_item_can_list_runs_of_different_catalog_courses(self):
        """
        Passing any one of the listed runs fulfills the Item, and the list is explicit rather than "any run of this
        catalog course".
        """
        item, _version = self.create_item_with_runs(
            "item-1",
            [
                learning_api.FulfillingCourseRun(course_run=self.run_a1, enrollment_track="verified"),
                self.run_a2,
                self.run_b1,
            ],
        )
        options = learning_api.get_fulfillment_options_for_item(item, published=False)
        assert all(isinstance(option, CourseRunFulfillmentOption) for option in options)
        assert [option.course_run for option in options] == [self.run_a1, self.run_a2, self.run_b1]
        assert [option.enrollment_track for option in options] == ["verified", "", ""]
        assert [option.fulfillment_type_code for option in options] == ["course_run"] * 3

    def test_building_options_saves_nothing(self):
        options = learning_api.build_course_run_options([self.run_a1])
        assert [option.course_run for option in options] == [self.run_a1]
        assert options[0].pk is None
        assert not CourseRunFulfillmentOption.objects.exists()

    def test_every_run_may_carry_an_enrollment_track(self):
        """The track belongs to the run, not to its priority: a learner may be enrolled in any of them."""
        _item, version = self.create_item_with_runs(
            "item-1",
            [
                learning_api.FulfillingCourseRun(course_run=self.run_a1, enrollment_track="verified"),
                learning_api.FulfillingCourseRun(course_run=self.run_a2, enrollment_track="audit"),
            ],
        )
        options = version.fulfillment_options.all()
        assert [option.get_concrete_option().enrollment_track for option in options] == ["verified", "audit"]

    def test_the_preferred_option_is_the_run_to_enroll_in(self):
        _item, version = self.create_item_with_runs("item-1", [self.run_a2, self.run_a1])
        preferred = version.preferred_fulfillment_option
        assert isinstance(preferred, CourseRunFulfillmentOption)
        assert preferred.course_run == self.run_a2

    def test_a_run_cannot_be_listed_twice(self):
        """The database can't enforce this, because the run and the Item version live on different tables."""
        with pytest.raises(ValidationError):
            self.create_item_with_runs("item-1", [self.run_a1, self.run_a1])

    def test_a_run_cannot_be_listed_twice_even_with_different_tracks(self):
        with pytest.raises(ValidationError):
            self.create_item_with_runs(
                "item-1",
                [
                    learning_api.FulfillingCourseRun(course_run=self.run_a1, enrollment_track="verified"),
                    learning_api.FulfillingCourseRun(course_run=self.run_a1, enrollment_track="audit"),
                ],
            )

    def test_next_item_version_keeps_the_runs_by_default(self):
        item, _v1 = self.create_item_with_runs(
            "item-1",
            [learning_api.FulfillingCourseRun(course_run=self.run_a1, enrollment_track="verified"), self.run_a2],
        )
        v2 = learning_api.create_next_pathway_item_version(item, title="Renamed", created=self.now)
        assert self.course_runs(v2) == [self.run_a1, self.run_a2]
        assert v2.preferred_fulfillment_option.enrollment_track == "verified"

    def test_course_runs_can_be_mixed_with_other_types(self):
        """Priority is one order across every type of option."""
        item, _version = self.create_item(
            "item-1",
            fulfillment_options=[
                *learning_api.build_course_run_options([self.run_a1]),
                *labels("a"),
                *learning_api.build_course_run_options([self.run_b1]),
            ],
        )
        options = learning_api.get_fulfillment_options_for_item(item, published=False)
        assert [type(option) for option in options] == [
            CourseRunFulfillmentOption,
            TestFulfillmentOption,
            CourseRunFulfillmentOption,
        ]
        assert [option.order_num for option in options] == [0, 1, 2]

    def test_reading_options_costs_one_query(self):
        """The runs are fetched along with the options, rather than with a query per option."""
        item, _v1 = self.create_item_with_runs("item-1", [self.run_a1, self.run_a2, self.run_b1])
        item = learning_api.get_pathway_item(item.id)
        _draft = item.versioning.draft  # Not what this test is about.

        with self.assertNumQueries(1):
            options = learning_api.get_fulfillment_options_for_item(item, published=False)
            assert [option.course_run for option in options] == [self.run_a1, self.run_a2, self.run_b1]


class SetCourseRunsTest(CourseRunTestCase):
    """
    `set_course_runs_for_pathway_item()`, the shortcut for Items fulfilled only by course runs.
    """

    def test_reprioritizing_runs_creates_a_new_item_version(self):
        """
        Giving a learner who failed the old run another attempt means putting a newer run first, in a new version.
        """
        item, v1 = self.create_item_with_runs("item-1", [self.run_a2, self.run_a1], title="Item")
        v2 = learning_api.set_course_runs_for_pathway_item(item, [self.run_a1, self.run_a2], created=self.now)

        assert v2.version_num == 2
        assert v2.title == "Item"
        assert self.course_runs(v1) == [self.run_a2, self.run_a1]
        assert self.course_runs(v2) == [self.run_a1, self.run_a2]

    def test_by_item_id_with_tracks(self):
        item, _v1 = self.create_item_with_runs("item-1", [self.run_a1])
        v2 = learning_api.set_course_runs_for_pathway_item(
            item.id,
            [learning_api.FulfillingCourseRun(course_run=self.run_b1, enrollment_track="verified")],
            created=self.now,
        )
        assert self.course_runs(v2) == [self.run_b1]
        assert v2.preferred_fulfillment_option.enrollment_track == "verified"

    def test_a_run_cannot_be_listed_twice(self):
        item, v1 = self.create_item_with_runs("item-1", [self.run_a1])
        with pytest.raises(ValidationError):
            learning_api.set_course_runs_for_pathway_item(item, [self.run_a2, self.run_a2], created=self.now)
        assert learning_api.get_pathway_item(item.id).versioning.latest == v1

    def test_options_of_other_types_are_not_dropped(self):
        """To change a list that mixes types, the caller has to say what happens to the other options."""
        item, v1 = self.create_item(
            "item-1",
            fulfillment_options=[*learning_api.build_course_run_options([self.run_a1]), *labels("a")],
        )
        with pytest.raises(ValidationError):
            learning_api.set_course_runs_for_pathway_item(item, [self.run_a2], created=self.now)
        assert learning_api.get_pathway_item(item.id).versioning.latest == v1

    def test_options_of_other_types_are_not_dropped_even_without_a_draft(self):
        """The next version follows the latest one, so that is what's checked, even once the draft was deleted."""
        item, v1 = self.create_item(
            "item-1",
            fulfillment_options=[*learning_api.build_course_run_options([self.run_a1]), *labels("a")],
        )
        publishing_api.soft_delete_draft(item.id)

        with pytest.raises(ValidationError):
            learning_api.set_course_runs_for_pathway_item(item.id, [self.run_a2], created=self.now)
        assert learning_api.get_pathway_item(item.id).versioning.latest == v1


class CourseRunQueriesTest(CourseRunTestCase):
    """
    Finding what a course run counts towards.
    """

    def test_one_run_can_fulfill_several_items(self):
        """
        Each Item is fulfilled independently; the overlap is resolved at this layer and never leaks up to the Pathway.
        """
        item_1, _ = self.create_item_with_runs("item-1", [self.run_a1])
        item_2, _ = self.create_item_with_runs("item-2", [self.run_a1, self.run_b1])
        self.set_items([item_1, item_2])
        self.publish()

        fulfilled = learning_api.get_pathway_items_fulfilled_by_course_run(self.run_a1, published=True)
        assert set(fulfilled) == {item_1, item_2}

    def test_run_that_fulfills_nothing(self):
        item_1, _ = self.create_item_with_runs("item-1", [self.run_a1])
        self.set_items([item_1])
        self.publish()

        assert not learning_api.get_pathway_items_fulfilled_by_course_run(self.run_b1, published=True).exists()

    def test_draft_only_changes_are_invisible_to_the_published_query(self):
        """
        An author can revise an Item repeatedly; only the published result should reach learners.
        """
        item_1, _ = self.create_item_with_runs("item-1", [self.run_a1])
        self.set_items([item_1])
        self.publish()

        learning_api.set_course_runs_for_pathway_item(item_1, [self.run_a1, self.run_b1], created=self.now)
        published = learning_api.get_pathway_items_fulfilled_by_course_run(self.run_b1, published=True)
        draft = learning_api.get_pathway_items_fulfilled_by_course_run(self.run_b1.id, published=False)
        assert not published.exists()
        assert set(draft) == {item_1}

    def test_a_run_can_count_towards_several_pathways(self):
        """
        Items are never shared, but course runs are: one run can count towards several Pathways through different
        Items.
        """
        other = self.create_pathway("Stats")
        item_1, _ = self.create_item_with_runs("item-1", [self.run_a1])
        item_2, _ = self.create_item_with_runs("item-2", [self.run_b1])
        item_3, _ = self.create_item_with_runs("item-3", [self.run_a1], pathway=other)
        self.set_items([item_1, item_2])
        self.set_items([item_3], pathway=other)
        self.publish()
        self.publish(other)

        def containing(course_run):
            return set(learning_api.get_pathways_containing_course_run(course_run, published=True))

        assert containing(self.run_a1) == {self.pathway, other}
        assert containing(self.run_b1.id) == {self.pathway}
        assert not containing(self.run_a2)

    def test_an_item_dropped_from_the_pathway_no_longer_counts(self):
        item_1, _ = self.create_item_with_runs("item-1", [self.run_a1])
        self.set_items([item_1])
        self.publish()

        self.set_items([])
        assert set(learning_api.get_pathways_containing_course_run(self.run_a1, published=True)) == {self.pathway}
        assert not learning_api.get_pathways_containing_course_run(self.run_a1, published=False).exists()
