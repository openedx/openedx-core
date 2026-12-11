Pathway Course Runs Applet
==========================

Passing a course run, as one way to fulfill a Pathway Item.

Motivation
----------

The ``pathways`` applet defines Items and a generic list of ``FulfillmentOption`` rows that fulfill them, without
knowing what any option requires. Course runs are the first concrete type of option, and the one most features are built
around, so they get stable models and APIs here, in ``openedx-core``, rather than in ``openedx-platform``.

They are still a type like any other. This applet registers ``CourseRunFulfillmentOption`` with
``@FulfillmentOption.register_subclass`` and uses only the generic ``pathways`` API, and ``.importlinter`` keeps
``pathways`` from depending on this applet. A plugin adding a type of its own has exactly the same extension points.

What's here
-----------

``CourseRunFulfillmentOption`` is met by passing a course run. An Item's runs may belong to different catalog courses.
They are listed explicitly rather than as "any run of this catalog course", because not every older run should
necessarily count - the trade-off being that authors update the list by hand as new runs appear. Each run also carries
the track to enroll a learner in if that run uses several, and putting a newer run ahead of an older one is how an
author gives a learner who failed the older run another attempt. A run is listed at most once per Item version, so that
its priority is unambiguous; ``validate_options()`` enforces that, because the database can't.

Whether a learner passed a run is decided by that course's own grading policy; nothing here defines grading.

The API:

* ``build_course_run_options()`` builds unsaved options to pass to the generic ``pathways`` API, alone or mixed with
  options of other types;
* ``set_course_runs_for_pathway_item()`` creates the next version of an Item fulfilled by exactly the given runs. It
  refuses to drop options of other types;
* ``get_pathway_items_fulfilled_by_course_run()`` and ``get_pathways_containing_course_run()`` find what a run counts
  towards, built on the generic ``pathways`` lookups.

Architecture guidelines
-----------------------

* Only depend on ``pathways`` through its API and its models' extension points, never the other way round.
* Nothing course-run-specific belongs in ``pathways``. If a course-run feature needs something from ``pathways``, add
  it there generically, so that other types of option can use it too.
