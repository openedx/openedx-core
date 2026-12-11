.. _openedx-learning-adr-0010:

10. Recording Pathway Fulfillment
#################################

.. Run `dot -Tsvg images/pathway-status-nutshell.dot > images/pathway-status-nutshell.svg` to regenerate the
   diagram after making changes to `images/pathway-status-nutshell.dot`.

.. image:: images/pathway-status-nutshell.svg
   :alt: Fulfilling a Pathway is recorded once and kept, while Item statuses keep moving underneath it
   :width: 100%

Status
******

Draft

Context
*******

This ADR builds on :ref:`openedx-learning-adr-0009`, which should be read first. That ADR describes how core keeps a
status for each learner and Pathway Item, saying whether the Item is fulfilled right now. This one is about the next
level up: what it means for a learner to fulfill a whole Pathway.

**Item statuses move.** An Item's status follows its sources. A learner whose course grade falls below passing has
the Item return to unfulfilled, and staff can withdraw a waiver.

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

* A learner fulfills a Pathway when every Item listed in it is fulfilled.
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
answers a different question: "has this learner earned this Pathway?" Once the answer is yes, it stays yes. The
two are allowed to disagree. A learner can have fulfilled a Pathway and later show an unfulfilled Item in it,
because a grade fell or because the Item is new.

.. Run `dot -Tsvg images/pathway-status-flow.dot > images/pathway-status-flow.svg` to regenerate the diagram after
   making changes to `images/pathway-status-flow.dot`.

.. image:: images/pathway-status-flow.svg
   :alt: How a learner's fulfillment of a Pathway is evaluated, recorded and announced
   :width: 100%

What is stored
==============

Two models in ``openedx_learning``, in the same arrangement as the Item pair from
:ref:`openedx-learning-adr-0009`.

``PathwayStatusUpdate`` is an append-only history of a learner's fulfillment of a Pathway. ``PathwayStatus`` is the
current answer, with one row per learner and Pathway, worked out from that history. A learner with no status for a
Pathway has not fulfilled it.

The two pairs are alike in shape and not in behaviour. An Item's status follows its sources and can lapse. A
Pathway's status is set once, and after that changes only when staff change it.

The update that first marks a Pathway as fulfilled also records what the learner fulfilled it with: the Pathway
version in force, and for each Item it listed, the Item status update that decided that Item. This is the evidence
behind the record. It stays readable however the Pathway and its Items change later, and it is what a certificate
would draw on to say what the learner did.

A Pathway status is not a label shown to learners. The Pathway outline shows a label for each Item, and none for
the Pathway as a whole.

Evaluating and syncing
======================

.. code-block:: python

    def evaluate_pathway_fulfillment(pathway: Pathway, user: User) -> bool: ...

    def sync_pathway_fulfillment(pathway: Pathway, user: User) -> None: ...

The names follow the rule from :ref:`openedx-learning-adr-0009`. To **evaluate** is to work out an answer and write
nothing. To **sync** is to evaluate and then store the result.

``evaluate_pathway_fulfillment`` answers whether the learner would qualify right now. It is a query over stored
Item statuses. It is true when the Pathway has a published version that lists at least one Item, and the learner's
status for every listed Item is fulfilled. It knows nothing about how Items get fulfilled and runs no plugin code,
so it is safe to call anywhere.

``sync_pathway_fulfillment`` records that answer, but only ever a yes, and only once. If the learner is enrolled,
has no status for the Pathway, and ``evaluate_pathway_fulfillment`` is true, it adds an update marking the Pathway
as fulfilled. Otherwise it does nothing.

It is called whenever a learner may have newly qualified: after one of their Item statuses changes, and for every
enrolled learner after a Pathway version is published. Enrolling in a Pathway syncs the learner's Item statuses, so
a learner who had already done the work is caught by the first of these.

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

What follows from fulfilling a Pathway
======================================

Core emits an event when a learner fulfills a Pathway, and when staff revoke or reinstate that. The event names
the learner, the Pathway, and the Catalog Pathway that learners enroll in.

Core knows nothing about certificates. The platform is expected to issue a Pathway certificate in response to the
first event and withdraw it in response to a revocation. A certificate then mirrors the Pathway status and needs
no rules of its own about grades, Items or versions. Since staff are the only source of a revocation, a Pathway
certificate does not disappear unless a person decides that it should.

Events can be missed, and a certificate may be set up for a Pathway after learners have already fulfilled it. For
both cases, core can be asked which learners have fulfilled a Pathway.

How certificates are configured, stored and shown is outside this ADR.

Alternatives Considered
***********************

**Let a Pathway's fulfillment follow its Items.** A learner would count as having fulfilled a Pathway exactly while
every listed Item is fulfilled, the way a course certificate follows the grade. Nothing would need recording. It was
not chosen because a regrade, or an author adding an Item, would take a credential away from learners who had
earned it, with nobody having decided to.

**Let the certificate be the record.** The platform would issue a certificate when every Item is fulfilled, and the
certificate would be the only lasting sign of it. It was not chosen because a Pathway may have no certificate set
up when a learner finishes it, and because the rules for earning a Pathway would then live in the platform, apart
from the Item statuses they depend on.
