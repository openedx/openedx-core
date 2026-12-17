"""Shared fixtures for the CBE test modules: schema, deletion, tree-integration, status, and REST tests."""
from collections.abc import Callable, Iterator
from datetime import datetime, timezone

import pytest
import rules
from celery import current_app  # type: ignore[import]
from django.contrib.auth import get_user_model
from organizations.api import ensure_organization
from organizations.models import Organization
from rest_framework.test import APIClient
from rules.permissions import permissions as rule_permissions

from openedx_catalog.models import CatalogCourse, CourseRun
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyMasteryStatus,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    MasteryStatus,
    RuleType,
)
from openedx_tagging.models import ObjectTag, Tag

from .utils import make_criterion

CHANGE_OBJECTTAG_OBJECTID = "oel_tagging.change_objecttag_objectid"


@pytest.fixture(autouse=True)
def _celery_task_always_eager() -> Iterator[None]:
    """
    Run Celery tasks synchronously, so the CONTENT_OBJECT_ASSOCIATIONS_CHANGED task that a committed write queues
    needs no broker. This matters for the transactional tests, where the commit really happens.
    """
    current_app.conf.task_always_eager = True
    yield
    current_app.conf.task_always_eager = False


@pytest.fixture(name="organization")
def _organization() -> Organization:
    """An Organization for use as a scope in these tests."""
    ensure_organization("Org1")
    return Organization.objects.get(short_name="Org1")


@pytest.fixture(name="organization2")
def _organization2() -> Organization:
    """A second Organization, distinct from `organization`, for use as a scope in these tests."""
    ensure_organization("Org2")
    return Organization.objects.get(short_name="Org2")


@pytest.fixture(name="course_run")
def _course_run(organization: Organization) -> CourseRun:
    """A CourseRun for use as a scope in these tests."""
    catalog_course = CatalogCourse.objects.create(org=organization, course_code="Python100")
    return CourseRun.objects.create(catalog_course=catalog_course, run_code="Fall2026")


@pytest.fixture(name="competency_taxonomy")
def _competency_taxonomy() -> CompetencyTaxonomy:
    """A CompetencyTaxonomy for use as a scope, and as the home taxonomy for `tag`."""
    return CompetencyTaxonomy.objects.create(name="Nursing", export_id="nursing-v1")


@pytest.fixture(name="tag")
def _tag(competency_taxonomy: CompetencyTaxonomy) -> Tag:
    """A Tag, from `competency_taxonomy`, for use as the competency a criteria tree evaluates."""
    return Tag.objects.create(taxonomy=competency_taxonomy, value="Writing Poetry")


@pytest.fixture(name="object_tag")
def _object_tag(competency_taxonomy: CompetencyTaxonomy, tag: Tag) -> ObjectTag:
    """An ObjectTag associating `tag` with a made-up content object, a criterion's target."""
    return ObjectTag.objects.create(
        object_id="block-v1:Org1+Python100+Fall2026+problem+p1",
        taxonomy=competency_taxonomy,
        tag=tag,
    )


@pytest.fixture(name="group")
def _group(tag: Tag) -> CompetencyCriteriaGroup:
    """A root CompetencyCriteriaGroup for `tag`, for use as a criterion's parent group."""
    return CompetencyCriteriaGroup.objects.create(tag=tag)


@pytest.fixture(name="default_rule_profile")
def _default_rule_profile() -> CompetencyRuleProfile:
    """The system-default CompetencyRuleProfile seeded by migration 0005."""
    return CompetencyRuleProfile.objects.get(
        organization__isnull=True,
        course__isnull=True,
        competency_taxonomy__isnull=True,
    )


@pytest.fixture(name="criterion")
def _criterion(
    group: CompetencyCriteriaGroup, object_tag: ObjectTag, default_rule_profile: CompetencyRuleProfile
) -> CompetencyCriterion:
    """A leaf CompetencyCriterion directly under the root `group`, using the seeded default profile."""
    return make_criterion(group=group, object_tag=object_tag, rule_profile=default_rule_profile)


@pytest.fixture(name="migration_seed_rows")
def _migration_seed_rows() -> None:
    """Recreate the rows migrations 0005 and 0009 seed, which a transactional test's flush deletes."""
    labels = {
        MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED: "AttemptedNotDemonstrated",
        MasteryStatus.PARTIALLY_ATTEMPTED: "PartiallyAttempted",
        MasteryStatus.DEMONSTRATED: "Demonstrated",
    }
    for status, label in labels.items():
        CompetencyMasteryStatus.objects.get_or_create(id=status.value, defaults={"status": label})
    CompetencyRuleProfile.objects.get_or_create(
        organization=None,
        course=None,
        competency_taxonomy=None,
        defaults={"rule_type": RuleType.GRADE, "rule_payload": {"op": "gte", "value": 0.8, "scale": "percent"}},
    )


@pytest.fixture(name="staff_user")
def _staff_user():
    """A user permitted to administer taxonomies, and so every competency rule profile."""
    return get_user_model().objects.create(username="staff", email="staff@example.com", is_staff=True)


@pytest.fixture(name="user")
def _user():
    """Create a single learner for use in these tests."""
    return get_user_model().objects.create(username="learner")


@pytest.fixture(name="now")
def _now() -> datetime:
    """A single UTC timestamp shared by writes in a test."""
    return datetime.now(timezone.utc)


@pytest.fixture(name="api_client")
def _api_client() -> APIClient:
    """A REST client for a caller the system cannot identify."""
    return APIClient()


@pytest.fixture(name="staff_client")
def _staff_client(staff_user) -> APIClient:
    """A REST client acting as `staff_user`."""
    client = APIClient()
    client.force_authenticate(user=staff_user)
    return client


@pytest.fixture(name="run_when_tag_lock_is_taken")
def _run_when_tag_lock_is_taken(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[], None]], None]:
    """
    Return a function that makes the API run a callable as it takes the Tag row lock.

    The callable runs once, before the API reads the Tag. It stands in for a transaction that commits
    while the API waits for the lock, so a read the API makes after taking the lock sees the change and
    a read it made earlier doesn't.
    """

    def _install(side_effect: Callable[[], None]) -> None:
        original_select_for_update = Tag.objects.select_for_update
        fired: list[bool] = []

        def _select_for_update(*args, **kwargs):
            queryset = original_select_for_update(*args, **kwargs)
            original_get = queryset.get

            def _get(*get_args, **get_kwargs):
                if not fired:
                    fired.append(True)
                    side_effect()
                return original_get(*get_args, **get_kwargs)

            queryset.get = _get
            return queryset

        monkeypatch.setattr(Tag.objects, "select_for_update", _select_for_update)

    return _install


@pytest.fixture(name="allow_object_level_tagging")
def _allow_object_level_tagging() -> Iterator[None]:
    """Let any user tag any object, since openedx_tagging leaves the real check to openedx-platform."""
    original = rule_permissions[CHANGE_OBJECTTAG_OBJECTID]
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, lambda _user, _object_id: True)
    yield
    rules.set_perm(CHANGE_OBJECTTAG_OBJECTID, original)
