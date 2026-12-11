.. _openedx-learning-adr-0008:

8. How should a course export carry its competency criteria?
============================================================

Status
------
Proposed. It is meant to become Accepted when version 1 of the file becomes binding (Decision 7).

Context
-------
A course author exporting a course wants the competency mastery rules (criteria groups and criteria) to travel with
it. Then the rules can be recreated on import
(`openedx-core#696 <https://github.com/openedx/openedx-core/issues/696>`__, open) instead of rebuilt by hand. This is
`openedx-core#695 <https://github.com/openedx/openedx-core/issues/695>`__.
Its acceptance criteria are checked by exporting a course in Studio (Tools, Export Course) and reading the archive.

Content tags already travel as ``tags.csv``. Taxonomy and tag definitions do not travel in the course archive. They
are moved separately with the taxonomy export and import.

The criteria tree is defined in :ref:`openedx-learning-adr-0002`: one root per competency shared by every course run,
one course-level group per run, groups below it, and criteria that each point at a tag association (an
``ObjectTag``) on a block.
Criteria and groups are archived, never edited in place (:ref:`openedx-learning-adr-0003`).

The key-by-key schema and an example are on the format page, :doc:`../competency_criteria_file`.

Decision
--------

1. **Scope.** The format covers Studio's course export and the course import that reads it. Studio's Export to Git
   feature and the ``export_olx`` management command share the same exporter, so they write the file too. Course
   re-run and copying content to a library (`openedx-core#697 <https://github.com/openedx/openedx-core/issues/697>`__)
   are out of scope. Each needs its own decision and may reuse this format by reference.

2. **Core writes the text; the platform writes the file.**
   ``export_competency_criteria_for_course(course_key, object_ids)`` in ``openedx_learning.api`` returns the file's
   text, or ``None`` when nothing is left to record. openedx-platform writes it as ``competency_criteria.json``
   (``COMPETENCY_CRITERIA_FILE_NAME``) beside ``tags.csv``, and writes nothing on ``None``, as no ``tags.csv`` is
   written for a course without tags. The reason is that the course exporter
   (``xmodule/modulestore/xml_exporter.py``) and its archive live in openedx-platform, which openedx-core never
   imports. Core is also meant to own reading the file: the platform moves the text between the archive and core and
   never parses it. The parser's API is left to #696.

3. **Identifiers that mean the same on another instance.** A competency is identified by the taxonomy's
   ``export_id`` and the tag's ``external_id``. When ``external_id`` is blank, the tag's id is used, because the
   taxonomy export writes that in its place. ``tag_value`` is for readers only. A block is identified by
   ``block_type`` and ``block_id``, as ``tags.csv`` identifies it. No database ids of groups, criteria, or rule
   profiles are written. For import, this means a criterion's natural key is the competency plus ``block_type`` and
   ``block_id``. Groups have no identity across instances. Whether import replaces or merges is left to #696.

4. **What is left out.** The export leaves out:

   - archived groups and everything under them;
   - archived criteria;
   - criteria whose tag association, tag, or taxonomy is archived, by the same rule as tagging's
     ``ObjectTag.objects.unarchived()``;
   - criteria whose object is not among the ids the caller passes, or is not a usage key;
   - groups whose tag is not in a competency taxonomy;
   - any group or competency left with nothing under it.

   A criterion left out for its tag association, tag, taxonomy, or object is logged at info level, because the
   export page cannot show it to the author. The taxonomy export leaves out archived tags and taxonomies, so an
   importer could not resolve them. An archived tag association was removed from its block and is kept only because
   learner statuses depend on it. The ticket's business analyst and technical architect confirmed on 2026-12-09 that
   criteria on archived tag associations are left out.

5. **Rules.** A criterion's rule is written as ``source`` (``"rule_profile"`` or ``"override"``), ``rule_type``, and
   ``rule_payload``. For ``"rule_profile"``, the profile's current values are written, not its identity. In the MVP
   the profile is the instance-wide default. The importer planned in #696 is to compare those values with the
   profile that would apply on the destination (the default, in the MVP); #696 settles the exact comparison.

6. **Depth.** Groups at any depth below the course-level group are written. MVP authoring creates only one tier. How
   import handles deeper groups is left to #696.

7. **Versioning.**

   - The file carries an integer ``version``, starting at 1. The file name never changes, so an importer finds the
     file by name and then reads ``version``.
   - Version 1 becomes binding when openedx-platform's course export change merges to its ``master`` branch. Until
     then it may still change.
   - Importers must ignore keys they do not know, so adding an optional key needs no bump. A new ``rule_type`` needs
     no bump: an older importer skips just that criterion. A bump is needed for renaming or removing a key, a new
     ``source`` value, or an incompatible change to the payload shape of a rule type that core ships.
   - openedx-core's reader must read every older version and skip a newer one whole. Dropping support for an old
     version goes through the DEPR process. The fields for readers only (``tag_value``, the course-level group's
     name) are not part of this promise.
   - After version 1 is binding, a version bump is an ordinary PR that updates ``CRITERIA_FILE_VERSION`` and the
     format page. A new ADR is needed only when one of this ADR's decisions changes.

8. **Stable output.** The writer sorts competencies, groups, and criteria by file content, so the same data gives the
   same bytes on re-export, which helps courses kept in git. That is a property of the writer, not a promise: readers
   must not depend on the order.

Consequences
------------

- A course archive is often imported long after it was exported, on a later Open edX release. Once version 1 is
  binding, core's reader must therefore keep reading every version the export has ever written.
- Import (#696) can match a criterion only by its competency and block. A group has no identity of its own.
- An author gets no on-page notice of left-out criteria. Operators see the ones Decision 4 logs.
- The platform change is small and holds no format knowledge.

Rejected Alternatives
---------------------

1. **Return a dict and let the platform serialize it.** The format's bytes (key order, ASCII, indentation) would be
   decided in another repository, and the reader in core could not rely on them.

2. **Let the platform own the format.** The models, the archive rules, and the planned reader are in core. A
   platform-owned format would have to track core's model changes from outside.

3. **Carry uuids.** Group and criterion uuids are local to one instance and mean nothing on another. Writing them
   would also export the source instance's own record identities, which the ticket rules out.

4. **Embed taxonomy and tag definitions.** The course archive carries none today (``tags.csv`` parity). Taxonomy
   export and import own definitions, and the ticket rules them out.

5. **Put the version in the file name.** Each new version would need a new file name, and importers would have to
   look for every name. One fixed name with the version inside serves all versions.

Changelog
---------

- 2026-12-10: Proposed, with `openedx-core#987 <https://github.com/openedx/openedx-core/pull/987>`__.
