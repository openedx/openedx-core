"""
Useful utilities for testing tagging and taxonomy code.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from django.db import connection
from django.db.models import Model, QuerySet


@contextmanager
def concurrent_write(
    model: type[Model], write: Callable[[], object], queryset_method: str = "delete",
) -> Iterator[None]:
    """
    Make `write` look like another transaction committing just before a queryset delete or update of `model`.

    `queryset_method` is "delete" or "update". `write` runs just before each such call, and again
    after each savepoint rollback. A rollback here would otherwise undo it, which it could not do to another
    transaction's commit. This relies on the test running inside a transaction, as `TestCase` arranges, so that
    each attempt is a savepoint. `write` has to be safe to run more than once.
    """
    real_method = getattr(QuerySet, queryset_method)
    real_rollback = connection.savepoint_rollback

    def write_then_call(queryset: QuerySet[Any], **kwargs: Any) -> Any:
        if queryset.model is model:
            with patch.object(QuerySet, queryset_method, real_method):
                write()
        return real_method(queryset, **kwargs)

    def rollback_then_write(sid: str) -> None:
        real_rollback(sid)
        write()

    with patch.object(QuerySet, queryset_method, write_then_call):
        with patch.object(connection, "savepoint_rollback", rollback_then_write):
            yield


def pretty_format_tags(result, parent=True, external_id=False) -> list[str]:
    """
    Format the result of get_filtered_tags() to be more human readable.

    Also works with other wrappers around get_filtered_tags, like api.get_tags()
    Also works with serialized TagData from the REST API.
    """
    pretty_results = []
    for t in result:
        line = f"{t['depth'] * '  '}{t['value']} "
        if external_id:
            line += f"({t['external_id']}) "
        if parent:
            line += f"({t['parent_value']}) "
        line += "("
        if "usage_count" in t:
            line += f"used: {t['usage_count']}, "
        line += f"children: {t['child_count']}"
        line += ")"
        pretty_results.append(line)
    return pretty_results
