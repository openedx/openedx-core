"""
Working out an order to create Containers in.

A Container can only be created after everything that it holds, in any of its
versions, since each version is created with its list of children. So Units have
to come before the Subsections that hold them, and so on up. We work that out
from what the Containers say they hold rather than from their types, so that it
goes on working when new types of Container come along.

Both ``validation.py`` and ``loading.py`` need this. Validation uses it to find
out whether there *is* such an order, and loading uses the order itself.
"""
from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable

from .schema import EntityInputData


def order_containers(entities: Iterable[EntityInputData]) -> tuple[list[str], dict[str, set[str]]]:
    """
    Sort the Containers in ``entities`` so that children come before parents.

    Returns an ``(ordered_keys, stuck)`` tuple:

    * ``ordered_keys`` are the keys of the Containers that can be created, in an
      order that's safe to create them in.
    * ``stuck`` has the Containers that can't be created at all, because they
      contain themselves, or contain something that does. It maps the key of
      each one to the keys of the children that it is stuck waiting for, which
      are always in ``stuck`` themselves. It's empty for any input that has
      passed validation.

    Entities that aren't Containers are left out. They hold nothing, so they can
    all be created before any of these.

    The order is the same every time for the same set of entities, no matter
    what order they're given to us in.

    This takes time in proportion to the number of Containers and children, and
    it doesn't recurse, so that an archive with very deep nesting can't run us
    out of stack.
    """
    # What each Container holds, in any of its versions.
    children_of: dict[str, set[str]] = {}
    for entity in entities:
        if entity.container is None:
            continue
        children = children_of.setdefault(entity.key, set())
        for version in entity.versions:
            if version.container is not None:
                children.update(version.container.children)

    # A child that isn't a Container can't hold anything up, so we only need to
    # keep track of the children that are in children_of too.
    parents_of: dict[str, list[str]] = defaultdict(list)
    waiting_on: dict[str, int] = {}
    for key in sorted(children_of):
        container_children = children_of[key] & children_of.keys()
        waiting_on[key] = len(container_children)
        for child_key in sorted(container_children):
            parents_of[child_key].append(key)

    # Start with every Container that has no other Container to wait for. As we
    # place each one, whatever was only waiting for that one becomes ready too.
    ordered_keys: list[str] = []
    ready = deque(key for key, count in waiting_on.items() if count == 0)
    while ready:
        key = ready.popleft()
        ordered_keys.append(key)
        del waiting_on[key]
        for parent_key in parents_of[key]:
            waiting_on[parent_key] -= 1
            if waiting_on[parent_key] == 0:
                ready.append(parent_key)

    # Anything that we never got to is in a loop, or contains something that is.
    stuck = {
        key: {child_key for child_key in children_of[key] if child_key in waiting_on}
        for key in waiting_on
    }
    return ordered_keys, stuck
