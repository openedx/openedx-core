.. _openedx-learning-adr-0009:

9. Evaluating and Tracking Pathway Fulfillment
==============================================

Status
------

Draft

Context
-------

**Pathway structure.** A Pathway and each of its Pathway Items are separately versioned and published. A published
Pathway version lists Items without pinning their versions, so the requirements in force for learners are: the
Items listed by the published Pathway version, each as defined by its own published version. An Item version holds
zero or more fulfillment options. Meeting any one option fulfills the Item. The only option type today is passing
one specific course run. Further types are expected, defined in this repository, in ``openedx-platform``, or in
third-party plugins.

**Enrollment.** A ``PathwayEnrollment`` in ``openedx_catalog`` ties a learner to a Catalog Pathway.

**Layering.** ``openedx-core`` never imports ``openedx-platform``. Course grades live in the platform, so anything
in this repository that depends on a grade needs the platform to supply it.

**How the platform reports passing.** The platform stores each learner's course grade and recalculates it when
a score, the grading policy, or the learner's cohort or enrollment track changes. After every recalculation it
emits ``COURSE_PASSING_STATUS_UPDATED``, which states whether the learner is passing at that moment. The event
reports state, not a transition: it is emitted again on later recalculations whether or not anything changed. A
few operations change a learner's standing without emitting it, such as a support-initiated course reset.

**How the platform computes grades.** Grading is a useful precedent. A block reports its own score, which is
stored. Subsection and course grades are then rolled up from stored scores and never by calling block code. The
roll-up trusts what is stored. When stored scores are suspected to be wrong, staff explicitly rescore, which asks
the block to recompute and report again.

**Requirements.**

- A Pathway is complete for a learner when every Item listed in it is fulfilled.
- Work done before enrolling in the Pathway counts.
- Published changes to a Pathway or its Items reach learners who are already enrolled.
- If a learner stops passing a course, the Items it fulfilled return to unfulfilled.
- Pathway completion is permanent. Once recorded, it is not undone by later changes to grades or to the Pathway,
  only by deliberate staff intervention.
- Staff can waive an Item for a learner, with a recorded reason. This is not something authors configure per Item.
- Uninstalling a plugin that defines a fulfillment option type must not lose the record of what learners fulfilled
  through it.
- Learner-facing pages must not run plugin code to work out fulfillment. A faulty plugin must not be able to break
  or slow the learner dashboard or the Pathway outline.

Decision and Consequences
-------------------------

1. **Item fulfillment is stored.** A ``PathwayItemFulfillment`` row in ``openedx_learning`` records that a learner
   fulfilled a Pathway Item. Its fields:

   - ``user`` and ``pathway_item``. The Item link restricts deletion, so learner records block removal of the Item.
   - ``fulfillment_option``: the option that was met. Null for a waiver.
   - ``type_code``: the registered code of the option type, or the reserved value ``manual``.
   - ``source_key``: a short string chosen by the option type to identify what did the fulfilling, such as a course
     key. Null for a waiver. ``user``, ``pathway_item``, ``type_code`` and ``source_key`` are unique together.
   - ``fulfilled_at``: when the fulfillment took effect, as reported by the option type.
   - ``created``: when the row was written. The two differ when earlier work is recorded later.
   - ``valid``: whether the row currently counts.

   The row points at the Item, not at an Item version or a Pathway version, so a fulfillment carries across new
   versions of both. Because options are copied into new rows for each Item version, ``source_key`` is what
   identifies "the same fulfillment" across versions, and not the ``fulfillment_option`` link.

   An Item is fulfilled for a learner when they have at least one valid row for it. The table is the single source
   for every read: the outline, the dashboard, and Pathway completion.

2. **Each option type supplies one evaluator.** Given an option and a set of learners, the evaluator reports which
   of them currently meet the option, with the effective time and any type-specific detail. Types are registered by
   ``type_code``. An evaluator is registered against a type code separately from the option model, so that the
   platform can supply the evaluator for the course run option, whose model lives in this repository.

3. **One function writes fulfillment.** ``sync_fulfillments(options, users)`` calls the evaluator for each option
   and creates or updates the matching rows. If the evaluator reports that a learner meets the option, the row is
   created or marked valid. If it reports that they do not, an existing row is marked not valid. Rows are never
   deleted. Nothing else writes non-manual rows.

   This means fulfillment can lapse and return, and each type decides whether that can happen. For course runs, a
   learner who stops passing has their Item return to unfulfilled, and passing again restores it.

4. **Fulfillment is synced when it may have changed**, and never on a read:

   - *An event from the option type's source.* For course runs, the platform handles
     ``COURSE_PASSING_STATUS_UPDATED`` by finding the published options for that course run and syncing them for
     that one learner. The handler does not interpret the event. It only uses it as a prompt to sync, so passing,
     lapsing and repeated events all take the same code path, and a missed event is corrected by the next one.
   - *Pathway enrollment.* The Pathway's published options are synced for the new learner. This is how earlier work
     comes to count.
   - *Publishing an Item version.* Its options are synced for every learner enrolled in the Pathway.
   - *A staff action.* The Django admin offers a "re-evaluate" action on fulfillment rows and on enrollments. It is
     the tool for correcting stored fulfillment that no longer matches its source.

   Fulfillment is only synced for learners enrolled in the Pathway. The enrollment and publish cases run as
   background tasks, so a failing evaluator cannot fail an enrollment or a publish. Evaluator errors are caught and
   logged per type, so one faulty type does not stop the others.

5. **Stored fulfillment is trusted.** Like grade roll-up, Pathway code does not re-check stored rows before using
   them. Where a source changes without an event, the row stays as it was until the next event or until staff
   re-evaluate. Staff cannot mark a non-manual row invalid by hand. If a learner meets a published option, the
   Item is fulfilled, and the remedy for disagreeing with that is to change the option or the learner's grade.

6. **Types may extend the row.** A type that needs to keep more detail defines a model that extends
   ``PathwayItemFulfillment``. ``CourseRunPathwayItemFulfillment`` adds the learner's percent and letter grade at
   the time of the last sync. Core reads only the base row. If a plugin is uninstalled, its base rows remain,
   still identified by ``type_code``, and keep their last state. They cannot be re-evaluated until the plugin
   returns.

7. **A waiver is a fulfillment, not an option.** ``ManualPathwayItemFulfillment`` extends
   ``PathwayItemFulfillment`` with ``created_by`` and ``reason``. It applies to the Item regardless of which options
   the Item has, so authors do not configure it. In the Django admin, fulfillment rows are listed read-only, and
   the only way to add one is through the manual model, whose form creates both rows together. Syncing never
   touches manual rows. Staff can withdraw a waiver by marking it not valid. Several waivers may exist for the same
   learner and Item.

8. **Pathway completion is a query over stored rows.** ``requirements_satisfied(pathway, user)`` is true when the
   Pathway has a published version that lists at least one Item, and the learner has a valid fulfillment for every
   listed Item. It runs no plugin code. A listed Item that has lost its published version has no options to sync,
   so it gains no new fulfillments, but existing valid rows for it still count.

9. **Completion is recorded once.** ``evaluate_completion(pathway, user)`` records a completion when the learner
   is enrolled, has no completion record for the Pathway, and ``requirements_satisfied`` is true. The record is
   unique per learner and Pathway. A completion event is emitted once, after the record is committed, and
   anything that follows from completion, such as a credential, responds to that event.
   ``evaluate_completion`` is called whenever requirements may have become satisfied: after a sync or a waiver
   changes a learner's rows, and for all enrolled learners after a Pathway version is published.

   Completion is not withdrawn when a fulfillment later lapses or a waiver is withdrawn. The fulfillment rows
   continue to reflect the current state, so a completed learner may show an unfulfilled Item.

Further consequences:

- Learner-facing pages read rows and nothing else. Plugin code runs only inside ``sync_fulfillments``, which runs
  in event handlers, background tasks, and staff actions.
- Course run fulfillment duplicates a fact the platform already stores, namely whether the learner is passing. The
  two can disagree for a time. The re-evaluate action and the next passing-status event both resolve it.
- Publishing an Item change to a large Pathway is not instantaneous for learners. Fulfillment and completion appear
  as the background task works through enrollments.
- The outline should show an Item as passed based on its fulfillment row, so that what the learner sees agrees
  with what completion is computed from. Other statuses shown for a course, such as not started, are not
  fulfillment and are outside this decision.
- A new option type needs three things: an option model, an evaluator, and something that calls
  ``sync_fulfillments`` when its source changes.

Alternatives Considered
-----------------------

**Compute fulfillment on demand from the learner's grades.** Item fulfillment would not be stored. Each page load
or completion check would read passing state from the platform through a provider configured in Django settings.
This avoids duplicating grade state. It was not chosen because every read would call code outside this repository,
and with plugin-defined option types that would put plugin code in the path of learner-facing requests. It also
gives waivers and uninstalled option types nowhere to live.

**Model the waiver as a fulfillment option type.** An override option would sit alongside the course run options
on an Item. It was not chosen because a waiver is granted to one learner, while an option is part of the Item's
published definition and applies to everyone. Every Item should be waivable without authors adding anything to it.
