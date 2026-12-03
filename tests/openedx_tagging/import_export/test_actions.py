"""
Tests for actions
"""
from __future__ import annotations

import ddt  # type: ignore[import]
from django.core.exceptions import ValidationError
from django.test.testcases import TestCase

from openedx_tagging.import_export.actions import (
    CreateTag,
    DeleteTag,
    DetachTag,
    ImportAction,
    RenameTag,
    RenameTagExternalId,
    StageTagExternalIdForSwap,
    UpdateParentTag,
    WithoutChanges,
)
from openedx_tagging.import_export.import_plan import TagItem
from openedx_tagging.models import Tag
from openedx_tagging.models.base import TAXONOMY_MAX_DEPTH

from .mixins import TestImportExportMixin


class TestImportActionMixin(TestImportExportMixin):
    """
    Mixin for import action tests
    """
    indexed_actions: dict[str, list[ImportAction]]

    def setUp(self) -> None:  # Note: we must specify '-> None' to opt in to type checking
        super().setUp()
        self.indexed_actions = {
            'create': [
                CreateTag(
                    taxonomy=self.taxonomy,
                    tag=TagItem(
                        id='tag_10',
                        value='Tag 10',
                        index=0
                    ),
                    index=0,
                )
            ],
            'rename': [
                RenameTag(
                    taxonomy=self.taxonomy,
                    tag=TagItem(
                        id='tag_11',
                        value='Tag 11',
                        index=1
                    ),
                    index=1,
                )
            ],
            'rename_external_id': [],
        }


@ddt.ddt
class TestImportAction(TestImportActionMixin, TestCase):
    """
    Test for general function of the ImportAction class
    """

    def test_not_implemented_functions(self):
        with self.assertRaises(NotImplementedError):
            ImportAction.applies_for(None, None)
        action = ImportAction(None, None, None)
        with self.assertRaises(NotImplementedError):
            action.validate(None)
        with self.assertRaises(NotImplementedError):
            action.execute()

    def test_str(self) -> None:
        expected = "Action import_action (index=100,id=tag_1)"
        action = ImportAction(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_1',
                value='value',
            ),
            index=100,
        )
        assert str(action) == expected

    @ddt.data(
        ('create', 'id', 'tag_10', True),
        ('rename', 'value', 'Tag 11', True),
        ('rename', 'id', 'tag_10', False),
        ('create', 'value', 'Tag 11', False),
    )
    @ddt.unpack
    def test_search_action(self, action_name, attr, search_value, expected):
        import_action = ImportAction(self.taxonomy, None, None)
        action = import_action._search_action(  # pylint: disable=protected-access
            self.indexed_actions,
            action_name,
            attr,
            search_value,
        )
        if expected:
            self.assertEqual(getattr(action.tag, attr), search_value)
        else:
            self.assertIsNone(action)

    @ddt.data(
        ('tag_1', True),
        ('tag_10', True),
        ('tag_100', False),
    )
    @ddt.unpack
    def test_validate_parent(self, parent_id: str, expected: bool):
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value='_',
                parent_id=parent_id,
                index=100,
            ),
            index=100,
        )
        error = action._validate_parent(self.indexed_actions)  # pylint: disable=protected-access
        if expected:
            self.assertIsNone(error)
        else:
            self.assertEqual(
                str(error),
                (
                    "Action error in 'import_action' (#100): "
                    "Unknown parent tag (tag_100). "
                    "Add a row for the parent to your file."
                )
            )

    def test_validate_parent_unknown_parent_names_its_row(self):
        action = CreateTag(
            self.taxonomy,
            TagItem(id='tag_110', value='_', parent_id='tag_100', index=100),
            index=100,
            row=4,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(
            [error.message for error in errors],
            [
                "Action error in 'create' (#100): "
                "Row 4: Unknown parent tag (tag_100). Add a row for the parent to your file."
            ],
        )

    def test_validate_parent_unknown_parent_skipped_on_a_cycle(self) -> None:
        indexed_actions: dict[str, list[ImportAction] | dict[int, str] | set[int]] = dict(self.indexed_actions)
        indexed_actions['_rows_on_a_cycle'] = {4}
        action = CreateTag(
            self.taxonomy,
            TagItem(id='tag_110', value='_', parent_id='tag_100', index=100),
            index=100,
            row=4,
        )
        error = action._validate_parent(indexed_actions)  # pylint: disable=protected-access
        self.assertIsNone(error)

    def test_validate_parent_stale_parent_kept_on_a_cycle(self) -> None:
        tag_1_pk = self.taxonomy.tag_set.get(external_id='tag_1').pk
        indexed_actions: dict[str, list[ImportAction] | dict[int, str] | set[str] | set[int]] = dict(
            self.indexed_actions
        )
        indexed_actions['_vacated_pks'] = {tag_1_pk: 'tag_60'}
        indexed_actions['_renamed_to_ids'] = {'tag_60'}
        indexed_actions['_rows_on_a_cycle'] = {4}
        action = CreateTag(
            self.taxonomy,
            TagItem(id='tag_110', value='_', parent_id='tag_1', index=100),
            index=100,
            row=4,
        )
        error = action._validate_parent(indexed_actions)  # pylint: disable=protected-access
        self.assertEqual(
            str(error),
            "Action error in 'create' (#100): Row 4: "
            "Parent tag tag_1 is renamed to tag_60 in this file; use tag_60 as the parent_id.",
        )

    def test_validate_parent_with_rename_external_id_action(self) -> None:
        """
        Regression: a parent referenced by external_id that doesn't exist in
        the DB yet, but is being renamed-in via a `RenameTagExternalId`
        action in the same import (recorded in `_vacated_pks` by the plan,
        wherever that row is in the file), must validate as a known parent.
        """
        tag_3_pk = self.taxonomy.tag_set.get(external_id='tag_3').pk
        indexed_actions: dict[str, list[ImportAction] | dict[int, str] | set[str]] = dict(self.indexed_actions)
        indexed_actions['_vacated_pks'] = {tag_3_pk: 'tag_60'}
        indexed_actions['_renamed_to_ids'] = {'tag_60'}
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value='_',
                parent_id='tag_60',
                index=100,
            ),
            index=100,
        )
        error = action._validate_parent(indexed_actions)  # pylint: disable=protected-access
        self.assertIsNone(error)

    def test_validate_parent_vacated_accepted_when_landing_row_queued(self) -> None:
        """
        tag_1 is vacated (another row's rename target resolves to it) but
        also landed on by a different row in this same import. A parent_id
        referencing tag_1 must validate, since a tag will hold that id
        again after the import -- same convention as referencing a
        newly-created tag.
        """
        parent_pk = self.taxonomy.tag_set.get(external_id='tag_1').pk
        landing_tag = TagItem(id='tag_1', value='_', previous_id='tag_2', index=2)
        indexed_actions: dict[str, list[ImportAction] | dict[int, str] | set[str]] = dict(self.indexed_actions)
        indexed_actions['_vacated_pks'] = {parent_pk: 'tag_1'}
        indexed_actions['_renamed_to_ids'] = {'tag_1'}
        indexed_actions['rename_external_id'] = [
            RenameTagExternalId(taxonomy=self.taxonomy, tag=landing_tag, index=2, target_pk=parent_pk)
        ]
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value='_',
                parent_id='tag_1',
                index=100,
            ),
            index=100,
        )
        error = action._validate_parent(indexed_actions)  # pylint: disable=protected-access
        self.assertIsNone(error)

    def test_validate_parent_vacated_rejected_when_landing_row_not_queued(self) -> None:
        """
        Same setup as above, but nothing lands on id=tag_1 in this import:
        the core regression this fix closes. tag_1 is vacated by a rename
        elsewhere and nothing reuses it, so a parent_id referencing it must
        be rejected cleanly, not accepted just because the tag still
        physically exists in the database at validate time.
        """
        parent_pk = self.taxonomy.tag_set.get(external_id='tag_1').pk
        indexed_actions: dict[str, list[ImportAction] | dict[int, str] | set[str]] = dict(self.indexed_actions)
        indexed_actions['_vacated_pks'] = {parent_pk: 'tag_50'}
        indexed_actions['_renamed_to_ids'] = {'tag_50'}
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value='_',
                parent_id='tag_1',
                index=100,
            ),
            index=100,
        )
        error = action._validate_parent(indexed_actions)  # pylint: disable=protected-access
        self.assertEqual(
            str(error),
            (
                "Action error in 'import_action' (#100): "
                "Parent tag tag_1 is renamed to tag_50 in this file; "
                "use tag_50 as the parent_id."
            )
        )

    def test_validate_parent_rejected_for_vacated_old_id(self) -> None:
        """
        Regression: a parent_id referencing a tag's *old* external_id,
        while that tag is being renamed away from it (plain, non-contended
        -- nothing reuses the old id), must be rejected: parent_id names
        the desired end-state parent, not whatever currently resolves to
        that external_id. Paired with
        test_validate_parent_with_rename_external_id_action, which
        confirms the same rename's *new* id (tag_60) is accepted.
        """
        tag_1_pk = self.taxonomy.tag_set.get(external_id='tag_1').pk
        indexed_actions: dict[str, list[ImportAction] | dict[int, str] | set[str]] = dict(self.indexed_actions)
        indexed_actions['rename_external_id'] = [
            RenameTagExternalId(
                taxonomy=self.taxonomy,
                tag=TagItem(id='tag_60', value='Tag 60', previous_id='tag_1', index=1),
                index=1,
            )
        ]
        indexed_actions['_vacated_pks'] = {tag_1_pk: 'tag_60'}
        indexed_actions['_renamed_to_ids'] = {'tag_60'}
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value='_',
                parent_id='tag_1',
                index=100,
            ),
            index=100,
        )
        error = action._validate_parent(indexed_actions)  # pylint: disable=protected-access
        self.assertEqual(
            str(error),
            (
                "Action error in 'import_action' (#100): "
                "Parent tag tag_1 is renamed to tag_60 in this file; "
                "use tag_60 as the parent_id."
            )
        )

    @ddt.data(
        (
            'Tag 1',
            (
                "Action error in 'import_action' (#100): "
                "Duplicated tag value with tag in database (external_id=tag_1)."
            )
        ),
        (
            'Tag 10',
            (
                "Conflict with 'import_action' (#100) "
                "and action #0: Duplicated tag value."
            )
        ),
        (
            'Tag 11',
            (
                "Conflict with 'import_action' (#100) "
                "and action #1: Duplicated tag value."
            )
        ),
        ('Tag 20', None)
    )
    @ddt.unpack
    def test_validate_value(self, value: str, expected: str | None):
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value=value,
                index=100
            ),
            index=100,
        )
        error = action._validate_value(self.indexed_actions)  # pylint: disable=protected-access
        if not expected:
            self.assertIsNone(error)
        else:
            self.assertEqual(str(error), expected)

    def test_validate_value_with_rename_external_id_action(self) -> None:
        """
        Regression: a value collision with a `RenameTagExternalId` action
        already queued in the same import must be caught, not only
        collisions with `create`/`rename` actions.
        """
        indexed_actions = dict(self.indexed_actions)
        indexed_actions['rename_external_id'] = [
            RenameTagExternalId(
                taxonomy=self.taxonomy,
                tag=TagItem(id='tag_60', value='Shared', previous_id='tag_3', index=1),
                index=1,
            )
        ]
        action = ImportAction(
            self.taxonomy,
            TagItem(
                id='tag_110',
                value='Shared',
                index=100,
            ),
            index=100,
        )
        error = action._validate_value(indexed_actions)  # pylint: disable=protected-access
        self.assertEqual(
            str(error),
            "Conflict with 'import_action' (#100) and action #1: Duplicated tag value."
        )


@ddt.ddt
class TestCreateTag(TestImportActionMixin, TestCase):
    """
    Test for 'create' action
    """

    @ddt.data(
        ('tag_1', False),
        ('tag_100', True),
    )
    @ddt.unpack
    def test_applies_for(self, tag_id: str, expected: bool):
        result = CreateTag.applies_for(
            self.taxonomy,
            TagItem(
                id=tag_id,
                value='_',
                index=100,
            )
        )
        self.assertEqual(result, expected)

    def test_applies_for_previous_id_guard(self) -> None:
        """
        A row with a `previous_id` that differs from `id` is a rename
        candidate, not a create: `RenameTagExternalId` should handle it
        even though no tag exists yet with the new id.
        """
        result = CreateTag.applies_for(
            self.taxonomy,
            TagItem(
                id='tag_100',
                value='_',
                previous_id='tag_99',
                index=100,
            )
        )
        self.assertFalse(result)

    @ddt.data(
        ('tag_10', False),
        ('tag_100', True),
    )
    @ddt.unpack
    def test_validate_id(self, tag_id: str, expected: bool):
        action = CreateTag(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=tag_id,
                value='_',
                index=100,
            ),
            index=100
        )
        error = action._validate_id(self.indexed_actions)  # pylint: disable=protected-access
        if expected:
            self.assertIsNone(error)
        else:
            self.assertEqual(
                str(error),
                (
                    "Conflict with 'create' (#100) "
                    "and action #0: Duplicated external_id tag."
                )
            )

    @ddt.data(
        ('tag_10', "Tag 20", None, 1),  # Invalid tag id
        ('tag_20', "Tag 10", None, 1),  # Invalid value,
        ('tag_20', "Tag 20", 'tag_100', 1),  # Invalid parent id,
        ('tag_10', "Tag 10", None, 2),  # Invalid tag id and value,
        ('tag_10', "Tag 10", 'tag_100', 3),  # Invalid tag id, value and parent,
        ('tag_20', "Tag 20", 'tag_1', 0),  # Valid
    )
    @ddt.unpack
    def test_validate(self, tag_id: str, tag_value: str, parent_id: str | None, expected: bool):
        action = CreateTag(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=tag_id,
                value=tag_value,
                index=100,
                parent_id=parent_id
            ),
            index=100
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), expected)

    def test_execute_exceeds_max_depth(self) -> None:
        """Importing a tag that would exceed TAXONOMY_MAX_DEPTH raises ValidationError and fails."""
        # Build a chain of tags at depths 0 through TAXONOMY_MAX_DEPTH (the maximum allowed depth).
        parent = None
        for i in range(TAXONOMY_MAX_DEPTH + 1):
            parent = Tag.objects.create(
                taxonomy=self.taxonomy,
                value=f"Deep Tag {i}",
                parent=parent,
                external_id=f"deep_tag_{i}",
            )
        # parent is now at depth TAXONOMY_MAX_DEPTH; a child would be at depth TAXONOMY_MAX_DEPTH + 1.
        action = CreateTag(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=f"deep_tag_{TAXONOMY_MAX_DEPTH + 1}",
                value=f"Deep Tag {TAXONOMY_MAX_DEPTH + 1}",
                parent_id=f"deep_tag_{TAXONOMY_MAX_DEPTH}",
            ),
            index=100,
        )
        with self.assertRaises(ValidationError):
            action.execute()
        self.assertFalse(
            self.taxonomy.tag_set.filter(external_id=f"deep_tag_{TAXONOMY_MAX_DEPTH + 1}").exists()
        )

    @ddt.data(
        ('tag_30', 'Tag 30', None),  # No parent
        ('tag_31', 'Tag 31', 'tag_3'),  # With parent
    )
    @ddt.unpack
    def test_execute(self, tag_id: str, value: str, parent_id: str | None):
        tag = TagItem(
            id=tag_id,
            value=value,
            parent_id=parent_id,
        )
        action = CreateTag(
            self.taxonomy,
            tag,
            index=100,
        )
        with self.assertRaises(Tag.DoesNotExist):
            self.taxonomy.tag_set.get(external_id=tag_id)
        action.execute()
        tag_obj = self.taxonomy.tag_set.get(external_id=tag_id)
        assert tag_obj.value == value
        if parent_id:
            assert tag_obj.parent.external_id == parent_id
        else:
            assert tag_obj.parent is None


@ddt.ddt
class TestUpdateParentTag(TestImportActionMixin, TestCase):
    """
    Test for 'update_parent' action
    """

    @ddt.data(
        (
            "tag_4",
            "tag_3",
            (
                "Update the parent of <Tag> (tag_4 / Tag 4) "
                "from parent <Tag> (tag_3 / Tag 3) to tag_3"
            )
        ),
        (
            "tag_3",
            "tag_2",
            (
                "Update the parent of <Tag> (tag_3 / Tag 3) "
                "from parent None to tag_2"
            )
        ),
    )
    @ddt.unpack
    def test_str(self, tag_id: str, parent_id: str, expected: str):
        tag_item = TagItem(
            id=tag_id,
            value='_',
            parent_id=parent_id,
        )
        action = UpdateParentTag(
            taxonomy=self.taxonomy,
            tag=tag_item,
            index=100,
        )
        assert str(action) == expected

    @ddt.data(
        ('tag_100', None, False),  # Tag doesn't exist on database
        ('tag_2', 'tag_1', False),  # Parent don't change
        ('tag_2', 'tag_3', True),  # Valid
        ('tag_1', None, False),  # Both parent id are None
        ('tag_1', 'tag_3', True),  # Valid
    )
    @ddt.unpack
    def test_applies_for(self, tag_id: str, parent_id: str | None, expected: bool):
        result = UpdateParentTag.applies_for(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=tag_id,
                value='_',
                parent_id=parent_id,
                index=100
            )
        )
        self.assertEqual(result, expected)

    def test_applies_for_swap_previous_id_guard(self) -> None:
        # In a swap (tag_1 <-> tag_2 external_ids), this row's new `id`
        # (tag_1) resolves via external_id lookup to the *other* tag in the
        # swap (still holding external_id=tag_1 at this point), not to the
        # tag actually being renamed (tag_2, via previous_id). Must not fire.
        result = UpdateParentTag.applies_for(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_1',
                value='Tag 2',
                previous_id='tag_2',
                parent_id='tag_3',
                index=100,
            ),
        )
        self.assertFalse(result)

    @ddt.data(
        ('tag_2', 'tag_30', 1),  # Invalid parent
        ('tag_2', None, 0),  # Without parent
        ('tag_2', 'tag_10', 0),  # Valid
    )
    @ddt.unpack
    def test_validate(self, tag_id: str, parent_id: str | None, expected: int):
        action = UpdateParentTag(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=tag_id,
                value='_',
                parent_id=parent_id,
            ),
            index=100
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), expected)

    @ddt.data(
        ('tag_4', 'tag_2'),  # Change parent
        ('tag_4', None),  # Set parent as None
        ('tag_3', 'tag_1'),  # Add parent
    )
    @ddt.unpack
    def test_execute(self, tag_id, parent_id):
        tag_item = TagItem(
            id=tag_id,
            value='_',
            parent_id=parent_id,
        )
        action = UpdateParentTag(
            taxonomy=self.taxonomy,
            tag=tag_item,
            index=100,
        )
        tag = self.taxonomy.tag_set.get(external_id=tag_id)
        if tag.parent:
            assert tag.parent.external_id != parent_id
        action.execute()
        tag = self.taxonomy.tag_set.get(external_id=tag_id)
        if not parent_id:
            assert tag.parent is None
        else:
            assert tag.parent.external_id == parent_id


@ddt.ddt
class TestRenameTag(TestImportActionMixin, TestCase):
    """
    Test for 'rename' action
    """

    @ddt.data(
        ('tag_10', 'value', False),  # Tag doesn't exist on database
        ('tag_1', 'Tag 1', False),  # Same value
        ('tag_1', 'Tag 1 v2', True),  # Valid
    )
    @ddt.unpack
    def test_applies_for(self, tag_id: str, value: str, expected: bool):
        result = RenameTag.applies_for(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=tag_id,
                value=value,
                index=100,
            )
        )
        self.assertEqual(result, expected)

    def test_applies_for_swap_previous_id_guard(self) -> None:
        # In a swap (tag_1 <-> tag_2 external_ids), this row's new `id`
        # (tag_1) resolves via external_id lookup to the *other* tag in the
        # swap (still holding external_id=tag_1 at this point), not to the
        # tag actually being renamed (tag_2, via previous_id). Must not fire.
        result = RenameTag.applies_for(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_1',
                value='Tag 2',
                previous_id='tag_2',
                index=100,
            ),
        )
        self.assertFalse(result)

    @ddt.data(
        ('Tag 2', 1),  # There is a tag with the same value on database
        ('Tag 10', 1),  # There is a tag with the same value on create action
        ('Tag 11', 1),  # There is a tag with the same value on rename action
        ('Tag 12', 0),  # Valid
    )
    @ddt.unpack
    def test_validate(self, value: str, expected: int):
        action = RenameTag(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_1',
                value=value,
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), expected)

    def test_execute(self) -> None:
        tag_id = 'tag_1'
        value = 'Tag 1 V2'
        tag_item = TagItem(
            id=tag_id,
            value=value,
        )
        action = RenameTag(
            taxonomy=self.taxonomy,
            tag=tag_item,
            index=100,
        )
        tag = self.taxonomy.tag_set.get(external_id=tag_id)
        assert tag.value != value
        action.execute()
        tag = self.taxonomy.tag_set.get(external_id=tag_id)
        assert tag.value == value


@ddt.ddt
class TestRenameTagExternalId(TestImportActionMixin, TestCase):
    """
    Test for 'rename_external_id' action
    """

    @ddt.data(
        (None, 'tag_50', False),  # No previous_id
        ('tag_1', 'tag_1', False),  # previous_id == id
        ('tag_1', 'tag_50', True),  # Valid rename
    )
    @ddt.unpack
    def test_applies_for(self, previous_id: str | None, tag_id: str, expected: bool):
        result = RenameTagExternalId.applies_for(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id=tag_id,
                value='_',
                previous_id=previous_id,
                index=100,
            )
        )
        self.assertEqual(result, expected)

    def test_validate_unmatched_previous_id(self) -> None:
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_50',
                value='Tag 50',
                previous_id='tag_100',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), 1)
        self.assertIn("Unknown previous_id (tag_100)", str(errors[0]))

    def test_validate_new_id_collides_with_db_tag(self) -> None:
        # previous_id matches tag_1, but the new id (tag_2) already belongs
        # to a different tag in the same taxonomy.
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), 1)
        self.assertIn("already exists", str(errors[0]))

    def test_validate_new_id_case_only_rename_accepted(self) -> None:
        # Regression: a case-only rename of a tag onto its own external_id
        # (previous_id="tag_1", id="TAG_1") must validate cleanly. external_id
        # is case-insensitive at the DB layer, so the existence check used to
        # find the tag's own row via previous_id and report a false
        # "already exists" collision.
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='TAG_1',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(errors, [])

    def test_validate_new_id_freed_by_queued_delete_action(self) -> None:
        # Same setup as test_validate_new_id_collides_with_db_tag (new id
        # tag_2 still exists in the DB), but this time a replace-mode delete
        # sweep has already queued tag_2 for deletion in this same import,
        # so reusing its external_id is not a real collision.
        indexed_actions = dict(self.indexed_actions)
        indexed_actions['delete'] = [
            DeleteTag(
                taxonomy=self.taxonomy,
                tag=TagItem(id='tag_2', value='Tag 2', index=1),
                index=1,
            )
        ]
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(indexed_actions)
        self.assertEqual(errors, [])

    def test_validate_new_id_exempted_by_staging(self) -> None:
        # Same setup as test_validate_new_id_collides_with_db_tag (new id
        # tag_2 still exists in the DB), but this time tag_2 is queued to be
        # staged away to a placeholder external_id in this same import (e.g.
        # as the other half of a swap), so reusing its external_id is not a
        # real collision: the staging action executes before this one.
        tag_2_pk = self.taxonomy.tag_set.get(external_id='tag_2').pk
        indexed_actions = dict(self.indexed_actions)
        indexed_actions['stage_external_id'] = [
            StageTagExternalIdForSwap(
                taxonomy=self.taxonomy,
                tag=TagItem(id='tag_1', value='Tag 2', previous_id='tag_2', index=1),
                index=1,
                target_pk=tag_2_pk,
            )
        ]
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(indexed_actions)
        self.assertEqual(errors, [])

    def test_validate_new_id_collides_with_create_action(self) -> None:
        # The new id (tag_10) matches a pending 'create' action from
        # self.indexed_actions (see TestImportActionMixin.setUp).
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_10',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), 1)
        self.assertIn("Duplicated external_id tag", str(errors[0]))

    def test_validate_new_id_collides_with_prior_rename_external_id_action(self) -> None:
        indexed_actions = dict(self.indexed_actions)
        indexed_actions['rename_external_id'] = [
            RenameTagExternalId(
                taxonomy=self.taxonomy,
                tag=TagItem(id='tag_60', value='Tag 60', previous_id='tag_3', index=1),
                index=1,
            )
        ]
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_60',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(indexed_actions)
        self.assertEqual(len(errors), 1)
        self.assertIn("Duplicated external_id tag", str(errors[0]))

    def test_validate_new_id_collides_with_prior_previous_id_action(self) -> None:
        # Two rows sharing the same previous_id both target the same old
        # tag; the second must be rejected at validate time instead of
        # crashing at execute time once the first rename has already run.
        indexed_actions = dict(self.indexed_actions)
        indexed_actions['rename_external_id'] = [
            RenameTagExternalId(
                taxonomy=self.taxonomy,
                tag=TagItem(id='tag_60', value='Tag 1', previous_id='tag_1', index=1),
                index=1,
            )
        ]
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_70',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(indexed_actions)
        self.assertEqual(len(errors), 1)
        self.assertIn("Duplicated previous_id tag", str(errors[0]))

    def test_validate_no_error_when_value_unchanged(self) -> None:
        # The row's value matches tag_1's current value, so _validate_value's
        # duplicate check is skipped, and nothing else is wrong.
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_50',
                value='Tag 1',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(errors, [])

    def test_validate_parent(self) -> None:
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_50',
                value='Tag 1',
                previous_id='tag_1',
                parent_id='tag_100',
                index=100,
            ),
            index=100,
        )
        errors = action.validate(self.indexed_actions)
        self.assertEqual(len(errors), 1)
        self.assertIn("Unknown parent tag (tag_100)", str(errors[0]))

    def test_execute(self) -> None:
        tag = self.taxonomy.tag_set.get(external_id='tag_1')
        pk = tag.pk
        tag_item = TagItem(
            id='tag_50',
            value='Tag 50',
            previous_id='tag_1',
            parent_id='tag_3',
        )
        action = RenameTagExternalId(
            taxonomy=self.taxonomy,
            tag=tag_item,
            index=100,
            target_pk=pk,
        )
        action.execute()
        tag.refresh_from_db()
        self.assertEqual(tag.pk, pk)
        self.assertEqual(tag.external_id, 'tag_50')
        self.assertEqual(tag.value, 'Tag 50')
        self.assertEqual(tag.parent.external_id, 'tag_3')


class TestStageTagExternalIdForSwap(TestImportActionMixin, TestCase):
    """
    Test for 'stage_external_id' action
    """

    def test_str(self) -> None:
        action = StageTagExternalIdForSwap(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='_',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
            target_pk=self.taxonomy.tag_set.get(external_id='tag_1').pk,
        )
        self.assertEqual(
            str(action),
            "Temporarily move tag tag_1 off its external_id, "
            "so that another row in this file can take it."
        )

    def test_repr(self) -> None:
        action = StageTagExternalIdForSwap(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='_',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
            target_pk=self.taxonomy.tag_set.get(external_id='tag_1').pk,
        )
        self.assertEqual(repr(action), "Action stage_external_id (index=100,id=tag_1)")

    def test_applies_for(self) -> None:
        result = StageTagExternalIdForSwap.applies_for(
            self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='_',
                previous_id='tag_1',
                index=100,
            ),
        )
        self.assertFalse(result)

    def test_validate(self) -> None:
        action = StageTagExternalIdForSwap(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='_',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
            target_pk=self.taxonomy.tag_set.get(external_id='tag_1').pk,
        )
        self.assertEqual(action.validate(self.indexed_actions), [])

    def test_execute(self) -> None:
        tag = self.taxonomy.tag_set.get(external_id='tag_1')
        pk = tag.pk
        action = StageTagExternalIdForSwap(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='tag_2',
                value='_',
                previous_id='tag_1',
                index=100,
            ),
            index=100,
            target_pk=pk,
        )
        action.execute()
        tag.refresh_from_db()
        self.assertEqual(tag.pk, pk)
        self.assertTrue(tag.external_id.startswith("oel-import-staging:"))


class TestDetachTag(TestImportActionMixin, TestCase):
    """
    Test for 'detach' action
    """

    def _action(self) -> DetachTag:
        return DetachTag(
            taxonomy=self.taxonomy,
            tag=TagItem(id='tag_2', value='Tag 2', index=100),
            index=100,
            target_pk=self.taxonomy.tag_set.get(external_id='tag_2').pk,
        )

    def test_str(self) -> None:
        self.assertEqual(
            str(self._action()),
            "Move tag <TagItem> (tag_2 / Tag 2) to the root first, "
            "so that the parent changes in this file can run in any order."
        )

    def test_applies_for(self) -> None:
        self.assertFalse(DetachTag.applies_for(self.taxonomy, tag=TagItem(id='tag_2', value='Tag 2', index=100)))

    def test_validate(self) -> None:
        self.assertEqual(self._action().validate(self.indexed_actions), [])

    def test_execute(self) -> None:
        """
        The tag moves to the root and keeps its pk; it is found by pk, so a
        placeholder external_id from a staging action does not matter.
        """
        action = self._action()
        tag = self.taxonomy.tag_set.get(external_id='tag_2')
        self.assertIsNotNone(tag.parent)
        # Simulate a staging action that already ran, to show DetachTag finds the tag by pk.
        self.taxonomy.tag_set.filter(pk=tag.pk).update(external_id="oel-import-staging:x")
        action.execute()
        tag.refresh_from_db()
        self.assertIsNone(tag.parent)
        self.assertEqual(tag.depth, 0)


class TestDeleteTag(TestImportActionMixin, TestCase):
    """
    Test for 'delete' action
    """

    def test_applies_for(self) -> None:
        assert not DeleteTag.applies_for(self.taxonomy, TagItem(id='_', value='_'))

    def test_validate(self) -> None:
        action = DeleteTag(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='_',
                value='_',
                index=100,
            ),
            index=100,
        )
        assert not action.validate(self.indexed_actions)

    def test_execute(self) -> None:
        tag_id = 'tag_3'
        tag_item = TagItem(
            id=tag_id,
            value='_',
        )
        action = DeleteTag(
            taxonomy=self.taxonomy,
            tag=tag_item,
            index=100,
        )
        assert self.taxonomy.tag_set.filter(external_id=tag_id).exists()
        action.execute()
        assert not self.taxonomy.tag_set.filter(external_id=tag_id).exists()


class TestWithoutChanges(TestImportActionMixin, TestCase):
    """
    Test for 'without_changes' action
    """
    def test_applies_for(self) -> None:
        result = WithoutChanges.applies_for(
            self.taxonomy,
            tag=TagItem(
                id='_',
                value='_',
                index=100,
            ),
        )
        self.assertFalse(result)

    def test_validate(self) -> None:
        action = WithoutChanges(
            taxonomy=self.taxonomy,
            tag=TagItem(
                id='_',
                value='_',
                index=100,
            ),
            index=100,
        )
        result = action.validate(self.indexed_actions)
        self.assertEqual(result, [])
