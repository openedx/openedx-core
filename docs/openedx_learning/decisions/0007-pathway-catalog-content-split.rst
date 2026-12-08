.. _openedx-learning-adr-0007:

7. Pathways: Split Between Catalog and Content
==============================================

Status
------

Draft

Context
-------

Courses in ``openedx-core`` already separate the *catalog* side (``openedx_catalog``: ``CatalogCourse``,
``CourseRun`` - what learners browse and enroll against) from the *content* side (``openedx_content`` - what is
authored, versioned, and published). Pathways have the same two aspects, and the same reasons to keep them apart:

- **Different change rates.** The display name, description shown in the catalog, and SEO metadata are revised
  frequently and casually. The definition of what a learner must do to complete the Pathway changes rarely and
  deliberately.
- **Different people doing the editing.** Catalog data is typically maintained by marketing or communications staff;
  the Pathway definition is maintained by content authors. Both are visible to learners, so the distinction is about
  who edits what, not about who can see it.
- **Different permissions follow from that.** We expect instances to want to let marketing staff update catalog
  copy without granting them the ability to change what learners must complete, and vice versa. Keeping the two
  apart makes that possible without inventing field-level permissions. However, with the new RBAC system, this
  may be less of a concern.
- **Auditability.** Progress and credentials must be judged against the definition that was in effect at the time,
  which requires versioning the definition - but versioning catalog copy would be pure overhead.

Decisions
---------

1. A Pathway is split into two parts:

   - **Catalog Pathway** - the learner-browsable, enrollable thing. It includes the display name, the description
     shown in the catalog, SEO metadata, and a **Category**. It is **not versioned**. Its definition lives in the
     ``openedx_catalog`` app.

   - **Pathway content** - the definition of the Pathway: its Items and its completion criteria. The content is
     **versioned**, so that we can always tell what the definition was at any given moment. The Pathway content
     *implements* exactly one Catalog Pathway, and a Catalog Pathway is implemented by at most one Pathway. That link
     is fixed for the Pathway's whole life, so it is not versioned: every version implements the same Catalog Pathway.

2. The **Category** is a student-facing label for the kind of Pathway (e.g. "Master's Degree", "Annual Training").
   Learners see the Category rather than the word "Pathway". It is always required: rather than falling back to
   "Pathway" in code, we ship a default database entry with that name, so the behavior is uniform and operators can
   rename or extend the set without a code change.

3. In authoring contexts (Studio, Django admin, code, docs), the terminology is always "Pathway", with the Category
   shown explicitly. Relabelling is a learner-facing concern of the catalog side only.

4. **Dependency direction**: ``openedx_content`` knows about ``openedx_catalog``, never the reverse. This has the
   following consequences:

   - Pathway Items may reference ``CourseRun`` entities directly.
   - The link from a Catalog Pathway to the Pathway content that implements it lives on the content side.
   - Anything that has to tie the two sides together belongs in ``openedx_content``, or in something downstream of
     it, but never in ``openedx_catalog``.

5. **Enrollment** ties a learner to a Catalog Pathway. Progress is evaluated against the currently published
   content version, not against a version frozen at enrollment time, so that authoring changes reach learners who
   are already enrolled. The one exception is in :ref:`openedx-learning-adr-0009`: an Item that a learner fulfilled
   through an option which a later version removes stays fulfilled.

Example content of each model:

============================  =====================================
Catalog Pathway               Pathway content
============================  =====================================
Display name                  Pathway Items
Category                      Completion criteria
Description                   References to CourseRuns
SEO metadata                  Link to the related Catalog Pathway
Enrollment                    (one-to-one, not versioned)
============================  =====================================

.. Run `dot -Tsvg images/pathway-catalog-content.dot > images/pathway-catalog-content.svg` to regenerate the diagram
   after making changes to `images/pathway-catalog-content.dot`.

.. image:: images/pathway-catalog-content.svg
   :alt: Catalog Pathway vs versioned Pathway content
   :width: 100%

Consequences
------------

- Catalog edits never create new content versions; definition edits (Items, criteria) always do.
- Because evaluation follows the published version rather than the enrollment-time version, edits to a Pathway apply
  to learners who are already enrolled, which is what we want, but it means edits need care and re-evaluation.
- The unversioned Catalog Pathway can be long-lived even if its content definition is changed significantly over time.
- Because the link is fixed and one-to-one, a Catalog Pathway can't be switched over to a different Pathway; changing
  what it requires means a new version of the Pathway that already implements it. In exchange, anything that records a
  content version, such as a credential, can always tell which Catalog Pathway that version implemented.
- The dependency direction means a Catalog Pathway cannot, on its own, tell which content implements it. Queries in
  that direction start from the content side.

Changelog
---------

2026-11-24:

* The link to the Catalog Pathway is held by the Pathway content as a whole rather than by each of its versions, and is
  one-to-one: a Pathway implements exactly one Catalog Pathway for its whole life, and a Catalog Pathway is implemented
  by at most one Pathway.
* The diagram now shows the Pathway content in ``openedx_learning``, where it lives, built on the versioning that
  ``openedx_content`` provides.

2026-12-08:

* Decision 5 notes the exception made by :ref:`openedx-learning-adr-0009` for fulfillment options that are removed.
