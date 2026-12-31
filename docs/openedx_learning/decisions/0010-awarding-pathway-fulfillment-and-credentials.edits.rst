
title
#####

.. image:: nutshell


.. contents:: ...


status
******

accepted 

builds on (link to 0009)

supersedes (link to 0008)

context
*******

a **Pathway** is a series of **Items**, where each Item is fulfilled by completing one or more of its **FulfillmentOptions** (or by receiving a manual **Waiver**.

**item fulfillmetn**. adr 0008 (link) describes mechnically how pathway item can be fulfilled: fulfillment options (such as, in Willow, fulfillment by completion of Course Run) are plugged in, which listen for events which may change fulfillment and, upon receiving one, push fulfillment updates into the core ``PathwayItemStatusUpdate`` model which is rolled up into the core ``PathwayItemStatus`` model. updates include both positive movement (learner started making progress on an item, or fulfilled it) as well as negative movement (learner fulfillment was revokedon an item). the ``PathwayItemStatus`` model thus serves as a persisted, authoritative record of whether an item has been fulfilled, whether or not the underlying fulfillment method is installed or available. 

**pathways change.** this model has had to account for the fact that a Pathway's definition can change, even when learners have enrolled, made progress, fulfilled items, and/or fulfilled the entire pathway. the guiding rule for Item fulfillment is that **an Item fulfillment sticks even as its requirements change, unless the user loses their fulfillment in their source data.** 

certificates - as written

catalog and content - as written

completion - as written
 
requirements - as written, with the added note that we may need to add automatic revocation in a future release. also change "working it out" to "checking pathway fulfillment must not run plugin code". 

decision & consequences
**********************

at the moment in which a learner is fulfilling each item in the published version of a pathway, we make a record that **they have fulfilled the pathway**. at least for the initial release of pathways, this fulfillment is *sticky*; that is, the learner lapsing in fulfillment in the future will **not** un-fulfill the pathway as a whole. the only way a learner will lose their whole-pathway fulfillment is if a staff member revokes it by hand.

the stickiness of whole-pathway fulfillment intentionally contrasts with the non-stickiness of item fulfillment. items can becomes un-fulfilled due to changes in the fulfillment source date both expectedly (e.g., a course grade is lowered in review due to cheating) or unexpectedtly (e.g., an instructor pushes a change to course content which inadvertendly lowers a older learner's grade below passing). we want item-level fulfillment to track these changes rather than be an additional source of truth which moves differently. for whole-pathway fulfillment, though, the stakes of un-fulfillment and revocation are high enough that we would prefer that revocation be human-initiated, at least for the initial release.

we have discussed, but will not immediately implement, the possibility of a reporting tool which actively informs pathway staff about learners who have fulfilled the pathway but whose underlying item fulfillments have lapsed, so that they may accept the discrepdency or choose to take actioon.

.. image: pathway-status-flow

models
====

just like adr 0009 (link) defined ``PathwayItemStatusUpdate`` and ``PathwayItemStatus`` to track progress towards single-item fulfillment, we will track progress towards full-pathway fulfillment with a parallel pair of models:

* ``PathwayStatusUpdate`` is the append-only history of a learner's fulfillment of a Pathway. Each row says whether the
learner has fulfilled the Pathway as of that row, as well as metadata sufficient for administrators and credentialing systems to understand why the learner's fulfillment status was updated and waht the pathway content looked like at the time, including:

  *  ``fulfilled_on``, a timestamp based on the underlying fulfillment event, not on the time of sync (corresponding to the same rule for item fulfillment in adr 9 (link)).
  * A reason why the pathway-level fulfillment update happened, either:

    * In the (common) case where it was caused by an item-level fulfillment update: a link to the corresponding ``PathwayItemStatusUdpate``.
    * In the case of manual override by staff: text explaining the reason and a link to the overriding user.
    * In the case of fulfillment change via Pathway content publish:  TODO claude help me think this one through.

* ``PathwayStatus`` authoritatively holds one learner's current fufillment status with respect to one (content) pathway. It is rolled up from the history each
time an update is added. It holds ``effective_update``, which is simply the newest update, and a copy of that
update's ``is_fulfilled``. As with Items, once a status row is created, it is never deleted. A learner with no status row for a Pathway has not fulfilled it.


(purposefully omitted: "A pathway status is not a label shown to learners")

evaluating & syncing fulfillment
=====


the api uses the same two terms as 0009 (link), just moved up one level:

* **evaluate** means *"work out from stored Item statuses whether a learner qualifies right now"*
* **sync** means *"evaluate, and if the learner qualifies for the first time, record it"*


.. code-block:: python

    def evaluate_pathway_fulfillment(pathway: Pathway, users: QuerySet[User]) -> QuerySet[User]:
        """
        Return those of the given learners who fulfill every Item that the published Pathway version lists.

        Nobody, if nothing is published, or if the published version lists no Items.
        Reads PathwayItemStatus rows and nothing else. Runs no plugin code.
        """

    def sync_pathway_fulfillment(pathway: Pathway, users: QuerySet[User]) -> None:
        """
        For each of the given learners who is enrolled, has no PathwayStatus for the Pathway, and is
        returned by evaluate_pathway_fulfillment, append a fulfilling PathwayStatusUpdate.

        Do nothing for the rest. Sync only ever records a yes, and only once per learner.
        """

Core calls ``sync_pathway_fulfillment`` whenever a learner may have newly qualified:

* **An Item becomes fulfilled.** When a ``PathwayItemStatus`` becomes fulfilled for a learner, their full-pathway fulfillment is synced as well. This transitively covers the case where a learner immediately fulfills a pathway's requirements upon enrolling in it, because pathway enrollment triggers item-level syncs.
* **The Pathway is published.** Sync is run for every enrolled learner who has not already fulfilled the pathway. If the new version adds an Item, that Item's
  options are synced first, as described in :ref:`openedx-learning-adr-0009`, so that this check reads only up-to-date item statuses.

after a sync, a learner's ``PathwayStatus`` is updated by "rolling up" its latest ``PathwayStatusUpdate``.

unlike at the item-level, this all happens in core code--no plugin code is executed. plugins do supply pathway-level fulfillment evaluators, nor do they need to handle any events to trigger pathway-level sync.


three gaps are left for discussion during implementation: 

#. **Concurrency.** Syncs for the same learner and pathway can trigger simultaneously, exposing potential race conditions. This is also an issue for item-level fulfillment. (link to adr 9).
#. **Evaluating fulfillment after a Studio-triggered sync.** Pathway publishes are handled by CMS, but if a new item has been added, then its fulfillment will need to be evaluated, which requries accessing LMS-only tables. Item-level fulfillment has the same problem as well (link to adr 9)--potential solutions are enumerated there.
#. **Granting a cert after a Studio-triggered sync.** If a pathway is fulfilled by a CMS-triggered event (specifically: a pathway publish), then a certificate may need to be granted, but granting a certificate involves writing LMS-only tables.

After a learner has fulfilled a Pathway
=======================================

Unlike item-level fulfillment, pathway-level fufillment cannot be revoked without staff intervention (in the initial release, at least). 

+---------------------------------------------------+-------------------------------------------------+
| Afterwards...                                     | The learner's Pathway status                    |
+===================================================+=================================================+
| a grade falls and an Item is no longer fulfilled  | stays fulfilled                                 |
+---------------------------------------------------+-------------------------------------------------+
| staff withdraw a waiver for an Item               | stays fulfilled                                 |
+---------------------------------------------------+-------------------------------------------------+
| an author adds an Item to the Pathway             | stays fulfilled                                 |
+---------------------------------------------------+-------------------------------------------------+
| the learner unenrolls from the Pathway            | stays fulfilled                                 |
+---------------------------------------------------+-------------------------------------------------+
| staff revoke it                                   | is not fulfilled, until staff reinstate it      |
+---------------------------------------------------+-------------------------------------------------+

Note that adding an item to a pathway implicitly divides learners into different fulfillment rulesets based on timing: those who had already fulfilled the pathway are exempt from the new item, whereas those who have not yet completed are subject to the newly-added item. This corresponds with how item fulfillment works one level down (link to adr 9) where a learner who has already fulfilled an item through an option keeps their fulfillment even if that option is later removed.

Also note that removing an item from a pathway will cause a sync that grants pathway fulfillment to every enrolled learner who has fulfilled the remaining items.


Revoking and reinstating by hand
================================

To revoke a learner's pathway fulfillment for any reason, staff can add a ``PathwayStatusUpdate`` row, including the reason in a free text field. The added row will automatically cause a roll-up to update the learner's ``PathwayStatus``.

...

Pathway certificates
====================

...

Certificate details
-------------------

...

Alternatives Considered
***********************

...
