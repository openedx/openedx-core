.. _openedx-learning-adr-0009:

9. Evaluating and Tracking Pathway Fulfillment
==============================================

Status
------

Draft

Context
-------

**Pathway structure.** A Pathway and each of its Pathway Items are separately versioned and published. A published
Pathway version lists Items without pinning their versions, so the requirements in force for learners are: the Items
listed by the published Pathway version, each as defined by its own published version. An Item version holds zero or
more fulfillment options. Meeting any one option fulfills the Item. The only ``FulfillmentOption`` sub-type today is
passing one specific course run. Further types are expected, defined in this repository, in ``openedx-platform``, or in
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
- Pathway completion is permanent. Once recorded, it is not undone by later changes to grades or to the Pathway, only by
  deliberate staff intervention.
- Staff can waive an Item for a learner, with a recorded reason. This is not something authors configure per Item.
- Uninstalling a plugin that defines a ``FulfillmentOption`` sub-type must not lose the record of what learners
  fulfilled through it.
- Learner-facing pages must not run plugin code to work out fulfillment. A faulty plugin must not be able to break or
  slow the learner dashboard or the Pathway outline.

Decision and Consequences
-------------------------

We will store what each learner has fulfilled, and keep that record current by reacting to changes as they happen.
Reading it will never involve working anything out.

When something happens that might change whether a learner meets a fulfillment option, we ask the option's type
whether they meet it now, and write the answer down as a row saying "this learner has fulfilled this Item". The
outline, the dashboard and Pathway completion then read those rows and nothing else. This is the shape of grading
in the platform: sources report in, the result is stored, and everything downstream trusts what is stored.

.. Run `dot -Tsvg images/pathway-fulfillment-flow.dot > images/pathway-fulfillment-flow.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-flow.dot`.

.. image:: images/pathway-fulfillment-flow.svg
   :alt: How fulfillment is synced, stored and read
   :width: 100%

Two properties follow from this shape, and they are the reason for choosing it. Learner-facing pages run no plugin code,
because all of it sits behind one function that only runs in event handlers, background tasks and staff actions. And a
``FulfillmentOption`` sub-type has exactly one piece of logic to write, because every situation that could change
fulfillment asks it the same question.

The rest of this section walks through the pieces: what a fulfillment row holds, how rows are kept current, how
staff waive an Item, and how Pathway completion is built on top.

What is stored
~~~~~~~~~~~~~~

A ``PathwayItemFulfillment`` row, in ``openedx_learning``, ties a learner to a Pathway Item. An Item is fulfilled
for a learner when they have at least one row for it that is marked ``valid``.

.. Run `dot -Tsvg images/pathway-fulfillment-models.dot > images/pathway-fulfillment-models.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-models.dot`.

.. image:: images/pathway-fulfillment-models.svg
   :alt: The fulfillment models and what they refer to
   :width: 100%

The row belongs to the Item, not to a version of the Item or of the Pathway. Authors can publish new versions of
either and a learner's fulfillment carries across.

Each row also records how the Item was fulfilled. ``type_code`` names the ``FulfillmentOption`` sub-type, and
``fulfilled_by_key_string`` is a short string chosen by that type to identify the specific thing, such as a course
key. A learner has at most one row per Item, type and key string. The row links to the fulfillment option it was
last checked against, but that link is not its identity: options are copied into new rows each time an Item gets a
new version, so "passing course run A" is a different option row from one version to the next. The key string is
what stays the same.

Two timestamps are kept. ``fulfilled_at`` is when the fulfillment took effect, as reported by the ``FulfillmentOption``
sub-type, and ``created`` is when the row was written. They differ whenever earlier work is recorded later, which is
common: a learner who passed a course last year and enrolls in a Pathway today gets a row created today with last year's
``fulfilled_at``.

A type that wants to keep more detail defines a model extending the base row. The course run type keeps the
learner's percent and letter grade this way. Core only ever reads the base row, so it does not need to know which
extensions exist. If a plugin is uninstalled, its base rows stay, still labelled with their ``type_code`` and
still counting. They simply cannot be re-checked until the plugin returns.

How rows are kept current
~~~~~~~~~~~~~~~~~~~~~~~~~

Each ``FulfillmentOption`` sub-type supplies one **evaluator**. Given an option and some learners, it reports which of
them meet the option right now, with the effective time and any detail the type wants to keep. Evaluators are registered
by type code, separately from the option model. That separation lets the platform supply the evaluator for course run
options, whose model lives in this repository but whose answer depends on grades.

One function, ``sync_fulfillments(options, users)``, calls the evaluators and writes the results. If a learner
meets an option, their row is created or marked valid. If they do not, an existing row is marked not valid. Rows
are never deleted. Nothing else writes these rows.

So a fulfillment can lapse and come back, and whether it does is up to the type. For course runs it does: a
learner who stops passing has the Item return to unfulfilled, and passing again restores it.

``sync_fulfillments`` is called whenever fulfillment may have changed:

- **An event from the FulfillmentOption sub-type's source.** For course runs, the platform handles
  ``COURSE_PASSING_STATUS_UPDATED`` and syncs that learner against that course run. The handler does not interpret
  the event. It treats it only as a prompt to ask the evaluator. Passing, lapsing and repeated events therefore all
  take the same path, and a missed event is corrected by the next one.
- **Pathway enrollment.** The Pathway's published options are synced for the new learner. This is how earlier work
  comes to count.
- **Publishing an Item version.** Its options are synced for every learner enrolled in the Pathway.
- **A staff "re-evaluate" action** in the Django admin, on fulfillment rows or on enrollments. This is the tool
  for the rare case where stored fulfillment no longer matches its source, such as after an operation that changes
  grades without emitting an event.

Only learners enrolled in the Pathway are synced. The enrollment and publish cases run as background tasks, and
evaluator errors are caught and logged per type. A faulty evaluator therefore cannot fail an enrollment or a
publish, or stop other types from syncing. Publishing a change to a large Pathway is not instantaneous for
learners as a result: fulfillment appears as the task works through enrollments.

**Removing an option does not remove what learners earned through it.** If an author publishes an Item version
that no longer offers course run A, learners with a valid row for run A keep it, and the Item stays fulfilled for
them. The row keeps its link to the last option it was checked against, and continues to be synced against that
option when its source reports a change. A learner who later stops passing run A still has the fulfillment lapse.
Once lapsed, it cannot return, since the option is no longer offered.

The example below follows one learner's row for run A through three versions of an Item. The row is the same row
throughout. Only its validity, and the option it was last checked against, change. The last step shows a waiver,
described in the next section, being added alongside it.

.. Run `dot -Tsvg images/pathway-fulfillment-example.dot > images/pathway-fulfillment-example.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-example.dot`.

.. image:: images/pathway-fulfillment-example.svg
   :alt: One learner's fulfillment of an Item across three versions of it, ending with a staff waiver
   :width: 100%

Between syncs, stored rows are trusted. Nothing re-checks a row before using it. Staff cannot mark an evaluated
row invalid by hand either. If a learner meets an option the author published, the Item is fulfilled, and the way
to disagree with that is to change the option or the learner's grade. The cost of this trust is that a row can be
out of step with its source for a while. For course runs this means the Pathway holds a copy of a fact the
platform also stores, and the two are reconciled by the next event or by a staff re-evaluation.

Waivers
~~~~~~~

Staff can waive an Item for a learner. A waiver is a fulfillment row like any other, with the reserved type code
``manual`` and no option or key string. Its extension model, ``ManualPathwayItemFulfillment``, adds ``created_by``
and ``reason``.

A waiver is deliberately not a kind of fulfillment option. An option is part of the Item's published definition
and applies to every learner. A waiver is granted to one learner, and every Item can be waived without authors
configuring anything.

In the Django admin, all fulfillment rows are listed read-only so staff can see the whole picture. The only way to
add one is through the manual model, whose form creates the base row and the extension together and records who
granted it. Syncing never touches waivers. Staff withdraw one by marking it not valid, and a learner may be given
more than one for the same Item.

Pathway completion
~~~~~~~~~~~~~~~~~~

Completion is built from the rows in two steps.

``requirements_satisfied(pathway, user)`` is a query. It is true when the Pathway has a published version that lists at
least one Item, and the learner has a valid fulfillment for every listed Item. It knows nothing about
``FulfillmentOption`` sub-types. A listed Item that has lost its published version has no options left to meet, so it
gains no new fulfillments, but learners who already fulfilled it still have.

``evaluate_completion(pathway, user)`` turns that into a permanent record. If the learner is enrolled, has no
completion record for the Pathway, and their requirements are satisfied, it writes one. There is at most one per
learner and Pathway. A completion event is emitted once, after the record is committed, and whatever follows from
completion, such as issuing a credential, responds to that event. ``evaluate_completion`` is called whenever
requirements may have become satisfied: after a sync or a waiver changes a learner's rows, and for every enrolled
learner after a Pathway version is published.

Completion is one-way. If a fulfillment lapses or a waiver is withdrawn afterwards, the completion record stays.
The fulfillment rows continue to tell the truth about the present, so a learner who has completed a Pathway may
later show an unfulfilled Item in it. The outline should take an Item's passed state from its fulfillment row, so
that what a learner sees agrees with what completion was computed from. The other statuses shown for a course,
such as "not started", describe enrollment and dates and are not part of this decision.

Adding a FulfillmentOption sub-type
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A new type, whether in this repository, the platform or a plugin, provides three things: an option model, an
evaluator, and a handler that calls ``sync_fulfillments`` when its source changes. It may also provide an
extension model for extra detail. It does not need to know about Pathway versions, enrollment, completion or
waivers.

Alternatives Considered
-----------------------

**Compute fulfillment on demand from the learner's grades.** Item fulfillment would not be stored. Each page load or
completion check would read passing state from the platform through a provider configured in Django settings. This
avoids duplicating grade state. It was not chosen because every read would call code outside this repository, and with
plugin-defined ``FulfillmentOption`` sub-types that would put plugin code in the path of learner-facing requests. It
also gives waivers and uninstalled ``FulfillmentOption`` sub-types nowhere to live.

**Model the waiver as a FulfillmentOption sub-type.** An override option would sit alongside the course run options
on an Item. It was not chosen for the reasons given under Waivers above.
