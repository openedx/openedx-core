"""
Tests for working out an order to create Containers in.

These tests are strictly for the ordering module, and therefore don't need a
database to run.
"""
import random
from datetime import datetime, timezone
from unittest import TestCase

from openedx_content.applets.backup_restore.ordering import order_containers
from openedx_content.applets.backup_restore.schema import EntityInputData

CREATED = datetime(2026, 4, 8, 15, 22, 12, 780012, tzinfo=timezone.utc)


def container(key: str, *children_by_version) -> EntityInputData:
    """A Container that has one version for each list of children given."""
    return EntityInputData.model_validate({
        "key": key,
        "created": CREATED,
        "container": {"unit": {}},
        "versions": [
            {"version_num": version_num, "title": key, "container": {"children": children}}
            for version_num, children in enumerate(children_by_version, start=1)
        ],
    })


def component(code: str) -> EntityInputData:
    return EntityInputData.model_validate({
        "key": f"xblock.v1:html:{code}",
        "created": CREATED,
        "component": {"namespace": "xblock.v1", "type_name": "html", "component_code": code},
    })


class OrderContainersTest(TestCase):
    """Tests for order_containers()."""

    def assert_children_first(self, entities, ordered_keys):
        """Check that nothing comes before something that it holds."""
        position = {key: index for index, key in enumerate(ordered_keys)}
        for entity in entities:
            for version in entity.versions:
                for child_key in version.container.children if version.container else []:
                    if child_key in position:
                        assert position[child_key] < position[entity.key], (
                            f"{entity.key} was placed before its child {child_key}"
                        )

    def test_nothing_to_order(self):
        assert order_containers([]) == ([], {})

    def test_components_are_left_out(self):
        assert order_containers([component("a"), component("b")]) == ([], {})

    def test_children_come_before_parents(self):
        entities = [
            container("section", ["subsection"]),
            container("subsection", ["unit-b", "unit-a"]),
            container("unit-a", ["xblock.v1:html:intro"]),
            container("unit-b", []),
            component("intro"),
        ]
        ordered_keys, stuck = order_containers(entities)

        assert ordered_keys == ["unit-a", "unit-b", "subsection", "section"]
        assert stuck == {}

    def test_container_with_no_versions(self):
        ordered_keys, stuck = order_containers([container("empty")])

        assert ordered_keys == ["empty"]
        assert stuck == {}

    def test_every_version_counts(self):
        """
        A child only has to be in one version of the parent to come first.

        We create all of a Container's versions, so all of the children that it
        ever had need to exist by then.
        """
        entities = [
            container("parent", ["old-child"], ["new-child"]),
            container("old-child", []),
            container("new-child", []),
        ]
        ordered_keys, stuck = order_containers(entities)

        assert ordered_keys == ["new-child", "old-child", "parent"]
        assert stuck == {}

    def test_child_that_is_missing_holds_nothing_up(self):
        """That's somebody else's problem to report."""
        ordered_keys, stuck = order_containers([container("unit", ["not-in-the-archive"])])

        assert ordered_keys == ["unit"]
        assert stuck == {}

    def test_shared_child(self):
        entities = [
            container("top", ["left", "right"]),
            container("left", ["shared"]),
            container("right", ["shared"]),
            container("shared", []),
        ]
        ordered_keys, stuck = order_containers(entities)

        assert ordered_keys == ["shared", "left", "right", "top"]
        assert stuck == {}

    def test_order_does_not_depend_on_input_order(self):
        entities = [
            container("section-1", ["subsection-1", "subsection-2"]),
            container("section-2", ["subsection-2"]),
            container("subsection-1", ["unit-1", "unit-2"]),
            container("subsection-2", ["unit-2", "unit-3"]),
            container("unit-1", []),
            container("unit-2", []),
            container("unit-3", []),
        ]
        expected, _stuck = order_containers(entities)
        self.assert_children_first(entities, expected)

        shuffler = random.Random(2026)
        for _attempt in range(10):
            shuffled = list(entities)
            shuffler.shuffle(shuffled)
            assert order_containers(shuffled) == (expected, {})

    def test_container_that_holds_itself(self):
        ordered_keys, stuck = order_containers([container("loner", ["loner"]), container("fine", [])])

        assert ordered_keys == ["fine"]
        assert stuck == {"loner": {"loner"}}

    def test_loop_and_what_holds_it(self):
        """
        Whatever contains a loop is stuck too, waiting on the part that loops.
        """
        entities = [
            container("top", ["a", "fine"]),
            container("a", ["b"]),
            container("b", ["a", "fine"]),
            container("fine", []),
        ]
        ordered_keys, stuck = order_containers(entities)

        assert ordered_keys == ["fine"]
        assert stuck == {"top": {"a"}, "a": {"b"}, "b": {"a"}}

    def test_duplicate_keys_are_merged(self):
        """
        Two definitions of one Container are a problem, but not ours.

        Validation reports that separately. Here, we only have to not fall over,
        and not report a loop that isn't there.
        """
        entities = [
            container("unit", ["child-1"]),
            container("unit", ["child-2"]),
            container("child-1", []),
            container("child-2", []),
        ]
        ordered_keys, stuck = order_containers(entities)

        assert ordered_keys == ["child-1", "child-2", "unit"]
        assert stuck == {}
