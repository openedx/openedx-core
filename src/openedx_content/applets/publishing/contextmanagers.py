"""
Context Managers for internal use in the publishing app.

Do not use this directly outside the publishing app. Use the public API's
bulk_draft_changes_for instead (which will invoke this internally).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from django.db.transaction import atomic

from .models import DraftChangeLog, LearningPackage

# The stack of active DraftChangeLogs, innermost last. This is a tuple rather
# than a list so that it's never modified in place: a context copied from this
# one (by asgiref or contextvars.copy_context(), for example) holds a reference
# to the same object, and must not see entries that were pushed after the copy.
_active_draft_change_logs: ContextVar[tuple[DraftChangeLog, ...]] = ContextVar(
    "_active_draft_change_logs", default=()
)


def get_active_draft_change_log(learning_package_id: int) -> DraftChangeLog | None:
    """
    Get the active DraftChangeLog for new DraftChangeLogRecords.

    This is expected to be called internally by the publishing API when it
    modifies Drafts. If there is no active DraftChangeLog, this method will
    return None, and the caller should create their own DraftChangeLog.
    """
    # Find the most recently created DraftChangeLog *that matches the
    # learning_package_id*. This is for two reasons:
    #
    # 1. We might nest operations so that we're working across multiple
    #    LearningPackages at once, e.g. copying content from different
    #    libraries and importing them into another library.
    # 2. It's a guard in case we somehow got the global state management
    #    wrong. We want the failure mode to be "we didn't find the
    #    DraftChangeLog you were looking for, so make another one and suffer
    #    a performance penalty", as opposed to, "we accidentally gave you a
    #    DraftChangeLog for an entirely different LearningPackage, and now
    #    your Draft data is corrupted."
    for draft_change_log in reversed(_active_draft_change_logs.get()):
        if draft_change_log.learning_package_id == learning_package_id:
            return draft_change_log

    # If we got here, then either there are no active DraftChangeLogs, or none
    # of them are for the correct LearningPackage.
    return None


@contextmanager
def draft_change_log_context(
    learning_package_id: LearningPackage.ID,
    changed_at: datetime | None = None,
    changed_by: int | None = None,
    exit_callbacks: list[Callable[[DraftChangeLog], None]] | None = None,
) -> Iterator[DraftChangeLog]:
    """
    Context manager for batching draft changes into DraftChangeLogs.

    🛑 This is a PRIVATE implementation. Outside of the publishing app, clients
    should use the bulk_draft_changes_for() API call instead of using this
    manager directly, since this is a bit experimental and the implementation
    may shift around a bit.

    The main idea is that we want to create a context manager that will keep
    track of what the "active" DraftChangeLog is for a given LearningPackage.
    The problem is that declaring the context can happen many layers higher in
    the stack than doing the draft changes. For instance, imagine::

        with bulk_draft_changes_for(learning_package.id):
            for section in course:
                update_section_drafts(learning_package_id, section)

    In this hypothetical code block, update_section_drafts might call a function
    to update sequences, which calls something to update units, etc. Only at the
    very bottom layer of the stack will those code paths actually alter the
    drafts themselves. It would make the API too cumbersome to explicitly pass
    the active DraftChangeLog through every layer. So instead, we keep the
    active DraftChangeLog in a global (ContextVar) so that the publishing API
    draft-related code can access it later via get_active_draft_change_log().

    Since it is possible to nest these contexts, the ContextVar holds a stack of
    the DraftChangeLogs that have been created. Entering a context pushes onto
    it, and leaving the context restores it to what it was before.

    Everything happens inside a Django atomic block, since any operation on
    multiple Drafts as part of a DraftChangeLog will want to be an atomic
    operation. That block wraps the whole context, including the creation of
    the DraftChangeLog and the exit_callbacks, so that Django always gets to
    commit or roll back, whatever raises.

    The exit_callbacks are a way to run parent/child side-effect creation, since
    this is a lower-level part of the code that doesn't understand what
    containers are. They are only run if the block didn't raise, because the
    transaction is about to be rolled back in that case.
    """
    if changed_at is None:
        changed_at = datetime.now(tz=timezone.utc)

    with atomic(savepoint=False):
        draft_change_log = DraftChangeLog.objects.create(
            learning_package_id=learning_package_id,
            changed_by_id=changed_by,
            changed_at=changed_at,
        )
        token = _active_draft_change_logs.set(_active_draft_change_logs.get() + (draft_change_log,))
        try:
            yield draft_change_log
        finally:
            _active_draft_change_logs.reset(token)

        for exit_callback in exit_callbacks or []:
            exit_callback(draft_change_log)

        # Edge case: the draft changes that accumulated during our context
        # cancel each other out, and there are no actual DraftChangeLogRecords
        # at the end. In this case, we might as well delete the entire
        # DraftChangeLog.
        if not draft_change_log.records.exists():
            draft_change_log.delete()
