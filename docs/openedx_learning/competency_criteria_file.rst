Competency criteria file format
===============================

A course export can carry one course run's competency criteria as a JSON file. This page is the reference for
that file: where it comes from, every key it holds, and how its version changes.

The criteria tree
-----------------

Skip this if you know the CBE criteria model.

Each competency is a tag in a competency taxonomy, and its criteria form a tree of groups:

- One **root group** per competency, shared by every course run that has criteria for it.
- One **course-level group** per course run, directly under the root.
- Any number of **child groups** below the course-level group.
- **Criteria**, each in one group. A criterion is a rule on one tagged block of the course. Its rule comes either
  from a shared **rule profile** or from an override on the criterion itself.

A group's ``logic_operator`` says how its children combine: ``AND`` or ``OR``. It may be ``null``, and a reader
treats ``null`` as OR, as the model does.

The file holds, for each competency, the root's operator and the run's course-level group with everything under it.

Where the file comes from
-------------------------

``export_competency_criteria_for_course(course_key, object_ids)`` in ``openedx_learning.api`` builds the file's
text. ``object_ids`` is any iterable of strings, read once: the ``ObjectTag.object_id`` strings of the objects in
the export, as tagging stores them (``str(usage_key)`` for a block). Ids that are not usage keys, such as the
course key, are ignored.
The function returns ``None`` when the course run is unknown, or when nothing is left to record once the items
listed under `Decisions`_ are left out. The caller then writes no file.

The file is named ``competency_criteria.json`` (``COMPETENCY_CRITERIA_FILE_NAME``). openedx-platform's course export
is meant to write it next to ``tags.csv`` in the archive.

The text is ASCII JSON, written with ``json.dumps(document, indent=2, sort_keys=True)``, so non-ASCII characters
appear as ``\uXXXX`` escapes.

No taxonomy or tag definitions travel in the archive, and the criteria file follows the same rule, as ``tags.csv``
does. It refers to taxonomies and tags by the identifiers that the taxonomy export writes, so an importer imports
the taxonomies first and then looks each competency up.

Keys
----

Top level
~~~~~~~~~

``version``
   Integer. The file format version, currently ``1``.

``competencies``
   List of competency objects, one for each competency tag that has criteria in the course run.

Competency
~~~~~~~~~~

``taxonomy_export_id``
   String. The ``export_id`` of the competency taxonomy that the tag belongs to.

``tag_external_id``
   String. The identifier that the taxonomy export writes for the tag: its ``external_id``, or its id when
   ``external_id`` is blank. An importer looks the tag up by this value after importing the taxonomy.

``tag_value``
   String. The tag's value. For readers only; an importer does not match on it.

``root_logic_operator``
   ``"AND"``, ``"OR"``, or ``null``. The logic operator of the competency's root group.

``course_group``
   Group object. The course run's course-level group.

Group
~~~~~

``name``
   String, and it may be empty. For the course-level group, a label generated from the competency's value and the
   course run's title and cut to the length of the name column (255 characters). The importer planned in #696 is to
   ignore that name and name the group the way authoring does. For a group below it, a real name, which the importer
   planned in
   `openedx-core#696 <https://github.com/openedx/openedx-core/issues/696>`_ is to restore as written. The root's name
   is not in the file.

``ordering``
   Integer. The value as stored. A reader may restore it and must not depend on it beyond that.

``logic_operator``
   ``"AND"``, ``"OR"``, or ``null``, read as described in `The criteria tree`_.

``groups``
   Optional list of child group objects. Absent when the group has none.

``criteria``
   Optional list of criterion objects. Absent when the group has none.

Criterion
~~~~~~~~~

``block_type``
   String. The block type of the tagged block, such as ``sequential``.

``block_id``
   String. The block id of the tagged block within the course run.

``rule``
   Object with three keys. ``source`` is ``"rule_profile"`` when the criterion uses a rule profile (in the MVP, the
   instance-wide default), or ``"override"`` when it carries its own rule. ``rule_type`` is the rule type, such as
   ``"Grade"``. ``rule_payload`` is the rule's JSON payload, written verbatim.

Versioning
----------

``version`` is bumped for any change that an older importer would misread. An importer must read every older
version, and skip a newer one whole. The file name never changes between versions, so an importer finds the file
by name and then reads ``version``.

The file's ``version`` becomes the stable contract once openedx-platform's course export change is merged to its
``master`` branch; until then, version 1 may still change.

Decisions
---------

Identifiers
   The file holds only references that an importer can resolve on another instance. A competency is identified the
   way the taxonomy export identifies it: the taxonomy ``export_id`` plus the tag's ``external_id``. A block is
   identified by ``block_type`` and ``block_id``, the way ``tags.csv`` identifies it. The file holds no database
   ids of groups, criteria, or rule profiles. The one database id it can hold is a tag's id, written when the tag
   has no ``external_id``, because the taxonomy export writes the same value in its place.

What is left out
   The export leaves out:

   - archived groups and everything under them;
   - archived criteria;
   - criteria whose tag association (``ObjectTag``), tag, or taxonomy is archived, by the same rule as tagging's
     ``ObjectTag.objects.unarchived()``;
   - criteria whose block is not in ``object_ids``, or whose object id is not a usage key;
   - any group or competency left with nothing under it.

   Each left-out criterion is logged at info level, because the export page cannot show it to the author. The
   taxonomy export leaves out archived tags and taxonomies, so an importer could not resolve a competency that
   uses one. Leaving out criteria on an archived tag association is a product decision for this format: such an
   association was removed from its block and is kept only because learner statuses depend on it.

Rule profiles
   ``"rule_profile"`` means the criterion uses a rule profile (in the MVP, the instance-wide default). The file
   carries that profile's current values, not its identity, so an importer can compare them with the destination's
   default (planned in `openedx-core#696 <https://github.com/openedx/openedx-core/issues/696>`__).

Depth
   The export writes groups at any depth below the course-level group. Authoring in the MVP creates only one tier
   of groups below it. How an importer handles deeper groups is left to
   `openedx-core#696 <https://github.com/openedx/openedx-core/issues/696>`__, which is still open.

Core returns text
   The function returns the file text, and the caller writes it into the archive. The course export and its
   archive live in openedx-platform, which openedx-core never imports.

Example
-------

The output of the real function for one competency whose course-level group holds one group with one criterion.

.. code-block:: json

   {
     "competencies": [
       {
         "course_group": {
           "groups": [
             {
               "criteria": [
                 {
                   "block_id": "s1",
                   "block_type": "sequential",
                   "rule": {
                     "rule_payload": {
                       "op": "gte",
                       "scale": "percent",
                       "value": 0.8
                     },
                     "rule_type": "Grade",
                     "source": "rule_profile"
                   }
                 }
               ],
               "logic_operator": "AND",
               "name": "Essays",
               "ordering": 0
             }
           ],
           "logic_operator": null,
           "name": "Writing Poetry \u2014 Python100",
           "ordering": 0
         },
         "root_logic_operator": null,
         "tag_external_id": "writing-poetry",
         "tag_value": "Writing Poetry",
         "taxonomy_export_id": "nursing-v1"
       }
     ],
     "version": 1
   }
