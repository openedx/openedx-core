.. _openedx-learning-adr-0009:

9. Evaluating and Syncing Pathway Item Fulfillment
##################################################

.. Run `dot -Tsvg images/pathway-fulfillment-nutshell.dot > images/pathway-fulfillment-nutshell.svg` to regenerate
   the diagram after making changes to `images/pathway-fulfillment-nutshell.dot`.

.. image:: images/pathway-fulfillment-nutshell.svg
   :alt: Plugins push fulfillment into core, in place of core pulling fulfillment from plugins
   :width: 100%

.. contents::
   :local:
   :depth: 3

Status
******

Accepted

Supersedes :ref:`openedx-learning-adr-0006`.

Context
*******

**Pathway structure.** A Pathway and each of its Pathway Items are separately versioned and published. A published
Pathway version lists Items without pinning their versions, so the requirements in force for learners are: the Items
listed by the published Pathway version, each as defined by its own published version. An Item version holds zero or
more fulfillment options. Meeting any one option fulfills the Item. An Item version's options are ordered by priority,
the order plays no part in fulfillment; it just decides which option a learner starts on when they begin the Item, and
breaks ties over which option to show them afterwards.

**Course runs.** The only ``FulfillmentOption`` sub-type today is passing one specific course run. Authors list the
runs that count for an Item one by one, and the runs may belong to different catalog courses. The list is explicit,
and not "any run of this course", so that older runs of a course do not count automatically. Alongside each course
run, authors pick the enrollment track to enroll the learner in, if the course has several. Further sub-types are
expected, defined in this repository, in ``openedx-platform``, or in third-party plugins.

**Enrollment.** A ``PathwayEnrollment`` in ``openedx_catalog`` ties a learner to a Catalog Pathway.

**Layering.** ``openedx-core`` never imports ``openedx-platform``. Course grades live in the platform, so anything
in this repository that depends on a grade needs the platform to supply it.

**How the platform reports passing.** Each time the platform recalculates a learner's course grade, it emits
``COURSE_PASSING_STATUS_UPDATED``, which states whether the learner is passing at that moment. The event reports
state, not a transition: it is emitted again on later recalculations whether or not anything changed. A few
operations change a learner's standing without emitting it.

**How the platform computes grades.** Grading is a useful precedent. A block reports its own score, which is
stored. Subsection and course grades are then rolled up from stored scores and never by calling block code. The
roll-up trusts what is stored. When stored scores are suspected to be wrong, staff explicitly rescore, which asks
the block to recompute and report again.

**Requirements.**

* Work done before enrolling in the Pathway counts.
* Published changes to a Pathway or its Items reach learners who are already enrolled.
* If a learner stops passing a course, the Items it fulfilled return to unfulfilled.
* If an author removes a fulfillment option from an Item, learners who had already fulfilled the Item through that
  option keep it, until they stop meeting the removed option. Learners who had not yet met it can no longer use it.
* Learners see more than fulfilled or not. For a course in a Pathway, the learner dashboard shows one of Not Started,
  In Progress, Passed and Not Passed.
* Staff can waive an Item for a learner, with a recorded reason. This is not something authors configure per Item.
* Fulfillment can lead to a credential, so it must be auditable. Staff can see when and why a learner gained or lost
  fulfillment of an Item.
* Uninstalling a plugin that defines a ``FulfillmentOption`` sub-type must not lose the record of what learners
  fulfilled through it.
* Learner-facing pages must not run plugin code to recalculate fulfillment. A faulty plugin must not be able to break or
  slow the learner dashboard or the Pathway outline.

Decision and Consequences
*************************

We will store what each learner has fulfilled, and keep that record current by reacting to changes as they happen.
A learner's status for any item can be read without evaluating any business logic.

When something happens that might change whether a learner meets a fulfillment option, we ask the option whether
they meet it now. If the answer has changed, we append it to a history, and bring the learner's **status** for that
Item up to date. The outline, the dashboard and the check for whether a whole Pathway is fulfilled then read
statuses and nothing else. This is similar to what openedx-platform grading does: grades are computed when
component scores change, and other parts of the system trust those grades rather than always re-computing them
on demand.

.. Run `dot -Tsvg images/pathway-fulfillment-flow.dot > images/pathway-fulfillment-flow.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-flow.dot`.

.. image:: images/pathway-fulfillment-flow.svg
   :alt: How fulfillment is synced, stored and read
   :width: 100%

Two important and desirable consequences follow from this:

1. GETs of learner-facing pages don't run plugin code. Plugged-in fulfillment
   options are evaluated only by event handlers and staff actions.
2. A learner's Item status and status audit history are preserved regardless of the
   integrity of the underlying fulfillment criteria, even in cases where the source
   data is destructively modified or made unavailable (e.g., a fulfillment plugin is
   uninstalled).

Does this mean an Item's status can drift from its source data? Not on purpose. Whenever a source is synced, the
status follows whatever the evaluator reports, whether that grants fulfillment or takes it away. There is no
"stickiness" at this layer. If a fulfillment source wants a learner to keep credit after the underlying data
changes, it needs to implement that itself (for example, the platform can freeze grades once a course has ended).
Apart from syncing, an Item's status only changes when staff grant or withdraw a waiver, when staff withdraw
fulfillment by hand, or when an author removes an option that a learner was partway through. All three are
described below.

Models
======

All of these live in ``openedx_learning``.

Item content
------------

These models define what it takes to fulfill an Item.

.. Run `dot -Tsvg images/pathway-item-content-models.dot > images/pathway-item-content-models.svg` to regenerate
   the diagram after making changes to `images/pathway-item-content-models.dot`.

.. image:: images/pathway-item-content-models.svg
   :alt: The Item, its versions, its fulfillment options, which versions offer which options, and option sub-types
   :width: 100%

A ``PathwayItem`` is published in versions, each one a ``PathwayItemVersion``.

``FulfillmentOption`` is one way of fulfilling an Item, e.g. "pass course run ``course-v1:Org+A+1``". Sub-types
are plugged in. ``CourseRunFulfillmentOption`` is the only one for now. Options belong to the Item and persist
across its versions. So "pass course run ``course-v1:Org+A+1``" is the same row in v3 of an Item as in v6.

``PathwayItemVersionFulfillmentOption`` says that a version *offers* an option, and holds the option's priority
within that version.

Learner status updates, described below, hang off of the ``FulfillmentOption``. An update can stay valid even after
later Item versions stop offering its option, which is why the option needs to be long-lived.

Options are never edited. An option holds what its evaluator's answer depends on, so changing any of that means
making a new option.

Learner status
--------------

These two models record where each learner stands with an Item.

.. Run `dot -Tsvg images/pathway-item-status-models.dot > images/pathway-item-status-models.svg` to regenerate
   the diagram after making changes to `images/pathway-item-status-models.dot`.

.. image:: images/pathway-item-status-models.svg
   :alt: The status and status update models, and the user, Item and fulfillment option they refer to
   :width: 100%

``PathwayItemStatusUpdate`` is an append-only history. Each row states where one learner stands with one
``FulfillmentOption`` at the moment the row was written: whether they fulfill it, whether they have started on it,
and what caused the update. An update made by staff also records who made it
and their reason. Rows are never changed or deleted. This history is the record of truth, and it is what answers
"why does this learner have credit for this Item?" or "when did they lose it?"

``PathwayItemStatus`` is the current answer, with one row per learner and Item. It is rolled up again from the
history each time an update is added, and each time an Item version is published. It holds:

* ``effective_update``, a pointer to the one update that currently speaks for the Item.
* ``is_fulfilled``, copied from that update, so that checking whether a Pathway is fulfilled is cheap.
* (possibly) ``first_fulfilled_on``, the datetime of the *first* ever instance of the learner fulfilling
  the Item, which can be useful for reporting in case the learner ever un-fulfills (and re-fulfills) the it.

Once a status row is created, it is never deleted. A learner with no status row for an Item has not started it.

Both belong to the Item, not to a version of the Item or of the Pathway. Authors can publish new versions of
either and a learner's status carries across.

This is what lets fulfillment outlive an option's removal, which is one of our requirements. There are two
separate links: an Item version *offers* an option, and a learner *fulfills* an option. Publishing a version that
drops the option ends the first link and doesn't touch the second. So we can always say "learner L fulfills Item I
because they fulfilled option O, which v3 through v6 offered", and point at a real row for each part of it.

The newest update for each option is the learner's current standing with it. The roll-up picks the effective
update from among those:

* An update that **fulfills** the Item wins, whether or not its option is still offered.
* Otherwise, an update that has **started** wins, but only if the published version still offers its option. So a
  learner partway through a course run that has since been removed is back to not having started.
* Among started updates, the one with the furthest-future ``fulfillment_deadline`` wins (no deadline counts as the
  furthest-future). The reason is explained below.
* Otherwise, ties go to the option with the higher priority.

If nothing qualifies, the status row is kept, with no effective update and ``is_fulfilled = False``.

Updates also carry optional dates, kept for display and reporting: ``started_on``, ``fulfilled_on``, and
``fulfillment_deadline``, which is when this way of fulfilling the Item closes for the learner, such as a course's
end date. Evaluators set these dates from the source data when the source knows them, never from the time of the
sync. For course runs, that means the course enrollment, the time the grade became passing, and the run's end
date. Syncs often run long after the fact, e.g. on Pathway enrollment or on publish. If a learner fulfills an
option, lapses, and fulfills it again, ``fulfilled_on`` is the latest time.

The labels a learner sees are not stored. Pages derive them from the effective update, taking the first row that
matches:

+----------------------------------------------------------------------+-------------+
| The learner's effective update for the Item...                       | Label       |
+======================================================================+=============+
| is fulfilled                                                         | Passed      |
+----------------------------------------------------------------------+-------------+
| is started, with a ``fulfillment_deadline`` in the past              | Not Passed  |
+----------------------------------------------------------------------+-------------+
| is started                                                           | In Progress |
+----------------------------------------------------------------------+-------------+
| does not exist                                                       | Not Started |
+----------------------------------------------------------------------+-------------+

We derive "In Progress" vs. "Not Passed" from the dates. If we had stored "In Progress"
directly, then we'd have to do something convoluted to ensure it transitioned into "Not Passed"
after the fulfillment deadline. The dates are all auxiliary; the only business-critical flag
on the status is ``is_fulfilled``.

The roll-up picks the furthest-future deadline for the same reason. Say a learner has started run A, which ends in
March, and run B, which ends in June. Until March, either could be shown. After March, we want run B, as
"In Progress", and not run A, as "Not Passed". But the effective update is stored, and nothing happens in March to
make the roll-up run again. So the roll-up picks run B from the start. Whenever the furthest-future deadline has
passed, every other deadline has too, so the label is always right. The cost is that priority only decides between
started options whose deadlines are the same.

One case is deferred: a learner who did not pass run A and has not started run B. By the rules above, they
are shown run A as "Not Passed". Whether and how to also show them that run B is available is a product
decision that we will make later.

A sub-type that needs to keep more detail can define a model extending ``PathwayItemStatusUpdate``. Core only ever
reads the base row. If a plugin is uninstalled, its options and their updates stay, and still count. They
simply cannot be re-checked until the plugin returns.

Evaluating & syncing fulfillment
================================

The plugin API is small and uses two terms:

* **evaluate** means *"recalculate from source data whether a learner meets a fulfillment option"*
* **sync** means *"evaluate a fulfillment option, and then push the result into core models"*

Plugins register ``FulfillmentOption`` sub-classes and their evaluator
functions (they may be registered in separate modules; for example, the
CourseRun fulfillment sub-type will be defined as a core model, but the
evaluator function will need to live in openedx-platform alongside grades). The
sync functions are provided by openedx-core: they call out to the plugged-in
evaluators, and push the results into ``PathwayItemStatusUpdate``. Finally, the
core-defined **roll-up** process responds by pushing an updated ``PathwayItemStatus``,
if the Item's status has changed.

.. code-block:: python

    class FulfillmentOption(models.Model):
        type_code: ClassVar[str]

        @staticmethod
        def register_subclass(sub_type: type[FulfillmentOption]) -> type[FulfillmentOption]:
            """
            Register a fulfillment option sub-type.

            Usage:

                @FulfillmentOption.register_subclass
                class MyFulfillmentOption(FulfillmentOption):
                    type_code = "my_type"
            """
            ...

        @staticmethod
        def register_evaluator(type_code: str) -> Callable[[Callable], Callable]:
            """
            Register an evaluator for a fulfillment option sub-type.

            The evaluator should take fulfillment options of that sub-type, and users.
            For each (option x user) pairing, it should return a fulfillment result.

            Usage:

                @FulfillmentOption.register_evaluator("my_type")
                def _evaluate_my_type_fulfillment(
                    options: QuerySet[MyFulfillmentOption],
                    users: QuerySet[User],
                ) -> dict[tuple[FulfillmentOption, User], FulfillmentResult]:
                    ...
            """
            ...

    def sync_item_fulfillments(options: QuerySet[FulfillmentOption], users: QuerySet[User]) -> None:
        """
        Call the evaluator for the given options and users, and compare the result for
        each (option x user) with that pairing's latest PathwayItemStatusUpdate.

        Where they differ, append a new PathwayItemStatusUpdate and possibly
        edit the PathwayItemStatus. Where they match, don't write anything.
        Whenever `is_fulfilled` changes for an item, emit an event.

        Callers can pass every option and user that might be affected. Sync only acts on:
        * learners enrolled in the Pathway, and
        * options that the published Item version offers, plus removed options
          that the learner still fulfills.
        """

Updates and statuses generally should be written one row at a time with ``save()``,
so that ``post_save`` listeners such as the Aspects sinks see every write. If
we ever need to write in bulk using ``bulk_update``, we will need to explicitly
emit the signal.

Certain core actions can leave learners' Item statuses out of date. The core will be responsible for calling
``sync_item_fulfillments`` in these cases, namely:

* **Pathway enrollment.** Upon a pathway enrollment event, the Pathway's
  published options are synced for the new learner in a background task. This
  is how earlier work comes to count.
* **Publishing an Item version, or adding an Item to a Pathway.** Upon a
  pathway Item's publish event, its options are synced for every learner
  enrolled in the Pathway in a background task. Without this, a learner who
  passed a run and enrolled in the Pathway before an author added that run to
  the Item would never be credited with it. The same goes for an Item which is
  already published and then gets added to a Pathway by a new Pathway version:
  nothing about the Item changed, but its options are new to those learners. A publish also
  rolls up every enrolled learner's status again. Removing an option or changing
  priorities needs no sync, but can change which update is effective, e.g. sending
  anyone partway through a removed option back to "Not Started".
* **A staff "sync" action** in the Django admin, on statuses.
  This is the tool for the rare case where a status no longer matches its
  source, such as after an operation that changes grades without emitting an
  event.

Furthermore, a change in a fulfillment *source* can leave learners' Item statuses out of date.
Plugins are responsible for calling ``sync_item_fulfillments`` in these cases. For example,
to implement course run fulfillment, the platform will handle several cases:

* **Passing or un-passing a course.** Upon receiving
  ``COURSE_PASSING_STATUS_UPDATED``, the platform will sync pathway
  fulfillments for that learner against that course run. The handler does not
  interpret the event. It treats it only as a prompt to sync. Passing, lapsing
  and repeated events therefore all take the same path.
* **Course enrollment and unenrollment.** Upon receiving an enrollment event, associated fulfillment
  options will be re-synced, potentially causing Item(s) to go from "Not Started" to
  "In Progress" or vice-versa.
* **End date changing.** Upon course publish, if its end date has changed, then
  associated fulfillment options will need to be re-synced in order to catch any
  new transitions to or from "Not Passed".
* **Support course reset.** This needs to be handled on its own, because it
  does not trigger ``COURSE_PASSING_STATUS_UPDATED`` yet can still move a
  learner from "Passed" back to "In Progress".


Finally, for rare cases where a learner got credit through an option that
should never have counted, staff can use Django admin to **withdraw fulfillment
by hand**. They do so by adding a ``PathwayItemStatusUpdate`` with
``is_fulfilled = False``. However, the next sync that finds otherwise will
overwrite it back to ``is_fulfilled = True``. So, this action only lasts in
two cases:

#. When coupled with removing the fulfillment option from the Item, since a
   removed option is only synced for learners who still fulfill the Item
   through it.
#. When the option's plugin can no longer sync to core (it was uninstalled, it
   is broken, or its data is messed up). The withdrawal lasts until the plugin
   manages to sync again, which may undo it.

.. warning::

   **TODO (Kyle): review.** Case 2 above was added after this ADR merged.

To handle the opposite case (fulfillment needs to be **granted by hand**), a
*Waiver* can be used, described below.

Two gaps are left for implementers:

* **Concurrency.** Two syncs for the same learner and option can overlap, e.g. a grade event arriving during a
  publish's background sync. Something needs to stop the staler result from landing as the latest update, and to
  stop two roll-ups from overwriting each other. Likewise, a publish can land between a learner's Pathway
  enrollment and their background sync, so that the sync sees different options than the learner enrolled under.
* **Studio-triggered syncs.** Studio actions can trigger a fulfillment sync, but evaluation will often involve
  looking at tables from learner-facing apps which may not be installed in the CMS. Concretely: Pathway publish is
  handled in the CMS, but the course run fulfillment evaluator needs to look at grades and enrollments.
  Three approaches were discussed:

  #. Mirror course run grades and enrollments in an openedx-core app which CMS can see.
     This aligns with our long-term direction of moving essential, stable learner state models into Core,
     but it may be the most work.
  #. Trigger the sync from the CMS but handle it on LMS workers using ``ALTERNATE_ENV_TASKS``. This is the easiest
     up front, but any environment which runs Celery in-process (notably, dev envs) would still handle the task in
     the CMS process, creating insidious, subtle drift between prod and dev.
  #. Install the necessary LMS apps (possibly just ``grades``) into the CMS. This erodes the "Studio cannot see
     learner state" boundary. We plan to knock that hard boundary down anyway by unifying LMS and CMS, but we'd
     want to replace it with additional importlinting and developer docs in order to preserve the core layering
     architecture.

Waivers
=======

Staff can waive an Item for a learner. A waiver is recorded like any other update, except that it has no fulfillment
option. Every Item can be waived, without authors configuring anything. Staff grant a waiver by adding an update
saying the waiver fulfills the Item, and withdraw it by adding one saying it does not. Both record who did it and
why.

A waiver can only ever help a learner. Withdrawing one removes that way of fulfilling the Item and leaves the
learner's standing with every option as it was.

A waiver is deliberately not a kind of fulfillment option. An option is part of the Item's published definition
and applies to every learner. A waiver is granted to one learner.

In the Django admin, staff can read the whole history but cannot edit it. What they can do is add to it, by
granting or withdrawing a waiver, or by withdrawing fulfillment as described above.

Example: Persisting fulfillment as an Item's requirements change
================================================================

Removing an option does not remove what learners earned through it. If an author publishes an Item version that no
longer offers course run A, learners who fulfill the Item through run A keep it. Run A continues to be synced for
those learners when it reports a change, so one who later stops passing run A still has the Item return to
unfulfilled. That is final: run A is no longer synced for them, so passing it again won't bring the Item back.

This protects only what was already earned. A learner who had not yet met the removed option can no longer fulfill
the Item through it.

The diagram follows one learner's status for an Item across three versions of that Item. Each panel shows the
status and its effective update. Notice that there is one row for the run A option throughout, and that the
update keeps pointing at it after v3 stops offering it. The last step shows a waiver.

.. Run `dot -Tsvg images/pathway-fulfillment-example.dot > images/pathway-fulfillment-example.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-example.dot`.

.. image:: images/pathway-fulfillment-example.svg
   :alt: One learner's status for an Item across three versions of it, ending with a staff waiver
   :width: 100%

Example: A future FulfillmentOption sub-type
============================================

A new sub-type, whether in this repository, the platform or a plugin, provides an option model, an
evaluator, and a handler that syncs when its source changes. It does not need to know about Pathway
versions, enrollment, Pathway fulfillment or waivers.

Here is roughly what fulfilling an Item by demonstrating a competency could look like. The names are indicative,
not a specification.

.. code-block:: python

    @FulfillmentOption.register_subclass
    class CompetencyFulfillmentOption(FulfillmentOption):
        """Met by demonstrating one competency."""

        type_code = "competency"
        competency = models.ForeignKey(Tag, ...)


    @FulfillmentOption.register_evaluator("competency")
    def evaluate_competency_options(
        options: QuerySet[CompetencyFulfillmentOption], users: QuerySet[User],
    ) -> dict[tuple[FulfillmentOption, User], FulfillmentResult]:
        demonstrated = StudentCompetencyStatus.objects.filter(
            tag__in=options.values("competency"), user__in=users, status=MasteryStatus.DEMONSTRATED,
        )
        ...
        return {
            (option, user): FulfillmentResult(
                is_fulfilled=...,        # is this user in `demonstrated` for this option's competency?
                fulfilled_on=...,        # when their status was raised
            )
            for option in options
            for user in users
        }


    @receiver(COMPETENCY_STATUS_CHANGED)  # or whatever reports the change
    def on_competency_status_changed(user: User, tag: Tag, **kwargs) -> None:
        """
        Runs on any change, for better or worse. It does not decide anything itself.

        ``sync_item_fulfillments`` calls the evaluator for the current answer and, if it has changed,
        records it in core, whether the learner now meets the option or no longer does. Core only
        learns of a change, in either direction, when this runs.
        """
        options = ...  # the CompetencyFulfillmentOptions for this tag
        sync_item_fulfillments(options, User.objects.filter(pk=user.pk))

Fulfilling the Pathway as a whole
=================================

A learner fulfills a Pathway by fulfilling all of its Items.
The detailed rules and implications of this, and their relationship to Pathway Certificates,
will be the subject of a soon-to-follow ADR.

Alternatives Considered
***********************

* Instead of persisting fulfillment status, **compute fulfillment on demand from the learner's grades.** Each page
  load or Pathway check would read passing state from the platform, through a provider configured in Django
  settings. This avoids duplicating grade state. It was not chosen because it puts plugin code in the path of
  learner-facing requests, and gives waivers and uninstalled sub-types nowhere to live.

* Instead of sharing ``FulfillmentOption`` rows between Item versions, **copy fulfillment options into each Item
  version.** Status updates would match options across versions using a type code and a source string, e.g.
  ``"course-v1:Org+A+1"``. It was not chosen because a learner's credit through a removed option would hang on a
  string match, with no row to point at. It also breaks down once options have settings, such as a custom passing
  grade: tightening one would keep the same string and quietly re-judge learners who had already met it.

* Instead of keeping a status update ledger, **store only the current state.** One row per learner and option would
  be updated in place, and emitted events would be the only history. It was not chosen because events are a history
  only for sites that collect them, and when a learner loses credit towards a credential, someone will need to see
  what happened from the application's own data.

* Instead of fulfillment status always following the source data, **let a sub-type opt into sticky fulfillment.** A
  sub-type could declare, with something like an ``is_fulfillment_sticky`` flag, that sync never withdraws
  fulfillment once it is granted. This is not rejected, only left out for now: nothing needs it yet, and without it
  there is one rule to remember. It could be added later without changing the models.

* Instead of syncing fulfillment only for learners enrolled in a Pathway, **sync learners before they enroll.**
  Statuses would be kept for every learner who takes a course run that some Item offers. This would allow features
  such as telling a learner how far along they already are in a Pathway they have not joined. This is not rejected,
  only left out for now: nothing needs it yet, and most of what it stored would be for learners who never enroll.
  It could be added later without changing the models, with a few edge cases to settle. Syncing on Pathway
  enrollment would stay either way.
