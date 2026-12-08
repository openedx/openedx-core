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

**How the platform reports passing.** Each time the platform recalculates a learner's course grade, it emits
``COURSE_PASSING_STATUS_UPDATED``, which states whether the learner is passing at that moment. The event reports
state, not a transition: it is emitted again on later recalculations whether or not anything changed. A few
operations change a learner's standing without emitting it.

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
whether they meet it now, and write the answer down as a row recording the learner's **attempt** at the Item
through that option, and whether it fulfills the Item. The outline, the dashboard and Pathway completion then read
those rows and nothing else. This is the shape of grading in the platform: sources report in, the result is
stored, and everything downstream trusts what is stored.

.. Run `dot -Tsvg images/pathway-fulfillment-flow.dot > images/pathway-fulfillment-flow.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-flow.dot`.

.. image:: images/pathway-fulfillment-flow.svg
   :alt: How fulfillment is synced, stored and read
   :width: 100%

Two properties follow from this shape, and they are the reason for choosing it. Learner-facing pages run no plugin
code, because all of it sits behind one function that only runs in event handlers, background tasks and staff
actions. And a ``FulfillmentOption`` sub-type has exactly one piece of logic to write, because every situation
that could change fulfillment asks it the same question.

What is stored
~~~~~~~~~~~~~~

A ``PathwayItemAttempt`` row, in ``openedx_learning``, records one way in which a learner has gone about
fulfilling a Pathway Item. A learner may have several attempts at the same Item, for example one for each course
run they have taken.

The field that matters most on an attempt is ``fulfills_item``, a boolean. An Item is fulfilled for a learner when
at least one of their attempts at it has ``fulfills_item`` set to true. Pathway completion reads that field and
nothing else from an attempt.

.. Run `dot -Tsvg images/pathway-fulfillment-models.dot > images/pathway-fulfillment-models.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-models.dot`.

.. image:: images/pathway-fulfillment-models.svg
   :alt: The attempt models and what they refer to
   :width: 100%

An attempt belongs to the Item, not to a version of the Item or of the Pathway. Authors can publish new versions
of either and a learner's attempts carry across.

Each attempt also records what it is an attempt through. ``fulfillment_type_code`` names the ``FulfillmentOption``
sub-type, and ``fulfillment_source`` is a short string chosen by that sub-type to identify the specific thing,
such as a course key. A learner has at most one attempt per Item, type code and source. The attempt links to the
fulfillment option it was last checked against, but that link is not its identity: options are copied into new
rows each time an Item gets a new version, so "passing course run A" is a different option row from one version
to the next. The source string is what stays the same.

A sub-type that needs to keep more detail can define a model extending ``PathwayItemAttempt``, as waivers do
below. Core only ever reads the base row. If a plugin is uninstalled, its base rows stay, still labelled with
their ``fulfillment_type_code`` and still counting. They simply cannot be re-checked until the plugin returns.

How attempts are kept current
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each ``FulfillmentOption`` sub-type supplies one **evaluator**. Given an option and some learners, it returns a
result for each learner: whether they meet the option right now, since when, and the source string. The result
is an object, and not a plain yes or no, so that it can carry more later. Evaluators are registered by type code,
separately from the option model. That lets the platform supply the evaluator for course run options, whose model
lives in this repository but whose answer depends on grades.

One function, ``sync_fulfillments(options, users)``, calls the evaluators and writes the results. If a learner
meets an option, their attempt is created or has ``fulfills_item`` set. If they do not, an existing attempt has it
cleared. Whenever ``fulfills_item`` changes, an event is emitted. The table holds only the current state, and the
events are the history for anyone who needs one.

So an attempt can stop fulfilling its Item and start again, and whether it does is up to the sub-type. For course
runs it does: a learner who stops passing has the Item return to unfulfilled, and passing again restores it.

``sync_fulfillments`` is called whenever fulfillment may have changed:

- **An event from the FulfillmentOption sub-type's source.** For course runs, the platform handles
  ``COURSE_PASSING_STATUS_UPDATED`` and syncs that learner against that course run. The handler does not interpret
  the event. It treats it only as a prompt to ask the evaluator. Passing, lapsing and repeated events therefore all
  take the same path, and a missed event is corrected by the next one.
- **Pathway enrollment.** The Pathway's published options are synced for the new learner. This is how earlier work
  comes to count.
- **Publishing an Item version.** Its options are synced for every learner enrolled in the Pathway.
- **A staff "re-evaluate" action** in the Django admin, on attempts or on enrollments. This is the tool for the
  rare case where a stored attempt no longer matches its source, such as after an operation that changes grades
  without emitting an event.

Only learners enrolled in the Pathway are synced. The enrollment and publish cases run in the background, so a
faulty evaluator cannot fail an enrollment or a publish.

**Removing an option does not remove what learners earned through it.** If an author publishes an Item version
that no longer offers course run A, learners whose attempt through run A fulfills the Item keep it, and the Item
stays fulfilled for them. The attempt keeps its link to the last option it was checked against, and continues to
be synced against that option when its source reports a change. A learner who later stops passing run A still has
the attempt stop fulfilling the Item.

The example below follows one learner's attempt through run A across three versions of an Item. It is the same
row throughout. Only ``fulfills_item``, and the option it was last checked against, change. The last step shows a
waiver, described in the next section, being added alongside it.

.. Run `dot -Tsvg images/pathway-fulfillment-example.dot > images/pathway-fulfillment-example.svg` to regenerate the
   diagram after making changes to `images/pathway-fulfillment-example.dot`.

.. image:: images/pathway-fulfillment-example.svg
   :alt: One learner's attempts at an Item across three versions of it, ending with a staff waiver
   :width: 100%

Between syncs, stored attempts are trusted. Nothing re-checks one before using it. Staff cannot clear
``fulfills_item`` on an evaluated attempt by hand either. If a learner meets an option the author published, the
Item is fulfilled, and the way to disagree with that is to change the option or the learner's grade. The cost of
this trust is that an attempt can be out of step with its source until the next event or staff re-evaluation.

Waivers
~~~~~~~

Staff can waive an Item for a learner. A waiver is an attempt like any other. Its ``fulfillment_type_code`` and
``fulfillment_source`` are both the reserved value ``waiver``, and it links to no option. Its extension model,
``PathwayItemWaiver``, adds ``created_by`` and ``reason``.

A waiver is deliberately not a kind of fulfillment option. An option is part of the Item's published definition
and applies to every learner. A waiver is granted to one learner, and every Item can be waived without authors
configuring anything.

In the Django admin, staff can see every attempt, but a waiver is the only kind they can add or change. A learner
has at most one waiver per Item. Staff withdraw it by clearing ``fulfills_item`` and can grant it again later.
Both emit the same event as any other change, so the history of who waived what is kept there.

Pathway completion
~~~~~~~~~~~~~~~~~~

Completion is built from attempts in two steps.

``requirements_satisfied(pathway, user)`` is a query. It is true when the Pathway has a published version that
lists at least one Item, and the learner has an attempt that fulfills every listed Item. It knows nothing about
``FulfillmentOption`` sub-types.

``evaluate_completion(pathway, user)`` turns that into a permanent record. If the learner is enrolled, has no
completion record for the Pathway, and their requirements are satisfied, it writes one and emits a completion
event. Whatever follows from completion, such as issuing a credential, responds to that event.
``evaluate_completion`` is called whenever requirements may have become satisfied: after a learner's attempts
change, and for every enrolled learner after a Pathway version is published.

Completion is one-way. If an attempt stops fulfilling its Item or a waiver is withdrawn afterwards, the completion
record stays. Attempts continue to tell the truth about the present, so a learner who has completed a Pathway may
later show an unfulfilled Item in it. The outline should take an Item's passed state from its attempts, so that
what a learner sees agrees with what completion was computed from.

Adding a FulfillmentOption sub-type
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A new sub-type, whether in this repository, the platform or a plugin, provides three things: an option model, an
evaluator, and a handler that calls ``sync_fulfillments`` when its source changes. It does not need to know about
Pathway versions, enrollment, completion or waivers.

As an illustration, here is roughly what fulfilling an Item by demonstrating a competency could look like. The
names are indicative, not a specification.

.. code-block:: python

    class CompetencyFulfillmentOption(FulfillmentOption):
        """Met by demonstrating one competency."""

        type_code = "competency"
        competency = models.ForeignKey(Tag, ...)


    @register_evaluator("competency")
    def evaluate(option, users):
        demonstrated = StudentCompetencyStatus.objects.filter(
            tag=option.competency, user__in=users, status=MasteryStatus.DEMONSTRATED,
        )
        ...
        return {
            user: AttemptResult(
                fulfills_item=...,       # is this user in `demonstrated`?
                fulfilled_on=...,        # when their status was raised
                fulfillment_source=...,  # something stable that names the competency
            )
            for user in users
        }


    @receiver(COMPETENCY_STATUS_CHANGED)  # or whatever reports the change
    def on_competency_status_changed(user, tag, **kwargs):
        """
        Runs on any change, for better or worse. It does not decide anything itself.

        ``sync_fulfillments`` asks ``evaluate`` for the current answer and pushes it into core either
        way, setting ``fulfills_item`` if the learner now meets the option and clearing it if they no
        longer do. Core only learns of a change, in either direction, when this runs.
        """
        options = ...  # published CompetencyFulfillmentOptions for this tag
        sync_fulfillments(options, [user])

Possible extension: richer statuses
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

This is not part of the decision. It records how the design could grow, because the learner dashboard shows more
than fulfilled or not for a course: Not Started, In Progress, Passed and Not Passed.

For now those labels are worked out by the platform, from the learner's course enrollment, the course's end date,
and whether an attempt fulfills the Item. If they later need to apply to other ``FulfillmentOption`` sub-types,
attempts could carry a few more optional facts, reported by the evaluator in its result object:

- ``started_on``: when the learner began, if they have. An attempt would then be created when a learner starts,
  not only when they first fulfill.
- ``fulfillment_deadline``: when the option closes for this learner, if it does.

The labels would then be derived when reading, with no plugin code:

==============================================================  ===========
An attempt that...                                              Reads as
==============================================================  ===========
does not exist, or has not started and does not fulfill         Not Started
fulfills the Item                                               Passed
has started, does not fulfill, and has no deadline or a future  In Progress
one
does not fulfill, and has a deadline in the past                Not Passed
==============================================================  ===========

These facts would only ever inform display. Where they disagree with ``fulfills_item``, ``fulfills_item`` wins.
The deadline is stored, and the label derived, because nothing happens at the moment a deadline passes: there is
no event to react to.

Alternatives Considered
-----------------------

**Compute fulfillment on demand from the learner's grades.** Item fulfillment would not be stored. Each page load or
completion check would read passing state from the platform through a provider configured in Django settings. This
avoids duplicating grade state. It was not chosen because every read would call code outside this repository, and with
plugin-defined ``FulfillmentOption`` sub-types that would put plugin code in the path of learner-facing requests. It
also gives waivers and uninstalled ``FulfillmentOption`` sub-types nowhere to live.

**Model the waiver as a FulfillmentOption sub-type.** An override option would sit alongside the course run options
on an Item. It was not chosen for the reasons given under Waivers above.
