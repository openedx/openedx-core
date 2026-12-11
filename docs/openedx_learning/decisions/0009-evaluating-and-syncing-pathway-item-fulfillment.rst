.. _openedx-learning-adr-0009:

9. Evaluating and Syncing Pathway Item Fulfillment
##################################################

.. Run `dot -Tsvg images/pathway-fulfillment-nutshell.dot > images/pathway-fulfillment-nutshell.svg` to regenerate
   the diagram after making changes to `images/pathway-fulfillment-nutshell.dot`.

.. image:: images/pathway-fulfillment-nutshell.svg
   :alt: Plugins push fulfillment into core, in place of core pulling fulfillment from plugins
   :width: 100%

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
which to show a learner who is working on several.

**Course runs.** The only ``FulfillmentOption`` sub-type today is passing one specific course run. Authors list the
runs that count for an Item one by one, and the runs may belong to different catalog courses. The list is explicit,
and not "any run of this course", so that older runs of a course do not count automatically. Each course run option
also holds the enrollment track to enroll the learner in, if the course has several. Further sub-types are expected,
defined in this repository, in ``openedx-platform``, or in third-party plugins.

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
* Learner-facing pages must not run plugin code to work out fulfillment. A faulty plugin must not be able to break or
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

1. GETs of learning-facing pages don't run plugin code. Plugged-in fulfillment
   options are evaluated only by event handlers and staff actions.
2. A learner's exact status of an Item has its own lifecycle separate from the
   underlying fulfillment criteria. Concretely speaking: if a learner fulfills an
   item because they pass a course, but then their grade drops below passing, they
   do not necessarily lose their item fulfillment (the exact logic here will depend
   on business needs and may change over time; what matters is that they are
   decoupled and only synced intentionally).


What is stored
==============

Two models, both in ``openedx_learning``.

``PathwayItemStatusUpdate`` is an append-only history. Each row states where one learner stands with one Item
through one source, such as a course run, at the moment the row was written: whether that source fulfills the Item,
whether the learner has started on it, and what caused the update. An update made by staff also records who made it
and their reason. Rows are never changed or deleted. This history is the record of truth, and it is what answers
"why does this learner have credit for this Item?" or "when did they lose it?"

``PathwayItemStatus`` is the current answer, with one row per learner and Item. It is worked out again from the
history each time an update is added. It holds two booleans, ``is_fulfilled`` and ``is_started``, and a link to the
update that decided them. Whether a Pathway is fulfilled depends on ``is_fulfilled`` and nothing else. A learner
with no status for an Item has not started it.

.. Run `dot -Tsvg images/pathway-fulfillment-models.dot > images/pathway-fulfillment-models.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-models.dot`.

.. image:: images/pathway-fulfillment-models.svg
   :alt: The status and status update models and what they refer to
   :width: 100%

Both belong to the Item, not to a version of the Item or of the Pathway. Authors can publish new versions of either
and a learner's status carries across.

The ``PathwayItemStatusUpdate`` uniquely references the fulfillment option sub-type (e.g. ``"course_run"``) plus the
specific fulfillment source (e.g. ``"course-v1:a+b+c"``). It also references the particular ``FulfillmentOption``
through which it was evaluated, but not as an authoritative link; options
are copied into new rows each time an Item gets a new version, so "passing
course run a+b+c" is a different ``FulfillmentOption`` row from one version to the next.

The newest update from each source is that source's current state, and the status is worked out from those. The
Item is fulfilled when any one source fulfills it, whichever option that source came through. A source that does
not fulfill the Item counts as started only while the published Item version still offers its option, so a learner
partway through a course run that has since been removed is back to not having started.

Updates also carry optional dates, kept for display: ``started_on``, ``fulfilled_on``, and
``fulfillment_deadline``, which is when this way of fulfilling the Item closes for the learner, such as a course's
end date. The labels a learner sees are not stored. Pages derive them from the status and the update that decided
it, taking the first row that matches:

+----------------------------------------------------------------------+-------------+
| The learner's status for the Item...                                 | Label       |
+======================================================================+=============+
| is fulfilled                                                         | Passed      |
+----------------------------------------------------------------------+-------------+
| is started, with a ``fulfillment_deadline`` in the past              | Not Passed  |
+----------------------------------------------------------------------+-------------+
| is started                                                           | In Progress |
+----------------------------------------------------------------------+-------------+
| is anything else, or does not exist                                  | Not Started |
+----------------------------------------------------------------------+-------------+

We derive "In Progress" vs. "Not Passed" from the dates. If we had stored "In Progress"
directly, then we'd have to do something convoluted to ensure it transitioned into "Not Passed"
after the fulfillment deadline. The dates are all auxillary; the only business-critical flag
on the status is ``is_fulfilled``.

A sub-type that needs to keep more detail can define a model extending ``PathwayItemStatusUpdate``. Core only ever
reads the base row. If a plugin is uninstalled, its updates stay, still labelled with their
``fulfillment_type_code`` and still counting. They simply cannot be re-checked until the plugin returns.

Syncing fulfillment
===================

The Python API is small. One function, the evaluator, is supplied for each ``FulfillmentOption`` sub-type, and
the rest is provided by core. Roughly:

.. code-block:: python

    class FulfillmentOption(models.Model):
        type_code: ClassVar[str]

    def register_fulfillment_option(sub_type: type[FulfillmentOption]) -> type[FulfillmentOption]: ...

    FulfillmentEvaluator = Callable[
        [QuerySet[FulfillmentOption], QuerySet[User]],
        dict[tuple[FulfillmentOption, User], FulfillmentResult],
    ]

    def register_fulfillment_evaluator(type_code: str) -> Callable[[FulfillmentEvaluator], FulfillmentEvaluator]: ...

    def sync_item_fulfillments(options: Iterable[FulfillmentOption], users: Iterable[User]) -> None: ...

The names follow one rule. To **evaluate** is to work out an answer and write nothing. To **sync** is to evaluate
and then store the result.

**Evaluating an option.** Each sub-type is registered with ``register_fulfillment_option`` and defines a
``type_code``. An **evaluator** function is registered for that type code with ``register_fulfillment_evaluator``.
Given some options of its type and some learners, the evaluator returns a ``FulfillmentResult`` for each pairing:
whether the learner meets the option right now, whether they have started, the source string, and whichever of the
dates it knows. This is the one piece of logic supplied for a sub-type, and the only plugin code in the design.

The evaluator is registered apart from the model so that the two can live in different places. The course run
sub-type relies on this: its model is in this repository, and its evaluator is in the platform, beside grades and
enrollments. A sub-type with no evaluator registered behaves like one whose plugin is uninstalled.

**Syncing statuses.** ``sync_item_fulfillments`` calls the evaluator and compares each result with that source's
current state for the learner. Where they differ, it appends an update and works out the learner's status again.
Where they match, it writes nothing, so a source that reports often costs little. Whenever a status's
``is_fulfilled`` changes, an event is emitted.

So a source can stop fulfilling an Item and start again, and whether it does is up to the sub-type. For course
runs it does: a learner who stops passing has the Item return to unfulfilled, and passing again restores it.

``sync_item_fulfillments`` is called whenever fulfillment may have changed:

* **An event from the sub-type's source.** For course runs, the platform handles
  ``COURSE_PASSING_STATUS_UPDATED`` and course enrollment, and syncs that learner against that course run. The
  handler does not interpret the event. It treats it only as a prompt to sync. Enrolling, passing, lapsing and
  repeated events therefore all take the same path, and a missed event is corrected by the next one.
* **Pathway enrollment.** The Pathway's published options are synced for the new learner. This is how earlier work
  comes to count.
* **Publishing an Item version.** Its options are synced for every learner enrolled in the Pathway. Without this,
  a learner who passed a run and enrolled in the Pathway before an author added that run to the Item would never
  be credited with it.
* **A staff "sync" action** in the Django admin, on statuses or on enrollments. This is the tool for the rare case
  where a status no longer matches its source, such as after an operation that changes grades without emitting an
  event.

Only learners enrolled in the Pathway are synced. The enrollment and publish cases run in the background, so a
faulty evaluator cannot fail an enrollment or a publish.

Between syncs, stored statuses are trusted. Nothing re-checks one before using it. The cost of this trust is that
a status can be out of step with its source until the next event or staff sync.

**Withdrawing fulfillment by hand.** Staff can add an update saying that a learner does not fulfill an Item through
some source. The next sync that finds otherwise writes over it. So for an option the Item still offers, it does not
last: if a learner meets an option the author published, the Item is fulfilled, and the way to disagree with that
is to change the option or the learner's grade. For an option the Item no longer offers, it does last, because a
removed option is only kept in sync for learners who still fulfill the Item through it. This is how to take back
credit earned through an option that should never have been offered: remove the option, then withdraw it from the
learners who used it.

**Fulfilling a whole Pathway.** What it takes to fulfill a Pathway, and what happens once a learner has, is the
subject of a separate ADR. It builds on Item statuses and their events, and adds no plugin code.

Waivers
=======

Staff can waive an Item for a learner. A waiver is a source like any other, and one that every Item has without
authors configuring anything. Its ``fulfillment_type_code`` and ``fulfillment_source`` are both the reserved value
``waiver``, and it has no option. Staff grant a waiver by adding an update saying the waiver fulfills the Item, and
withdraw it by adding one saying it does not. Both record who did it and why.

A waiver can only ever help a learner. Withdrawing one removes that way of fulfilling the Item and leaves every
other source as it was, since one fulfilling source is always enough.

A waiver is deliberately not a kind of fulfillment option. An option is part of the Item's published definition
and applies to every learner. A waiver is granted to one learner.

In the Django admin, staff can read the whole history but cannot edit it. What they can do is add to it, by
granting or withdrawing a waiver, or by withdrawing fulfillment as described above.

Example: Persisting fulfillment as an Item's requirements change
================================================================

Removing an option does not remove what learners earned through it. If an author publishes an Item version that no
longer offers course run A, learners who fulfill the Item through run A keep it. Run A continues to be synced for
those learners when it reports a change, so one who later stops passing run A still has the Item return to
unfulfilled.

This protects only what was already earned. A learner who had not yet met the removed option can no longer fulfill
the Item through it.

The diagram follows one learner's status for an Item across three versions of that Item. Each panel shows the
status and the latest update behind it. The last step shows a waiver.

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

    @register_fulfillment_option
    class CompetencyFulfillmentOption(FulfillmentOption):
        """Met by demonstrating one competency."""

        type_code = "competency"
        competency = models.ForeignKey(Tag, ...)


    @register_fulfillment_evaluator("competency")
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
                fulfillment_source=...,  # something stable that names the competency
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
        sync_item_fulfillments(options, [user])

Alternatives Considered
***********************

**Compute fulfillment on demand from the learner's grades.** Item fulfillment would not be stored. Each page load or
Pathway check would read passing state from the platform through a provider configured in Django settings. This
avoids duplicating grade state. It was not chosen because every read would call code outside this repository, and with
plugin-defined ``FulfillmentOption`` sub-types that would put plugin code in the path of learner-facing requests. It
also gives waivers and uninstalled ``FulfillmentOption`` sub-types nowhere to live.

**Store only the current state.** One row per learner, Item and source would be updated in place, and the emitted
events would be the only history. This is one table fewer. It was not chosen because the events are a history only
for sites that collect them, and when a learner loses credit towards a credential, someone will need to see what
happened from the application's own data.

**Sync learners before they enroll in a Pathway.** Statuses would be kept for every learner who takes a course run
that some Item offers, whether or not they are enrolled in the Pathway. This would allow features such as telling a
learner how far along they already are in a Pathway they have not joined. This is not rejected, only left out for
now: nothing needs it yet, and most of what it stored would be for learners who never enroll. It can be introduced
later without changing the models, with a few edge cases to settle around work done before it was switched on.
Syncing on Pathway enrollment would stay in place either way.
