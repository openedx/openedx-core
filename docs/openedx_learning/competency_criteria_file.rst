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
text. ``object_ids`` is any iterable of id strings: the course key and the usage keys of the blocks in the export.
The function returns ``None`` when the course run has no criteria to export, and the caller then writes no file.

The file is named ``competency_criteria.json`` (``COMPETENCY_CRITERIA_FILE_NAME``). The plan is for openedx-platform
to write it next to ``tags.csv`` in the course export archive. That change is not yet written.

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
   String. For the course-level group, a label generated from the course run's title; an importer names that
   group the way authoring does. For a group below it, a real name, which the importer planned in
   `openedx-core#696 <https://github.com/openedx/openedx-core/issues/696>`_ restores as written. The root's name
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
   Object with three keys. ``source`` is ``"rule_profile"`` when the criterion uses a shared rule profile, or
   ``"override"`` when it carries its own rule. ``rule_type`` is the rule type, such as ``"Grade"``.
   ``rule_payload`` is the rule's JSON payload, written verbatim.

Versioning
----------

``version`` is bumped for any change that an older importer would misread. Every importer reads every older
version, and skips a newer one whole.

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
