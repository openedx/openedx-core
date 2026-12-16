"""
CourseRun model
"""

import logging
from typing import NewType

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F
from django.db.models.functions import Length, Lower, StrIndex
from django.db.models.lookups import GreaterThan
from django.utils.translation import gettext_lazy as _
from opaque_keys import InvalidKeyError
from opaque_keys.edx.django.models import CourseKeyField
from opaque_keys.edx.keys import CourseKey
from opaque_keys.edx.locator import CourseLocator

from openedx_django_lib.fields import TypedBigAutoField, case_insensitive_char_field, case_sensitive_char_field
from openedx_django_lib.validators import validate_utc_datetime

from .catalog_course import CatalogCourse

log = logging.getLogger(__name__)

# Make 'length' available for CHECK constraints. OK if this is called multiple times.
models.CharField.register_lookup(Length)


class CourseRun(models.Model):
    """
    The principal canonical model for courses (course runs).

    This is a NEW model (as of 2026). Going forward:
    Anytime you need to reference a course [run] in a django model, you should
    do so by creating a foreign key to this model. However, any APIs or events
    should always identify courses by their full string course key
    ("course-v1:...") and never expose the integer primary key of this model.

    Note: throughout the system, we often abbreviate "course run" as just
    "course", so the two terms are often interchangeable. The _set_ of runs of
    a given course should always be called a "catalog course" in the code to
    avoid ambiguity. That is, a "catalog course" (e.g. "Math 100") is comprised
    of one or more "course runs" (e.g. "Math 100 2025Fall", "Math 100
    2026Spring"), and we generally refer to those course runs as "courses". Most
    parts of the Open edX system only need to know/care about course runs, not
    catalog courses.

    ⚠️ `CourseRun`s (this model) may exist as marketing/enrollment placeholders
    for courses that do not yet otherwise exist (do not yet have content). So
    in general, you should not assume that any related models/content exist just
    because the `CourseRun` exists.

    `CourseRun` is NOT a generic model for a learning context; this model only
    represents courses and never represents content libraries, pathways, etc.

    Existing related models:
    - This `CourseRun` model should generally be 1:1 with `CourseOverview`;
      however, `CourseOverview` has a number of design issues so we intend to
      slowly transition all use cases to this new model. (In particular,
      `CourseOverview` uses very large string primary keys; has way too many
      fields; and has weird magic behavior when some fields are accessed).
        * Do not assume that `CourseOverview` exists just because `CourseRun`
          exists, nor that `CourseOverview` can be created from a `CourseRun`
          alone.
    - For modulestore courses (in MongoDB), there is a 1:1 relationship to
      `SplitModulestoreCourseIndex`, if content exists, but this relationship
      should only be used for very low-level code, and we intend to delete it in
      the future as content is migrated to Learning Core.

    Future related models:
    - In the future, course metadata should be attached via a series of models,
      like `CourseSchedule`, `CourseGradingPolicy`, `CourseEnrollmentOptions`,
      `CourseMode`, `CoursePricing`, etc. Each of these models may be part of
      this catalog app or other apps. They should either be versioned using
      `PublishableEntity` or use the `HistoricalRecords()` history from
      `django-simple-history` to preserve a record of all changes.
    - This app is deliberately not aware of content. The mapping from a course
      run to its content (a Learning Package and/or an OutlineRoot container in
      `openedx_content`) is maintained on the `openedx_content` side, never as a
      field on this model. See docs/openedx_catalog/decisions/0001.
    """

    CourseRunID = NewType("CourseRunID", int)
    type ID = CourseRunID

    class IDField(TypedBigAutoField[ID]):  # Boilerplate for fully-typed ID field.
        pass

    # Use this field for relationships within the database:
    id = IDField(
        primary_key=True,
        verbose_name=_("Primary Key"),
        help_text=_("The internal database ID for this course. Should not be exposed to users nor in APIs."),
        editable=False,
    )
    # django-stubs >= 6.1.3 ignores opaque-keys' `_pyi_private_*` field type hints, so declare them explicitly.
    # The course_key field is never None when read from the database; it _may_ be None temporarily when instantiating a
    # new CourseRun() instance, before `clean()` has been called, but it's not worth declaring that in the typing.
    course_key: "models.Field[CourseKey | str | None, CourseKey]" = CourseKeyField(
        case_sensitive=True,
        db_index=True,
        verbose_name=_("Course Key"),
        help_text=_("The main identifier for this course. Includes the org, course code, and run."),
        editable=False,
        # This column must be unique, but we don't specify 'unique=True' here because we have an even stronger "case
        # insensitively unique" constraint applied to this field below in Meta.constraints.
    )
    # The catalog course stores the 'org' and 'course_code' fields, which must match the ones in the course key.
    # Note: there is no need to load this relationship to get 'org' or 'course_code'; get them from `course_key`
    # instead.
    catalog_course = models.ForeignKey(
        CatalogCourse,
        on_delete=models.PROTECT,
        null=False,
        related_name="runs",
    )
    run_code = case_sensitive_char_field(
        # This is case sensitive for simplicity and better validation/constraints, but we have constraints that will
        # prevent duplicate courses with similar runs that differ only in case.
        max_length=128,
        blank=False,
        null=False,
        help_text=_('The code that identifies this particular run of the course, e.g. "2026", "2026Fall" or "2T2026"'),
    )
    # When this course run was first created. We don't track "modified" as this model should be basically immutable,
    # and the only field that may ever change is "title"; we also don't want people to think that the "modified" time
    # reflects when edits were last made to the course.
    created = models.DateTimeField(
        auto_now_add=True,
        validators=[validate_utc_datetime],
        editable=False,
    )
    title = case_insensitive_char_field(
        max_length=255,
        blank=True,  # Only allowed to be blank temporarily when creating a new instance in the Django admin form
        help_text=_(
            'The full title (display name) of this course. e.g. "Introduction to Calculus". '
            "This is required and will override the title of the catalog course. "
            "Leave blank to use the same title as the catalog course. "
        ),
    )

    # 🛑 Avoid adding additional fields here. This model will likely be loaded a lot, so we want to keep it small. Most
    #    course-level configuration should be stored on dedicated models like CourseSchedule with a relationship to
    #    this one.

    @property
    @admin.display(ordering="catalog_course__org__short_name")
    def org_code(self) -> str:
        """
        Get the org code (Organization short_name) of this course, e.g. "MITx"

        ⚠️ This may differ in case (capitalization) from the related
        Organization model's `short_name`, especially with old course runs from
        before the Organization model was introduced.
        """
        # This is not just called 'org' to distinguish it from loading the whole Organization model.
        # Note: 'self.catalog_course.org.short_name' may require a JOIN/query, but self.course_key.org does not.
        assert self.course_key is not None
        assert self.course_key.org is not None
        return self.course_key.org

    @property
    @admin.display(ordering="catalog_course__course_code")
    def course_code(self) -> str:
        """Get the course code/number of this course, e.g. "Math100" """
        # Note: 'self.catalog_course.course_code' may require a JOIN/query, but self.course_key.course does not.
        assert self.course_key is not None
        assert self.course_key.course is not None
        return self.course_key.course

    # Do we want mix in SoftDeletableModel from django-model-utils to make courses soft deletable?

    # 🛑 Do not add a relationship to LearningPackage, OutlineRoot, or any other
    #    `openedx_content` model here. The catalog app is not aware of content;
    #    `openedx_content` holds the table that maps a CourseRun to its content
    #    (see docs/openedx_catalog/decisions/0001). For now, if the content
    #    exists, it will be in modulestore instead (you can get the
    #    `SplitModulestoreCourseIndex` using TODO: define API method).

    def clean(self):
        """Defaults and validation of model fields"""
        if self.catalog_course and not self.title:
            # For convenience, when creating a CourseRun, if the title is blank, copy it from the catalog course
            self.title = self.catalog_course.title
        if not self.course_key:
            # For now we can assume that the course key is going to be a CourseLocator, so generate it if missing.
            try:
                self.course_key = CourseLocator(
                    org=self.catalog_course.org_code,
                    course=self.catalog_course.course_code,
                    run=self.run_code,
                )
            except InvalidKeyError as exc:
                raise ValidationError("Could not generate a valid course_key.") from exc

        if self.catalog_course.org.short_name != self.course_key.org:
            correct_short_name = self.catalog_course.org.short_name
            if correct_short_name.lower() == self.course_key.org.lower():
                log.warning(
                    'Course run "%s" does not match case of its org short_name "%s"',
                    self.course_key,
                    correct_short_name,
                )
            else:
                raise ValidationError("The CatalogCourse 'org' field should match the org in the 'course_key'.")

        if self.catalog_course.course_code != self.course_key.course:
            raise ValidationError("The CatalogCourse 'course_code' field should match the course in the 'course_key'.")

        if self.run_code != self.course_key.run:
            # We also have a database constraint that tries to enforce this, but is a bit simplistic.
            raise ValidationError("The CourseRun 'run_code' field should match the run in the 'course_key'.")

        super().clean()

    def save(self, *args, **kwargs):
        """Save the model, with defaults and validation."""
        # Ensure that we run the validations/defaults defined in clean().
        # But don't validate_unique(); it just runs extra queries and the database enforces it anyways.
        self.full_clean(validate_unique=False, validate_constraints=False)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.title} ({self.org_code} {self.course_code} {self.run_code})"

    class Meta:
        verbose_name = _("Course Run")
        verbose_name_plural = _("Course Runs")
        ordering = ("-created",)
        constraints = [
            # catalog_course (org+course_code) and run must be unique together:
            models.UniqueConstraint(
                "catalog_course",
                "run_code",
                name="oex_catalog_courserun_catalog_course_run_code_uniq",
                # With one unfortunate exception: CCX courses all have the same org, code, and run exactly:
                condition=~models.Q(course_key__startswith="ccx"),
            ),
            # course_key is case-sensitively unique but we also want it to be case-insensitively unique:
            models.UniqueConstraint(Lower("course_key"), name="oex_catalog_courserun_course_key_ci"),
            # Enforce at the DB level that these required fields are not blank:
            models.CheckConstraint(
                condition=models.Q(run_code__length__gt=0), name="oex_catalog_courserun_run_code_not_blank"
            ),
            models.CheckConstraint(
                condition=models.Q(title__length__gt=0), name="oex_catalog_courserun_title_not_blank"
            ),
            # Enforce at the DB level that the "run_code" field value appears in the course key:
            models.CheckConstraint(
                condition=GreaterThan(StrIndex("course_key", F("run_code")), 0),
                # The following check condition (ends with "+run") is even stronger, but doesn't work with CCX keys
                # like "ccx-v1:org+code+run+ccx@1" which we also need to support.
                #   condition=Exact(Right("course_key", Length("run_code") + 1), Concat(models.Value("+"), "run_code")),
                name="oex_catalog_courserun_course_key_run_code_match_exactly",
                violation_error_message=_("The CourseRun 'run_code' field should match the run in the 'course_key'."),
            ),
        ]
