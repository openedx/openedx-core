"""
Tests of the Pathways API: the versioned content half of a Pathway.

The Pathways API is generic, so these tests use a test-only type of fulfillment option, ``TestFulfillmentOption``,
registered the same way any other type is. Course runs are tested with their own applet.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from freezegun import freeze_time
from organizations.api import ensure_organization  # type: ignore[import]

from openedx_catalog import api as catalog_api
from openedx_catalog.models import CatalogPathway, PathwayCategory
from openedx_content.applets.publishing import api as publishing_api
from openedx_learning import api as learning_api
from openedx_learning.applets.pathways import api as pathways_api  # For the import/restore building blocks.
from openedx_learning.models_api import FulfillmentOption, Pathway, PathwayItem, PathwayItemVersion, PathwayVersion
from tests.test_django_app.models import TestFulfillmentOption


def labels(*option_labels: str) -> list[TestFulfillmentOption]:
    """Unsaved test options requiring each of ``option_labels``, in priority order."""
    return [TestFulfillmentOption(label=label) for label in option_labels]


def labels_of(item_version: PathwayItemVersion) -> list[str]:
    """The labels of an Item version's options, in priority order. Every option is a test option here."""
    result = []
    for option in item_version.fulfillment_options.all():  # type: ignore
        concrete = option.get_concrete_option()
        assert isinstance(concrete, TestFulfillmentOption)
        result.append(concrete.label)
    return result


class PathwaysTestCase(TestCase):
    """
    Base class holding a Catalog Pathway and an empty Pathway implementing it.
    """

    category: PathwayCategory
    catalog_pathway: CatalogPathway
    pathway: Pathway
    now: datetime

    @classmethod
    def setUpTestData(cls) -> None:
        cls.now = datetime(2026, 5, 8, tzinfo=UTC)
        ensure_organization("Org1")
        cls.category = catalog_api.get_pathway_category("pathway")  # Created by the initial migration.
        cls.catalog_pathway = catalog_api.create_catalog_pathway(
            org_code="Org1",
            pathway_code="DataScience",
            category=cls.category,
            title="Data Science Professional Certificate",
        )
        cls.pathway, _version = learning_api.create_pathway_and_version(
            catalog_pathway=cls.catalog_pathway,
            title="Pathway",
            created=cls.now,
        )

    def create_pathway(self, catalog_pathway_code: str) -> Pathway:
        """Helper to create another Catalog Pathway and a Pathway, with an empty first version, implementing it."""
        catalog_pathway = catalog_api.create_catalog_pathway(
            org_code="Org1", pathway_code=catalog_pathway_code, category=self.category
        )
        pathway, _version = learning_api.create_pathway_and_version(
            catalog_pathway=catalog_pathway,
            title="Another Pathway",
            created=self.now,
        )
        return pathway

    def create_item(
        self,
        item_code: str,
        *,
        title: str = "Item",
        fulfillment_options: Iterable[FulfillmentOption] = (),
        pathway: Pathway | None = None,
    ) -> tuple[PathwayItem, PathwayItemVersion]:
        """Helper to create an Item of ``pathway`` (by default, of ``self.pathway``) and its first version."""
        return learning_api.create_pathway_item_and_version(
            pathway or self.pathway,
            item_code,
            title=title,
            fulfillment_options=fulfillment_options,
            created=self.now,
        )

    def set_items(self, items, *, pathway: Pathway | None = None) -> PathwayVersion:
        """Helper to list Items, in order, in a new version of ``pathway`` (by default, of ``self.pathway``)."""
        return learning_api.create_next_pathway_version(pathway or self.pathway, items=items, created=self.now)

    def publish(self, pathway: Pathway | None = None) -> None:
        """Publish every draft in the package of ``pathway`` (by default, of ``self.pathway``)."""
        package_id = (pathway or self.pathway).publishable_entity.learning_package_id
        publishing_api.publish_all_drafts(package_id, published_at=self.now)


class PathwayCreationTest(PathwaysTestCase):
    """
    Creating a Pathway: its first version, its Learning Package, and the default timestamp.
    """

    def test_create_pathway_and_version(self):
        """A new Pathway implements its Catalog Pathway and starts with a single version, listing no Items yet."""
        statistics = catalog_api.create_catalog_pathway(org_code="Org1", pathway_code="Stats", category=self.category)
        pathway, version = learning_api.create_pathway_and_version(
            catalog_pathway=statistics,
            title="Pathway",
            created=self.now,
        )

        assert isinstance(pathway, Pathway)
        assert isinstance(version, PathwayVersion)
        assert pathway.catalog_pathway == statistics
        assert version.version_num == 1
        assert pathway.versioning.draft == version
        assert pathway.versioning.published is None
        assert pathway.versioning.has_unpublished_changes
        assert not version.item_rows.exists()

    def test_by_default_a_pathway_gets_a_new_learning_package(self):
        """Named after the Catalog Pathway, so it's easy to recognize."""
        statistics = catalog_api.create_catalog_pathway(
            org_code="Org1", pathway_code="Stats", category=self.category, title="Statistics"
        )
        pathway, _version = learning_api.create_pathway_and_version(catalog_pathway=statistics, title="Statistics")

        package = pathway.publishable_entity.learning_package
        assert package != self.pathway.publishable_entity.learning_package
        assert package.package_ref.startswith(f"{statistics.key_str}:")
        assert package.title == "Statistics"

    def test_a_package_that_happens_to_share_the_name_is_left_alone(self):
        """
        Packages aren't looked up by their ref, so one that some other app named after the Catalog Pathway isn't taken
        over (openedx_content ADR 0012).
        """
        statistics = catalog_api.create_catalog_pathway(
            org_code="Org1", pathway_code="Stats", category=self.category, title="Statistics"
        )
        unrelated = publishing_api.create_learning_package(package_ref=statistics.key_str, title="Unrelated")

        pathway, _version = learning_api.create_pathway_and_version(catalog_pathway=statistics, title="Statistics")
        assert pathway.publishable_entity.learning_package != unrelated

    def test_a_pathway_can_be_created_in_a_given_package(self):
        """
        Nothing ties a Pathway to a package of its own: one package can hold several, alongside other content.
        """
        package = self.pathway.publishable_entity.learning_package
        statistics = catalog_api.create_catalog_pathway(org_code="Org1", pathway_code="Stats", category=self.category)

        pathway, _version = learning_api.create_pathway_and_version(
            catalog_pathway=statistics, title="Statistics", learning_package_id=package.id
        )
        item, _item_version = self.create_item("item-1", pathway=pathway)

        assert pathway.publishable_entity.learning_package == package
        assert item.publishable_entity.learning_package == package
        assert set(Pathway.objects.filter(publishable_entity__learning_package=package)) == {self.pathway, pathway}

    def test_a_catalog_pathway_cannot_get_a_second_pathway(self):
        """To change what a Catalog Pathway requires, create a new version of its Pathway instead."""
        with pytest.raises(IntegrityError), transaction.atomic():
            learning_api.create_pathway_and_version(catalog_pathway=self.catalog_pathway, title="Second")

    def test_created_defaults_to_now(self):
        """A single call stamps everything it creates with the same time."""
        created_at = datetime(2026, 6, 1, tzinfo=UTC)
        with freeze_time(created_at):
            item, item_version = learning_api.create_pathway_item_and_version(self.pathway, "item-1", title="Item")
            version = learning_api.create_next_pathway_version(self.pathway, items=[item])

        assert item.publishable_entity.created == created_at
        assert item_version.created == created_at
        assert version.created == created_at


class CatalogPathwayLookupTest(PathwaysTestCase):
    """
    Finding the Pathway that implements a Catalog Pathway, from the content side, where the link lives.
    """

    def test_the_pathway_implementing_a_catalog_pathway(self):
        assert learning_api.get_pathway_for_catalog_pathway(self.catalog_pathway) == self.pathway
        assert learning_api.get_pathway_for_catalog_pathway(self.catalog_pathway.id) == self.pathway

    def test_a_catalog_pathway_nothing_implements_yet(self):
        """A Catalog Pathway may be a placeholder for a Pathway that doesn't exist yet."""
        placeholder = catalog_api.create_catalog_pathway(
            org_code="Org1", pathway_code="Placeholder", category=self.category
        )
        assert learning_api.get_pathway_for_catalog_pathway(placeholder) is None

    def test_the_link_does_not_depend_on_publishing(self):
        """
        The link isn't versioned: it holds before anything is published and after the Pathway is soft-deleted. Whether
        there is a definition to show is up to the Pathway's versions.
        """
        assert self.pathway.versioning.published is None
        assert learning_api.get_pathway_for_catalog_pathway(self.catalog_pathway) == self.pathway

        publishing_api.soft_delete_draft(self.pathway.id)
        pathway = learning_api.get_pathway_for_catalog_pathway(self.catalog_pathway)
        assert pathway == self.pathway
        assert pathway.versioning.draft is None


class PathwayVersioningTest(PathwaysTestCase):
    """
    The Pathway definition is versioned; the catalog copy is not.
    """

    def test_catalog_edits_do_not_create_versions(self):
        """
        Editing the catalog half never touches the content half. This is the whole reason the two are separate.
        """
        catalog_api.update_catalog_pathway(self.catalog_pathway, title="Renamed by marketing")

        pathway = learning_api.get_pathway(self.pathway.id)
        assert pathway.versioning.latest.version_num == 1

    def test_definition_edits_do_create_versions(self):
        """Reordering, adding, or removing Items is a change to the definition."""
        item_1, _ = self.create_item("item-1")
        item_2, _ = self.create_item("item-2")

        v2 = self.set_items([item_1, item_2])
        assert v2.version_num == 2
        assert [row.pathway_item for row in v2.item_rows.all()] == [item_1, item_2]

    def test_next_version_keeps_unspecified_fields(self):
        """Passing None keeps the previous value, so a metadata-only edit is cheap."""
        item_1, _ = self.create_item("item-1")
        v2 = self.set_items([item_1])

        v3 = learning_api.create_next_pathway_version(self.pathway, title="Renamed", created=self.now)
        assert v3.title == "Renamed"
        assert v3.version_num == v2.version_num + 1
        assert [row.pathway_item for row in v3.item_rows.all()] == [item_1]

    def test_next_version_by_pathway_id(self):
        v2 = learning_api.create_next_pathway_version(self.pathway.id, title="Renamed", created=self.now)
        assert v2.pathway == self.pathway
        assert v2.version_num == 2

    def test_a_pathway_with_no_versions_has_no_next_version(self):
        """Only the import/restore building block can leave a Pathway without versions, and nothing builds on that."""
        statistics = catalog_api.create_catalog_pathway(org_code="Org1", pathway_code="Stats", category=self.category)
        package = publishing_api.create_learning_package(package_ref="no-versions", title="No versions")
        pathway = pathways_api.create_pathway(package.id, statistics, self.now, None)

        with pytest.raises(PathwayVersion.DoesNotExist):
            learning_api.create_next_pathway_version(pathway, title="Next", created=self.now)


class PathwayItemOwnershipTest(PathwaysTestCase):
    """
    A Pathway owns its Items: they are never shared, unlike the course runs that fulfill them.
    """

    def test_an_item_belongs_to_its_pathway(self):
        item_1, _ = self.create_item("item-1")

        assert item_1.pathway == self.pathway
        assert item_1.publishable_entity.learning_package_id == self.pathway.publishable_entity.learning_package_id
        assert learning_api.get_pathway_item_by_code(self.pathway, "item-1") == item_1

    def test_a_version_cannot_list_another_pathways_item(self):
        """The database can't compare an Item's Pathway with the version's, so the API does."""
        other = self.create_pathway("other")
        foreign_item, _ = self.create_item("item-1", pathway=other)

        with pytest.raises(ValidationError):
            self.set_items([foreign_item])

    def test_creating_an_item_does_not_list_it(self):
        """An Item is listed in its Pathway by a new version of the Pathway, not by being created."""
        self.create_item("item-1")

        pathway = learning_api.get_pathway(self.pathway.id)
        assert not learning_api.get_items_in_pathway(pathway, published=False)


class PathwayItemOrderingTest(PathwaysTestCase):
    """
    A Pathway holds an ordered list of Items (ADR 0005, decision 1).
    """

    def test_items_come_back_in_author_defined_order(self):
        item_1, _ = self.create_item("item-1", title="First")
        item_2, _ = self.create_item("item-2", title="Second")
        item_3, _ = self.create_item("item-3", title="Third")
        self.set_items([item_3, item_1, item_2])

        entries = learning_api.get_items_in_pathway(self.pathway, published=False)
        assert [entry.pathway_item for entry in entries] == [item_3, item_1, item_2]
        assert [entry.order_num for entry in entries] == [0, 1, 2]
        assert [entry.pathway_item_version.title for entry in entries] == ["Third", "First", "Second"]

    def test_reordering_creates_a_new_version_and_leaves_the_old_one_intact(self):
        """
        Versions are immutable, which is what lets us say what the definition was at a given moment.
        """
        item_1, _ = self.create_item("item-1")
        item_2, _ = self.create_item("item-2")
        v2 = self.set_items([item_1, item_2])

        self.set_items([item_2, item_1])
        assert [row.pathway_item for row in v2.item_rows.all()] == [item_1, item_2]

    def test_items_are_unpinned(self):
        """
        A Pathway tracks the current state of its Items, not a snapshot. Revising an Item is visible through the Pathway
        without a new Pathway version.
        """
        item_1, _ = self.create_item("item-1", title="Original title")
        self.set_items([item_1])

        learning_api.create_next_pathway_item_version(item_1, title="Revised title", created=self.now)
        pathway = learning_api.get_pathway(self.pathway.id)
        entries = learning_api.get_items_in_pathway(pathway, published=False)
        assert [entry.pathway_item_version.title for entry in entries] == ["Revised title"]

    def test_new_version_is_visible_on_the_instance_passed_in(self):
        """
        Creating a version invalidates the draft cached on the caller's instance, so they don't keep reading the version
        they just replaced.
        """
        item_1, _ = self.create_item("item-1")
        item_2, _ = self.create_item("item-2")
        pathway = learning_api.get_pathway(self.pathway.id)
        learning_api.create_next_pathway_version(pathway, items=[item_1], created=self.now)
        assert [entry.pathway_item for entry in learning_api.get_items_in_pathway(pathway, published=False)] == [item_1]

        learning_api.create_next_pathway_version(pathway, items=[item_1, item_2], created=self.now)
        entries = learning_api.get_items_in_pathway(pathway, published=False)
        assert [entry.pathway_item for entry in entries] == [item_1, item_2]

    def test_items_are_dependencies_of_the_pathway_version(self):
        """
        Declaring Items as dependencies is what makes a change to an Item register as a change to the Pathway
        containing it.
        """
        item_1, _ = self.create_item("item-1")
        v2 = self.set_items([item_1])

        dependencies = v2.publishable_entity_version.dependencies.all()
        assert list(dependencies) == [item_1.publishable_entity]


class PathwayPublishingTest(PathwaysTestCase):
    """
    Drafts and published versions are separate views of the same Pathway.
    """

    def test_published_and_draft_views_differ(self):
        item_1, _ = self.create_item("item-1")
        item_2, _ = self.create_item("item-2")
        self.set_items([item_1])
        self.publish()

        self.set_items([item_1, item_2])
        pathway = learning_api.get_pathway(self.pathway.id)

        published = learning_api.get_items_in_pathway(pathway, published=True)
        draft = learning_api.get_items_in_pathway(pathway, published=False)
        assert [entry.pathway_item for entry in published] == [item_1]
        assert [entry.pathway_item for entry in draft] == [item_1, item_2]

    def test_publishing_a_pathway_publishes_its_items(self):
        """
        Because Items are declared as dependencies of the Pathway version, publishing the Pathway carries its
        unpublished Items along. A learner never sees a Pathway pointing at an Item that isn't published yet.
        """
        item_1, _ = self.create_item("item-1")
        self.set_items([item_1])
        self.publish()

        item_2, _ = self.create_item("item-2")
        self.set_items([item_1, item_2])
        assert learning_api.get_pathway_item(item_2.id).versioning.published is None

        publishing_api.publish_from_drafts(
            self.pathway.publishable_entity.learning_package_id,
            draft_qset=publishing_api.get_all_drafts(self.pathway.publishable_entity.learning_package_id).filter(
                entity=self.pathway.publishable_entity,
            ),
        )
        pathway = learning_api.get_pathway(self.pathway.id)
        published = learning_api.get_items_in_pathway(pathway, published=True)
        assert [entry.pathway_item for entry in published] == [item_1, item_2]

    def test_deleted_items_are_skipped(self):
        """
        An Item whose draft has been soft-deleted has no version to resolve to, so it drops out of the Pathway's list
        rather than breaking the query.
        """
        item_1, _ = self.create_item("item-1")
        item_2, _ = self.create_item("item-2")
        self.set_items([item_1, item_2])

        publishing_api.soft_delete_draft(item_2.id)

        pathway = learning_api.get_pathway(self.pathway.id)
        draft = learning_api.get_items_in_pathway(pathway, published=False)
        assert [entry.pathway_item for entry in draft] == [item_1]

    def test_pathway_with_no_published_version(self):
        with pytest.raises(PathwayVersion.DoesNotExist):
            learning_api.get_items_in_pathway(self.pathway, published=True)

    def test_listing_items_costs_one_query(self):
        """Each Item's version, and the Item itself, come along with the list, rather than with a query per Item."""
        items = [self.create_item(f"item-{num}")[0] for num in range(3)]
        self.set_items(items)
        self.publish()

        for published in (False, True):
            pathway = learning_api.get_pathway(self.pathway.id)
            _version = pathway.versioning.published if published else pathway.versioning.draft  # Not under test.

            with self.assertNumQueries(1):
                entries = learning_api.get_items_in_pathway(pathway, published=published)
                assert [entry.pathway_item.item_code for entry in entries] == ["item-0", "item-1", "item-2"]
                assert [entry.pathway_item_version.title for entry in entries] == ["Item"] * 3


class PathwayItemFulfillmentTest(PathwaysTestCase):
    """
    Mapping Items to the options that fulfill them, whatever their type.
    """

    def test_options_come_back_in_priority_order_as_their_concrete_type(self):
        item, _version = self.create_item("item-1", fulfillment_options=labels("b", "a", "c"))

        options = learning_api.get_fulfillment_options_for_item(item, published=False)
        assert all(isinstance(option, TestFulfillmentOption) for option in options)
        assert [option.label for option in options] == ["b", "a", "c"]
        assert [option.order_num for option in options] == [0, 1, 2]

    def test_an_item_version_knows_only_its_generic_options(self):
        """
        An Item version has no direct relationship to any concrete type. Its options come back generic, and each
        resolves to its concrete type.
        """
        _item, version = self.create_item("item-1", fulfillment_options=labels("a"))

        option = version.fulfillment_options.get()
        assert type(option) is FulfillmentOption  # pylint: disable=unidiomatic-typecheck
        concrete = option.get_concrete_option()
        assert isinstance(concrete, TestFulfillmentOption)
        assert concrete.id == option.id
        assert concrete.label == "a"
        assert concrete.get_concrete_option() is concrete

    def test_registered_types_are_discovered(self):
        """Adding a type of option means registering a subclass; nothing else has to be told about it."""
        assert "test_label_option" in FulfillmentOption.concrete_type_relations()

    def test_an_option_records_its_type(self):
        """So that an option whose type is no longer installed can still be recognized."""
        _item, version = self.create_item("item-1", fulfillment_options=labels("a"))
        assert version.fulfillment_options.get().fulfillment_type_code == "test_label"

    def test_only_registered_types_can_be_saved(self):
        """A bare option has no type, so it couldn't fulfill anything."""
        item, version = self.create_item("item-1")
        with pytest.raises(TypeError):
            FulfillmentOption.objects.create(pathway_item_version=version, order_num=0)
        with pytest.raises(TypeError):
            learning_api.create_next_pathway_item_version(item, fulfillment_options=[FulfillmentOption()])
        assert learning_api.get_pathway_item(item.id).versioning.latest == version

    def test_an_option_of_an_uninstalled_type_is_not_carried_forward_silently(self):
        """
        An option of a type that is no longer registered, e.g. because the plugin providing it was uninstalled, reads
        as generic rather than breaking the Item, and blocks the next version from quietly leaving it out.
        """
        item, version = self.create_item("item-1", fulfillment_options=labels("a", "b"))
        orphan = version.fulfillment_options.get(order_num=1)
        FulfillmentOption.objects.filter(id=orphan.id).update(fulfillment_type_code="uninstalled")
        orphan.refresh_from_db()

        assert orphan.get_concrete_option() == orphan
        options = learning_api.get_fulfillment_options_for_item(item, published=False)
        assert [type(option) for option in options] == [TestFulfillmentOption, FulfillmentOption]

        with pytest.raises(TypeError):
            learning_api.create_next_pathway_item_version(item, title="Renamed", created=self.now)
        assert learning_api.get_pathway_item(item.id).versioning.latest == version

    def test_a_type_can_reject_its_options_together(self):
        """What the database can't check across options, such as a duplicate, each type checks for itself."""
        with pytest.raises(ValidationError), transaction.atomic():
            self.create_item("item-1", fulfillment_options=labels("a", "a"))
        assert not PathwayItem.objects.exists()

    def test_the_preferred_option_is_the_first_in_the_list(self):
        """
        Priority is the list order, so the option a learner starts on is always one that fulfills the Item.
        """
        _item, version = self.create_item("item-1", fulfillment_options=labels("b", "a"))
        preferred = version.preferred_fulfillment_option
        assert isinstance(preferred, TestFulfillmentOption)
        assert preferred.label == "b"

    def test_an_item_with_no_options_has_no_preferred_option(self):
        _item, version = self.create_item("item-1")
        assert version.preferred_fulfillment_option is None

    def test_reprioritizing_options_creates_a_new_item_version(self):
        """
        Options read back from one version can be passed, in a new order, to the next. They're copied, not moved.
        """
        item, v1 = self.create_item("item-1", fulfillment_options=labels("a", "b"))
        options = learning_api.get_fulfillment_options_for_item(item, published=False)

        v2 = learning_api.create_next_pathway_item_version(item, fulfillment_options=options[::-1], created=self.now)

        assert v2.version_num == 2
        assert labels_of(v1) == ["a", "b"]
        assert labels_of(v2) == ["b", "a"]
        # The instances passed in still describe the first version's options.
        assert [option.pathway_item_version_id for option in options] == [v1.pk, v1.pk]  # type: ignore[attr-defined]
        assert [option.order_num for option in options] == [0, 1]

    def test_generic_halves_are_copied_as_their_concrete_type(self):
        """Options can be passed back without resolving them first, e.g. straight from ``fulfillment_options``."""
        item, v1 = self.create_item("item-1", fulfillment_options=labels("a", "b"))
        generic = list(v1.fulfillment_options.all())  # type: ignore

        v2 = learning_api.create_next_pathway_item_version(item, fulfillment_options=generic[::-1], created=self.now)
        assert labels_of(v2) == ["b", "a"]

    def test_new_options_passed_in_are_left_unsaved(self):
        """The version saves copies, so the same unsaved options can be passed again."""
        new_options = labels("a")
        _item, version = self.create_item("item-1", fulfillment_options=new_options)
        _other_item, other_version = self.create_item("item-2", fulfillment_options=new_options)

        assert new_options[0].pk is None
        assert version.fulfillment_options.get() != other_version.fulfillment_options.get()

    def test_next_item_version_keeps_the_options_by_default(self):
        item, _v1 = self.create_item("item-1", fulfillment_options=labels("a", "b"))
        v2 = learning_api.create_next_pathway_item_version(item, title="Renamed", created=self.now)
        assert labels_of(v2) == ["a", "b"]

    def test_next_item_version_copies_the_options(self):
        """Options belong to their version, which is immutable, so the next version gets copies of its own."""
        item, v1 = self.create_item("item-1", fulfillment_options=labels("a"))
        v2 = learning_api.create_next_pathway_item_version(item, title="Renamed", created=self.now)

        assert v1.fulfillment_options.get() != v2.fulfillment_options.get()

    def test_narrowing_an_item_is_allowed(self):
        """
        Dropping an option is an ordinary edit. What that means for learners who already fulfilled the Item through it
        is a question for fulfillment evaluation, not this layer.
        """
        item, _v1 = self.create_item("item-1", fulfillment_options=labels("a", "b"))
        v2 = learning_api.create_next_pathway_item_version(item, fulfillment_options=labels("a"), created=self.now)
        assert labels_of(v2) == ["a"]

    def test_items_by_pathway_and_item_id(self):
        """Both creating an Item and versioning it accept IDs as well as model instances."""
        item, _v1 = learning_api.create_pathway_item_and_version(
            self.pathway.id,
            "item-1",
            title="Item",
            fulfillment_options=labels("a"),
            created=self.now,
        )
        assert item.pathway == self.pathway

        v2 = learning_api.create_next_pathway_item_version(item.id, title="Renamed", created=self.now)
        assert v2.pathway_item == item
        assert v2.version_num == 2
        assert labels_of(v2) == ["a"]

    def test_an_item_with_no_versions_has_no_next_version(self):
        """Only the import/restore building block can leave an Item without versions, and nothing builds on that."""
        item = pathways_api.create_pathway_item(self.pathway, "item-1", self.now, None)

        with pytest.raises(PathwayItemVersion.DoesNotExist):
            learning_api.create_next_pathway_item_version(item, title="Next", created=self.now)

    def test_options_of_an_item_with_no_version_in_that_state(self):
        """An Item that was never published has no published options; that's an empty list, not an error."""
        item, _v1 = self.create_item("item-1", fulfillment_options=labels("a"))

        assert not learning_api.get_fulfillment_options_for_item(item, published=True)
        options = learning_api.get_fulfillment_options_for_item(item, published=False)
        assert [option.label for option in options] == ["a"]

    def test_reading_options_costs_one_query(self):
        """Every concrete type is fetched along with the generic half, rather than with a query per option."""
        item, _v1 = self.create_item("item-1", fulfillment_options=labels("a", "b", "c"))
        item = learning_api.get_pathway_item(item.id)
        _draft = item.versioning.draft  # Not what this test is about.

        with self.assertNumQueries(1):
            options = learning_api.get_fulfillment_options_for_item(item, published=False)
            assert [option.label for option in options] == ["a", "b", "c"]
            # The concrete instances carry the generic half's fields too.
            assert [option.order_num for option in options] == [0, 1, 2]


class PathwayFulfillmentQueriesTest(PathwaysTestCase):
    """
    Finding what an option counts towards, which each concrete type builds its own queries on.
    """

    @staticmethod
    def options_labelled(label: str):
        """Every test option requiring ``label``, in any version of any Item."""
        return TestFulfillmentOption.objects.filter(label=label)

    def test_items_with_options(self):
        item_1, _ = self.create_item("item-1", fulfillment_options=labels("a"))
        item_2, _ = self.create_item("item-2", fulfillment_options=labels("a", "b"))
        self.set_items([item_1, item_2])
        self.publish()

        assert set(
            learning_api.get_pathway_items_with_fulfillment_options(self.options_labelled("a"), published=True)
        ) == {
            item_1,
            item_2,
        }
        assert not learning_api.get_pathway_items_with_fulfillment_options(
            self.options_labelled("c"), published=True
        ).exists()

    def test_only_the_version_in_the_requested_state_counts(self):
        """Options of an Item's older or unpublished versions match nothing in the published view."""
        item_1, _ = self.create_item("item-1", fulfillment_options=labels("a"))
        self.set_items([item_1])
        self.publish()

        learning_api.create_next_pathway_item_version(item_1, fulfillment_options=labels("b"), created=self.now)

        def items(label, published):
            return set(
                learning_api.get_pathway_items_with_fulfillment_options(
                    self.options_labelled(label), published=published
                )
            )

        assert items("a", published=True) == {item_1}
        assert items("b", published=True) == set()
        assert items("a", published=False) == set()
        assert items("b", published=False) == {item_1}

    def test_pathways_with_options(self):
        """
        Items are never shared, but what options require can be: the same label counts towards both Pathways here.
        """
        other = self.create_pathway("Stats")
        item_1, _ = self.create_item("item-1", fulfillment_options=labels("a"))
        item_2, _ = self.create_item("item-2", fulfillment_options=labels("b"))
        item_3, _ = self.create_item("item-3", fulfillment_options=labels("a"), pathway=other)
        self.set_items([item_1, item_2])
        self.set_items([item_3], pathway=other)
        self.publish()
        self.publish(other)

        def pathways(label):
            return set(learning_api.get_pathways_with_fulfillment_options(self.options_labelled(label), published=True))

        assert pathways("a") == {self.pathway, other}
        assert pathways("b") == {self.pathway}
        assert not pathways("c")

    def test_an_item_dropped_from_the_pathway_no_longer_counts(self):
        """
        An Item still belongs to its Pathway after being dropped from the Pathway's list, but its options stop counting
        towards the Pathway - in the draft straight away, and in the published view once that is published.
        """
        item_1, _ = self.create_item("item-1", fulfillment_options=labels("a"))
        self.set_items([item_1])
        self.publish()

        self.set_items([])
        options = self.options_labelled("a")
        assert set(learning_api.get_pathways_with_fulfillment_options(options, published=True)) == {self.pathway}
        assert not learning_api.get_pathways_with_fulfillment_options(options, published=False).exists()
