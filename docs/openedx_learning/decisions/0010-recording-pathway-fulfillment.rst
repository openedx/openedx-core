.. _openedx-learning-adr-0010:

10. Recording Pathway Fulfillment
#################################

.. Run `dot -Tsvg images/pathway-status-nutshell.dot > images/pathway-status-nutshell.svg` to regenerate the
   diagram after making changes to `images/pathway-status-nutshell.dot`.

.. image:: images/pathway-status-nutshell.svg
   :alt: Fulfilling a Pathway is recorded once and kept, while Item statuses keep moving underneath it
   :width: 100%

.. contents::
   :local:
   :depth: 3

Status
******

Draft

Context
*******

This ADR builds on :ref:`openedx-learning-adr-0009`, which should be read first. That ADR describes how core keeps a
``PathwayItemStatus`` for each learner and Pathway Item, saying whether the Item is fulfilled right now. This one is
about the next level up: what it means for a learner to fulfill a whole Pathway.

**Item statuses move.** An Item's fulfillment always follows its source data. A learner whose course grade falls
below passing has the Item return to unfulfilled, and staff can withdraw a waiver. There is no "stickiness" at that
layer.

**Pathways change.** A Pathway has one published version, which every learner sees. Authors can publish a version
that adds an Item, including to a Pathway that some learners have already finished.

**Certificates.** Fulfilling a Pathway is expected to earn the learner a certificate, issued by the platform. A
Pathway certificate can stand for something as large as a degree. The platform's course certificates follow the
grade: when a recalculation finds that a learner is no longer passing, their certificate is withdrawn, without a
person deciding that it should be.

**The word "completion".** In the platform, completion already means how much of a course's content a learner has
interacted with, which has little to do with passing. This ADR says that a learner *fulfills* a Pathway, and avoids
the other word.

**Requirements.**

* A learner fulfills a Pathway by fulfilling all of its Items.
* Once a learner has fulfilled a Pathway, nothing automatic takes that away: not a grade change, not a withdrawn
  waiver, and not an Item being added to the Pathway.
* Staff can revoke a learner's fulfillment of a Pathway, and reinstate it, with a recorded reason.
* It is auditable. Staff can see when a learner fulfilled a Pathway, what they fulfilled it with, and anything done
  to it since.
* It is recorded whether or not a certificate has been set up for the Pathway.
* Published changes to a Pathway reach learners who are already enrolled. Removing an Item, for example, can leave
  some of them with nothing left to do.
* Working it out must not run plugin code.

Decision and Consequences
*************************

We will record the moment a learner first fulfills a Pathway, and keep that record whatever happens afterwards.
Only staff can change it.

An Item status answers "is this fulfilled now?", and the answer moves as grades and waivers do. A Pathway status
answers a different question: "has this learner earned this Pathway?" Once the answer is yes, it stays yes. This is
the layer where fulfillment sticks.

The two are allowed to disagree. A learner can have fulfilled a Pathway and later show an unfulfilled Item in it,
because a grade fell or because the Item is new.

.. Run `dot -Tsvg images/pathway-status-flow.dot > images/pathway-status-flow.svg` to regenerate the diagram after
   making changes to `images/pathway-status-flow.dot`.

.. image:: images/pathway-status-flow.svg
   :alt: How a learner's fulfillment of a Pathway is evaluated, recorded, rolled up and announced
   :width: 100%

Models
======

Two models in ``openedx_learning``, in the same arrangement as the Item pair from
:ref:`openedx-learning-adr-0009`.

.. Run `dot -Tsvg images/pathway-status-models.dot > images/pathway-status-models.svg` to regenerate the diagram
   after making changes to `images/pathway-status-models.dot`.

.. image:: images/pathway-status-models.svg
   :alt: The Pathway status and status update models, and what they refer to
   :width: 100%

``PathwayStatusUpdate`` is an append-only history of a learner's fulfillment of a Pathway. Each row says whether the
learner has fulfilled the Pathway as of that row, and what caused the update. An update made by staff also records
who made it and their reason.

``PathwayStatus`` is the current answer, with one row per learner and Pathway. It is rolled up from the history each
time an update is added. It holds ``effective_update``, which is simply the newest update, and a copy of that
update's ``is_fulfilled``. A learner with no status for a Pathway has not fulfilled it.

The two pairs are alike in shape and not in behaviour. An Item's status follows its sources and can lapse. A
Pathway's status is set once, and after that changes only when staff change it.

The update that first marks a Pathway as fulfilled also records what the learner fulfilled it with: the Pathway
version in force, and the effective update of each Item that it listed. This is the evidence behind the record.
Those Item updates point at long-lived fulfillment options, so the evidence stays readable however the Pathway and
its Items change later. It is also what a certificate would draw on to say what the learner did.

A Pathway status is not a label shown to learners. The Pathway outline shows a label for each Item, and none for
the Pathway as a whole.

Evaluating & syncing fulfillment
================================

The two terms carry over from :ref:`openedx-learning-adr-0009`, one level up:

* **evaluate** means *"work out from stored Item statuses whether a learner qualifies right now"*
* **sync** means *"evaluate, and if the learner qualifies for the first time, record it"*

.. code-block:: python

    def evaluate_pathway_fulfillment(pathway: Pathway, user: User) -> bool:
        """
        Return whether the learner fulfills every Item that the published Pathway version lists.

        False if nothing is published, or if the published version lists no Items.
        Reads PathwayItemStatus rows and nothing else. Runs no plugin code.
        """

    def sync_pathway_fulfillment(pathway: Pathway, user: User) -> None:
        """
        If the learner is enrolled, has no PathwayStatus for the Pathway, and
        evaluate_pathway_fulfillment is true, append a fulfilling PathwayStatusUpdate.

        Otherwise, do nothing. Sync only ever records a yes, and only once.
        """

Core calls ``sync_pathway_fulfillment`` whenever a learner may have newly qualified:

* **An Item becomes fulfilled.** When a ``PathwayItemStatus`` changes to fulfilled, core syncs that learner for the
  Pathway. This also covers Pathway enrollment, since enrolling syncs the learner's Items first.
* **Publishing a Pathway version.** Core syncs every enrolled learner. If the new version adds an Item, that Item's
  options are synced first, as described in :ref:`openedx-learning-adr-0009`, so that this check sees statuses that
  are up to date.

No plugin is involved in either. Unlike Items, there is nothing for a plugin to supply at this level.

One gap is left to implementers, as it is for Items: concurrency. Two syncs for the same learner and Pathway can
overlap, and only one of them should record the fulfillment.

After a learner has fulfilled a Pathway
=======================================

Nothing automatic changes a Pathway status once it is set.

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

Adding an Item therefore divides learners by timing. Those who had already fulfilled the Pathway keep it. Those who
had not must fulfill the new Item too. This is the same allowance that :ref:`openedx-learning-adr-0009` makes one
level down, where an Item stays fulfilled for learners who earned it through an option that was later removed.

Changes can also work in a learner's favour. If an author removes an Item, publishing that version syncs every
enrolled learner, and anyone whose remaining Items are all fulfilled is marked as having fulfilled the Pathway.

Revoking and reinstating by hand
================================

Staff can revoke a learner's fulfillment of a Pathway by adding an update, with their reason. They can reinstate it
the same way. In the Django admin, staff can read the history but cannot edit it. They can only add to it.

Sync acts only where a learner has no Pathway status. So a learner whose fulfillment was revoked is not marked as
fulfilled again automatically, even if they still meet every requirement. After staff have stepped in, the record
stays in their hands.

Pathway certificates
====================

Core emits an event whenever a ``PathwayStatus`` changes: when a learner fulfills a Pathway, and when staff revoke
or reinstate that. The event names the learner, the Pathway, and the Catalog Pathway that learners enroll in.

Core knows nothing about certificates. The platform is expected to issue a Pathway certificate in response to the
first event and withdraw it in response to a revocation. A certificate then mirrors the Pathway status and needs
no rules of its own about grades, Items or versions. Since staff are the only source of a revocation, a Pathway
certificate does not disappear unless a person decides that it should.

Events can be missed, and a certificate may be set up for a Pathway after learners have already fulfilled it. For
both cases, core can be asked which learners have fulfilled a Pathway.

How certificates are configured, stored and shown is outside this ADR.

Alternatives Considered
***********************

* Instead of recording Pathway fulfillment once and keeping it, **let it follow the Items.** A learner would count
  as having fulfilled a Pathway exactly while every listed Item is fulfilled, the way a course certificate follows
  the grade. Nothing would need recording. It was not chosen because a regrade, or an author adding an Item, would
  take a credential away from learners who had earned it, with nobody having decided to.

* Instead of recording Pathway fulfillment in core, **let the certificate be the record.** The platform would issue
  a certificate when every Item is fulfilled, and the certificate would be the only lasting sign of it. It was not
  chosen because a Pathway may have no certificate set up when a learner finishes it, and because the rules for
  earning a Pathway would then live in the platform, apart from the Item statuses they depend on.

* Instead of keeping stickiness out of Items, **make Item fulfillment sticky too.** A learner would keep each Item
  once earned. It was not chosen because it gives two places where fulfillment can stick. With Items always
  following their source data, there is one rule per layer: Items track the truth, and the Pathway remembers.
