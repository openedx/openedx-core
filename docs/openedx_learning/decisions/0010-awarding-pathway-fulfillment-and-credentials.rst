.. _openedx-learning-adr-0010:

10. Awarding Pathway Fulfillment & Credentials
##############################################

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

Supersedes :ref:`openedx-learning-adr-0008`.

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

**Certificates.** Fulfilling a Pathway earns the learner a Pathway certificate, which can stand for something as
large as a degree. The platform's course certificates follow the grade: when a recalculation finds that a learner
is no longer passing, their certificate is withdrawn, without a person deciding that it should be. Course
certificates are also rendered by legacy Django templates, which are due to be replaced by React frontends.

**Catalog and content.** A Pathway has two sides, described in :ref:`openedx-learning-adr-0007`. The Catalog
Pathway is what learners browse and enroll in, and is edited casually. The Pathway content is the versioned
definition of what must be fulfilled. They are one-to-one.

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
* If a certificate has been set up, it is issued automatically when a learner fulfills the Pathway.
* Staff set up a Pathway's certificate in the Django admin. Authors do not do it in Studio.
* Passing a course in a Pathway counts whether or not that course awards a certificate of its own.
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
update's ``is_fulfilled``. Once a status row is created, it is never deleted. A learner with no status row for a
Pathway has not fulfilled it.

As with Items, updates and statuses are written one row at a time with ``save()``, so that ``post_save`` listeners
such as the Aspects sinks see every write.

The two pairs are alike in shape and not in behaviour. An Item's status follows its sources and can lapse. A
Pathway's status is set once, and after that changes only when staff change it.

The update that first marks a Pathway as fulfilled also records what the learner fulfilled it with: the Pathway
version in force, and the effective update of each Item that it listed. This is the evidence behind the record.
Those Item updates point at long-lived fulfillment options, so the evidence stays readable however the Pathway and
its Items change later. It is also what a certificate would draw on to say what the learner did.

That update also carries ``fulfilled_on``, the date the learner fulfilled the Pathway. Following the rule in
:ref:`openedx-learning-adr-0009` that dates come from the source and never from the time of the sync, it is the
latest ``fulfilled_on`` among those Item updates. So a learner who passed every course last spring and enrolls in
the Pathway today fulfilled it last spring. This is the date a certificate shows as the date earned.

.. warning::

   **TODO (Kyle): follow up on this date.** It is a visible product choice. The alternative is the date the
   fulfillment was recorded, which for the learner above would be today.

A Pathway status is not a label shown to learners. The Pathway outline shows a label for each Item, and none for
the Pathway as a whole.

Evaluating & syncing fulfillment
================================

The two terms carry over from :ref:`openedx-learning-adr-0009`, one level up:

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

* **An Item becomes fulfilled.** When a ``PathwayItemStatus`` changes to fulfilled, core syncs that learner for the
  Pathway. This also covers Pathway enrollment, since enrolling syncs the learner's Items first.
* **Publishing a Pathway version.** Core syncs every enrolled learner. If the new version adds an Item, that Item's
  options are synced first, as described in :ref:`openedx-learning-adr-0009`, so that this check sees statuses that
  are up to date.

No plugin is involved in either. Unlike Items, there is nothing for a plugin to supply at this level.

Three gaps are left for implementers. :ref:`openedx-learning-adr-0009` has the first two for Items as well:

* **Concurrency.** Two syncs for the same learner and Pathway can overlap, and only one of them should record the
  fulfillment.
* **Studio-triggered syncs.** A Pathway publish is handled in the CMS. The Pathway-level check reads only core
  tables, so it can run there. But when the new version adds an Item, the Item sync has to run first, and that one
  needs learner data which the CMS may not be able to see. Whichever approach is chosen for Items decides where
  this sync runs too.
* **Certificates triggered from Studio.** Because a publish can fulfill learners, the event that announces it can
  be emitted in the CMS. Certificates live in the LMS. Something has to carry that event across, or the
  certificate is not issued until the platform next asks core who has fulfilled the Pathway.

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

Certificates live in the platform, and follow the Pathway status. Core knows nothing about them.

Core emits an event whenever a ``PathwayStatus`` changes: when a learner fulfills a Pathway, and when staff revoke
or reinstate that. The event names the learner, the Pathway, and its Catalog Pathway. The platform issues a
certificate in response to the first, and withdraws it in response to a revocation. So a certificate mirrors the
Pathway status, and needs no rules of its own about grades, Items or versions. Since staff are the only source of
a revocation, a Pathway certificate does not disappear unless a person decides that it should.

.. Run `dot -Tsvg images/pathway-certificate-models.dot > images/pathway-certificate-models.svg` to regenerate the
   diagram after making changes to `images/pathway-certificate-models.dot`.

.. image:: images/pathway-certificate-models.svg
   :alt: A certificate refers to the Catalog Pathway for what was earned and to the Pathway status for why
   :width: 100%

A certificate has two links into core, and they mean different things:

* It is keyed to the **Catalog Pathway**. That is *what was earned*. A learner earns a certificate against
  something in the catalog, just as they enroll against something in the catalog.
* It points at the learner's **PathwayStatus**. That is *why it was earned*. The status carries the content side:
  the Pathway version in force and what fulfilled each Item.

The certificate's **configuration** hangs off the Catalog Pathway alone, and not the content. It holds things like
the issuer and signatories, which change casually. Replacing a signatory should not be a content publish, and
whoever maintains signatories should not need the power to change what learners must fulfill.

Fulfillment is recorded whether or not a certificate is configured, so a certificate can be set up after learners
have already fulfilled the Pathway. Events can also be missed. For both cases, the platform can ask core which
learners have fulfilled a Pathway.

Pathway certificates are built the way course certificates are today, as a Django-rendered page, and that will be
ported to a React frontend before long. So the platform side is kept small. A certificate stores a snapshot of what
it shows, taken when it is issued: the learner's name, the Pathway's title, the date, and what fulfilled each Item.
The page is a thin template over that snapshot, which a later frontend can read just the same. The learner is
emailed a link when the certificate is first issued.

Pathway certificates and course certificates do not interact. Revoking one does not affect the other.

Certificate details
-------------------

.. warning::

   **TODO: rework this section.** These details are carried over from :ref:`openedx-learning-adr-0008` so that none
   are lost. They have not yet been fitted into the rest of this ADR, and some may be implementation detail that
   does not belong here.

**Earning.**

* There are no Pathway-level grades, thresholds or enrollment modes. Fulfilling every Item is the whole rule.
* No manual issuing step is required.

**Configuration.**

* A certificate configuration can be created, previewed, edited and deleted while it is inactive.
* It must be activated before certificates are issued.
* It includes the issuing organization and one to four signatories. Each signatory has a name, a title, an
  organization and a signature image.

**Rendering.**

* An issued certificate is rendered by the LMS as an HTML page, which the learner can print, analogous to course
  certificates.
* W3C Verifiable Credentials and Open Badges are not supported in Willow.
* The LMS certificates code is built on legacy frontend code and is expected to be rewritten. To avoid adding to
  that effort, the addition is kept as light as possible: a simple issued-certificate record, similar to
  ``GeneratedCertificate``, and a minimal rendering view, which can later be migrated to whatever replaces the
  current implementation.
* The Credentials IDA is not used. Integrating with it would be a much larger project.

**The stored snapshot.**

* It holds the recipient's name, the Pathway's name, the issuer, the criteria met (the list of courses passed), and
  the date earned.
* The certificate is rendered from the snapshot and not from live data, so it looks the same even if the learner
  later changes their name, or the Pathway is renamed, updated or archived.
* Signatories are not part of the snapshot. As with course certificates, they are read from the current
  configuration when the certificate is rendered. Preserving them per certificate would mean versioning
  certificate configurations, which is out of scope for the MVP. So signatories are the one thing on an issued
  certificate that later edits can change.

**Events and email.**

* Issuing a certificate emits an event, so that instances can report on credentials, e.g. in Aspects.
* The email to the learner carries a link to view the certificate.

**Independence from course certificates.**

* Pathway certificates are earned from course grades, through the grades API, and not from course certificates.

**Revocation.**

* Staff can manually revoke an issued Pathway certificate. A revoked certificate is no longer viewable by the
  learner.

**Out of scope,** and able to be layered on later: criteria based on interaction progress, per-course credential
rules, badges and microcredentials, and verifiable credentials.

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

* Instead of keying a certificate to the Catalog Pathway and pointing it at the Pathway status, **tie it to a
  version of the Pathway content.** The version would say which definition the learner met. It was not chosen
  because a Pathway version does not pin the versions of its Items, and because an Item can be fulfilled through
  an option that no published version offers any more. The version alone does not say what the learner did.

* Instead of keeping stickiness out of Items, **make Item fulfillment sticky too.** A learner would keep each Item
  once earned. It was not chosen because it gives two places where fulfillment can stick. With Items always
  following their source data, there is one rule per layer: Items track the truth, and the Pathway remembers.
