.. _openedx-learning-adr-0002:

2. How should CBE competency achievement criteria be modeled in the database?
==============================================================================

Context
-------
Competency Based Education (CBE) requires that the LMS have the ability to track learners' mastery of competencies through the means of competency achievement criteria. For example, in order to demonstrate that I have mastered the Multiplication competency, I need to have earned 75% or higher on Assignment 1 or Assignment 2. The association of the competency, the threshold, the assignments, and the logical OR operator together make up the competency achievement criteria. Course Authors and Platform Administrators need a way to set up these associations in Studio so that their outcomes can be calculated as learners complete their materials. This is an important prerequisite for being able to display competency progress dashboards to learners and staff to make Open edX the platform of choice for those using the CBE model.

In the vast majority of cases, the rule used to evaluate mastery (the threshold, for example "75% or higher") is the same across the entire Open edX instance, so the system-wide default is the common case. The scoping and override mechanisms described below exist to support less common exceptions to that default: a taxonomy-level default is needed when a competency's threshold should differ from the system-wide one; an organization-level default is needed because Open edX already allows a single taxonomy to be associated with multiple organizations, so organizations sharing a taxonomy may still expect different thresholds (for example, a general skill taxonomy used differently by two departments), or a taxonomy should not be locally weakened by any organization at all (for example, one adopted from a third-party). Course- and criterion-level overrides support finer-grained exceptions beyond that.

In order to support these use cases, we need to be able to model these rules (competency achievement criteria) and their association to the tag/competency to be demonstrated and the object (course, subsection, unit, etc) or objects that are used as the means to assess competency mastery. We also need to leave flexibility for a variety of different types as well as groupings to be able to develop a variety of pathways of different combinations of objects that can be used by learners to demonstrate mastery of a competency.

Additionally, we need to be able to track each learner's progress towards competency demonstration as they begin receiving results for their work on objects associated with the competency via competency achievement criteria.

Terminology
-----------
To reduce ambiguity, this ADR uses the following CamelCase domain terms:

- ``CompetencyTaxonomy``: A taxonomy that is explicitly enabled for CBE competency features.
- ``CompetencyAchievementCriteria``: The full criteria expression used to evaluate each learner's status for one competency. Evaluation yields a competency outcome (at minimum demonstrated/not demonstrated, and potentially richer outcomes such as mastery level in future ADRs).
- ``CompetencyCriteriaGroup``: An internal node in the ``CompetencyAchievementCriteria`` expression tree that combines child nodes with ``AND`` or ``OR``.
- ``CompetencyCriterion``: A leaf node in the ``CompetencyAchievementCriteria`` expression tree. It points to one tag/object association plus the rule used to evaluate that object.
- ``CompetencyRuleProfile``: A reusable default evaluation rule that can be scoped by taxonomy, course, or organization.

In short: ``CompetencyAchievementCriteria`` is the full tree, while ``CompetencyCriterion`` is one leaf in that tree.

Decision
--------

1. ``CompetencyTaxonomy`` concept (database table)

   Represents the set of taxonomies that are competency-enabled rather than generic tag-only taxonomies.

   Maps to ``Taxonomy`` using Django multi-table inheritance (``CompetencyTaxonomy(Taxonomy)``), not a ``taxonomy_type`` column on ``oel_tagging_taxonomy``.

   Relationship to other concepts:

   - ``CompetencyRuleProfile`` can be scoped to a ``CompetencyTaxonomy``.
   - The override tiebreak (``taxonomy_overrides_org``, below) is recorded on the taxonomy rather than on the organization-scoped profile: a single taxonomy can compete against many organization-scoped profiles (Decision 4), so the taxonomy is the one place a single answer can be set that automatically applies to all of them, current or future, rather than needing to be repeated on each org-scoped row.
   - ``CompetencyCriteriaGroup`` and ``CompetencyCriterion`` are only valid for competencies from enabled taxonomies.

   A taxonomy listed in this table:

   - is able to be displayed in the UI with the competency criteria association view.
   - is able to be displayed in the UI with the competency progress tracking views.
   - is also able to be displayed in existing taxonomy views.
   - has constraints on associated content objects to only be those supported for progress tracking.
   - has constraints on associated content objects to only include ones that could logically be used to demonstrate mastery of the competency (for example, associating both a course and one assignment within that same course would be ambiguous).

   In contrast, a taxonomy that is not listed in this table:

   - is only displayed in existing taxonomy views.
   - is not displayed in competency criteria association views.
   - is not displayed in competency progress tracking views.
   - has no competency-specific constraints on associated content objects.

   This new database table will have the following columns:

   1. ``taxonomy_ptr_id``: Primary key and one-to-one foreign key to ``oel_tagging_taxonomy.id``.
   2. ``taxonomy_overrides_org``: Boolean, defaults to ``false``. Used only while computing which single ``CompetencyRuleProfile`` to assign to a ``CompetencyCriterion`` (Decision 4). If, for a criterion's context, both an organization-scoped profile row and a taxonomy-scoped profile row exist as candidates, this field decides which one gets assigned: ``false`` (default) assigns the organization-scoped row; ``true`` assigns this taxonomy's own row instead, so it cannot be overridden by an organization. Once assigned, the criterion stores that one profile's id and this field plays no further part. This field is created now but read by no code path in this phase, since organization-scoped profiles don't exist yet and the conflict it resolves can't occur; see the MVP note in Decision 4.

   Lifecycle rules for this parent/child pair:

   - Creating a competency taxonomy creates both the parent ``oel_tagging_taxonomy`` row and the ``CompetencyTaxonomy`` row in one transaction.
   - Deleting either representation is treated as deleting the competency taxonomy and removes both rows, subject to Decision 7 delete protections.

2. ``CompetencyCriteriaGroup`` concept (database table)

   Represents an internal boolean-expression node for ``CompetencyAchievementCriteria``.

   A single ``CompetencyAchievementCriteria`` is represented by one root ``CompetencyCriteriaGroup`` plus all descendant groups and leaf ``CompetencyCriterion`` rows.

   Relationship to other concepts:

   - A group belongs to one competency (``oel_tagging_tag_id``) and optional course scope (``course_id``).
   - A group can have child groups.
   - ``logic_operator`` (``AND``, ``OR``, or null) defines how children are combined; null occurs only for a group with a single child, where combining logic is moot, and the application layer treats null the same as ``OR`` (the default when there's nothing to disambiguate).
   - ``ordering`` gives a group's children a stable order in the read API. Evaluation combines a group's children as a set (Decision 6), so ``ordering`` plays no part in it.

   This new database table will have the following columns:

   1. ``id``: unique primary key
   2. ``parent_id``: The ``CompetencyCriteriaGroup.id`` of the parent group. Null means this is a root group. Immutable after creation.
   3. ``oel_tagging_tag_id``: The ``oel_tagging_tag.id`` for the competency represented by this criteria tree. Immutable after creation.
   4. ``course_id``: Nullable foreign key for the course that scopes a course-scoped subtree. Only the course-level group carries it; the groups below it leave ``course_id`` null and belong to the course through that ancestor. Immutable after creation. Root groups always have ``course_id`` null. A group whose parent has a ``subtree_course_id`` cannot have a ``course_id``.
   5. ``name``: string
   6. ``ordering``: A sibling sort key. The read API returns a group's children ordered by ``(ordering, id)`` so a tree comes back in a stable order. Evaluation ignores it, because the result of ``AND`` or ``OR`` over a group's children cannot depend on the order they are read in. Whether authors will ever need to control that order is an open question; if the authoring UI turns out not to need it, the field should be removed in a follow-up.
   7. ``logic_operator``: Either “AND” or “OR” or null. This determines how children are combined at a group node ("AND" or "OR").
   8. ``archived``: Boolean, defaults to false. Set instead of deleting a group once a student status exists for it. Archived groups are hidden from authoring and new associations but remain queryable, so existing ``CompetencyCriteria`` rows and learner status rows stay resolvable. For MVP, archiving a group or a criterion is permanent, with the root as the one reversible exception: a new criterion for an archived root's competency reactivates that root instead of creating a second one, because archiving it for good would remove the ability to ever associate criteria with that competency again. Archiving a course-level group blocks that course for that competency; archiving a leaf closes only that leaf to new criteria. More unarchival capabilities may be added after MVP.
   9. ``scope_code``: Derived from ``oel_tagging_tag_id``, set on the root group and null on every other group, whether or not the root is archived. It exists so the database can hold at most one root per competency, the same way Decision 3's derived ``scope_code`` holds at most one live profile per scope.
   10. ``subtree_course_id``: Nullable foreign key for the course of the course-scoped subtree the group belongs to. Set on the course-level group and the groups below it, null on groups above any course. It lets a read scoped to a course select that course's groups in the database.

   Example: A root group uses "OR" with two child groups.

   - Child group A requires "AND" across Assignment 1 and Assignment 2.
   - Child group B requires "AND" across Final Exam and Lab Assignment 3.
   - The root is ``Demonstrated`` as soon as either child group is, whichever one the learner completes first.
   - Progress is persisted at leaf, group, and root level, so a recompute reads the stored statuses of a group's children instead of re-evaluating the leaves beneath them.

   Concrete event example (materialization + set-based recompute):

   - Root group uses ``AND`` with Group A and Group B.
   - Group A status is currently ``AttemptedNotDemonstrated``; Group B status is currently ``PartiallyAttempted``; root is ``AttemptedNotDemonstrated``.
   - New event: learner completes one remaining leaf criterion under Group B, so that leaf row changes to ``Demonstrated``.
   - Bottom-up materialization updates Group B first. Group B now becomes ``Demonstrated``.
   - Recompute the root ``AND`` group from the set of its children's stored statuses, which is now {``AttemptedNotDemonstrated``, ``Demonstrated``}. An ``AND`` group with any child at ``AttemptedNotDemonstrated`` is ``AttemptedNotDemonstrated``, so the root's result is unchanged.
   - Persist changed rows only: the updated leaf row and Group B row. Root remains ``AttemptedNotDemonstrated`` and is not rewritten.

   Boundaries and intended behavior:

   - Empty groups: Persisted criteria definitions should not contain empty groups. Authoring flows may temporarily create empty groups while editing, but backend validation must reject them.
   - Mixed tree depths: Backend supports deeply nested groups. Current frontend authoring constraint is a maximum depth of 3 layers total, using zero-indexed depth (``0=root``, ``1=course-scope group``, ``2=leaf criteria/group``).
   - Retrieval scope: A read always includes the root group, plus any selected subset of course-scoped groups, each returned as a complete subtree, never truncated.
   - Practical size and growth: Total rows in ``CompetencyCriteriaGroup`` are expected to grow over time as course runs are added; this ADR sets no global DB row cap. No max total node-count cap is required per root group. Each course-scoped subtree is expected to stay small (realistically <=500 nodes).


3. ``CompetencyRuleProfile`` concept (database table)

   Represents a reusable default rule configuration that can be applied to many ``CompetencyCriterion`` rows.

   Relationship to other concepts:

   - Each row is scoped by at most one of taxonomy, course, or organization (or by none, for the system default). A check constraint enforces that at most one of ``organization_id``, ``course_id``, and ``competency_taxonomy_id`` is non-null per row. See Decision 4 for how a criterion is assigned a profile when rows in more than one of these scopes could apply to it.
   - At most one profile row may exist per distinct scope value. This is enforced by a unique constraint on the derived ``scope_code`` column (Decision 5), not a plain unique constraint on the three raw scope columns; see the ``scope_code`` column definition below for why.
   - The system default is the single profile row where all three scope fields are null. ``scope_code`` is non-null for this row to not collide with archived rule profiles.
   - Is referenced by ``CompetencyCriterion``, which may override its type/payload.
   - Never hard-deleted; retirement is archive-only (Decision 7).

   This new database table will have the following columns:

   1. ``id``: unique primary key
   2. ``organization_id``: The ``organization_id`` of the organization that this competency rule profile is scoped to. Null if it is not scoped to a specific organization.
   3. ``course_id``: The ``course_id`` of the course that this competency rule profile is scoped to. Null if it is not scoped to a specific course.
   4. ``competency_taxonomy_id``: The ``CompetencyTaxonomy.taxonomy_ptr_id`` of the competency taxonomy that this competency rule profile is scoped to. Null if it is not scoped to a specific taxonomy.
   5. ``scope_code``: A plain column in the format ``"org:X,course:Y,taxonomy:Z"``, with each segment left blank when the corresponding scope column is null: for example ``"org:5,course:,taxonomy:"``, or ``"org:,course:,taxonomy:"`` for the system default row. It is non-null when it is live, and null while archived. This frees an archived profile's scope for a replacement. ``CompetencyCriteriaGroup.scope_code`` (Decision 2) is kept while archived instead: each learner has one ``StudentCompetencyStatus`` row per competency, derived from the competency's root, so an archived root is reactivated rather than replaced, and every rollup and read can rely on exactly one root existing.
   6. ``rule_type``: “View”, “Grade”, “MasteryLevel” (Only “Grade” will be supported for now)
   7. ``rule_payload``: JSON payload keyed by ``rule_type`` to avoid freeform strings. It is structured JSON (not arbitrary freeform data): each ``rule_type`` defines the allowed payload shape and required keys, and validation enforces this contract. JSON is used instead of fixed columns like ``op``, ``value``, and ``scale`` so that future rule types (for example, ``MasteryLevel`` thresholds or plugin-defined evaluators such as CEL-based rules) can add their own fields without repeated schema migrations or many nullable columns. Examples:

      1. ``Grade``: ``{"op": "gte", "value": 0.75, "scale": "percent"}``. Allowed ``op`` values: ``gte``, ``lte``, ``eq``. ``value`` must be a fraction between 0.0 and 1.0 inclusive, matching the platform's existing fractional grade representation, not a 0-100 scale.
   8. ``archived``: Boolean, defaults to false. Set instead of deleting a profile that is no longer wanted. Archived profiles are hidden from authoring and new associations but remain queryable, so existing ``CompetencyCriterion`` rows and learner status rows stay resolvable. The one exception is a criterion copied to a new course run by a course rerun: it keeps the profile of the criterion it was copied from, even when that profile is archived, so the new run evaluates the same way as the source run (Decision 4).

   A check constraint requires that at most one of ``organization_id``, ``course_id``, and ``competency_taxonomy_id`` is non-null on any row, matching the scoping rule above.

   Editing a profile may change ``rule_type``/``rule_payload`` only; scope fields are immutable after creation, to avoid silently re-scoping criteria that already resolved to this profile.

   MVP note: only the system-default profile exists in this phase; taxonomy-, course-, and organization-scoped profiles are all out of scope for this MVP, so every profile row in this phase has ``competency_taxonomy_id``, ``course_id``, and ``organization_id`` null. If/when taxonomy-, course-, or organization-scoped competency rule profiles are built, no schema change is needed here to support them -- the columns, the uniqueness constraint, and the re-assignment behavior (Decision 4) already do. Course-scoped profiles leave one question open for the course rerun copy. A criterion copied to a new run keeps its source criterion's profile, so it would reference the profile scoped to the source run. Deleting the source run would then be refused: deleting a course deletes its course-scoped profile (Decision 7), and a profile that a criterion references cannot be deleted. Whoever adds course-scoped profiles must decide which profile a copied criterion gets.

4. ``CompetencyCriterion`` concept (``CompetencyCriteria`` database table)

   Represents one leaf condition in a ``CompetencyAchievementCriteria`` tree.

   Relationship to other concepts:

   - Belongs to one ``CompetencyCriteriaGroup``.
   - Points to one ``oel_tagging_objecttag`` association.
   - Uses one ``CompetencyRuleProfile`` by default, with optional per-criterion overrides.

   No ancestor or descendant of a given competency tag may hold live criteria in the same course
   as the given competency tag. CBE takes as given that a learner who demonstrates every
   sub-competency has demonstrated the parent competency. If a course could hold authored
   criteria at more than one level of the same competency hierarchy, it would be undefined
   whether that given or the authored criteria decide the parent's status, and which takes
   precedence. There is also no use case for it: nobody authors criteria for a competency and
   its ancestors in the same course, because doing so only adds complexity and confusion.

   This new database table will have the following columns:

   1. ``id``: unique primary key
   2. ``competency_criteria_group_id``: Foreign key to ``CompetencyCriteriaGroup.id``.
   3. ``oel_tagging_objecttag_id``: Tag/Object Association id
   4. ``competency_rule_profile_id``: Nullable FK to the ``CompetencyRuleProfile`` applied to this criterion.
   5. ``rule_type_override``: Nullable enumerated rule type: “View”, “Grade”, “MasteryLevel” (Only “Grade” will be supported for now). When set, this overrides the ``rule_type`` in the associated ``CompetencyRuleProfile`` for this criterion.
   6. ``rule_payload_override``: Nullable JSON payload keyed by ``rule_type`` to avoid freeform strings. When set, this overrides the ``rule_payload`` in the associated ``CompetencyRuleProfile`` for this criterion. The same typed/validated payload contract as ``rule_payload`` applies. Examples:

      1. ``Grade``: ``{"op": "gte", "value": 0.75, "scale": "percent"}``. Allowed ``op`` values: ``gte``, ``lte``, ``eq``. ``value`` must be a fraction between 0.0 and 1.0 inclusive, matching the platform's existing fractional grade representation, not a 0-100 scale.

   7. ``archived``: Boolean, defaults to false. Set instead of deleting a criterion once a student status exists for it. Archived criteria are hidden from authoring and new associations but remain queryable, so existing learner status rows stay resolvable.

   Exactly one of the following holds for a given criterion, never both, never neither:

   (a) ``competency_rule_profile_id`` is set and both override fields are null, or
   (b) ``competency_rule_profile_id`` is null and both override fields are set.

   ``competency_rule_profile_id`` is not assigned once and left alone. The same assignment computation -- using whatever scope the relevant authoring screen operates in, resolved per the table below -- is re-run at each of these points, and each one writes a new value:

   1. Creation: the authoring screen that creates the criterion assigns it using the scope that screen itself operates in (for example, adding Competency Criteria to the Course Outline page would have it supply its own course id; the Competency Management page will supply its own taxonomy id). This is independent of ``CompetencyCriteriaGroup.course_id``, which scopes evaluation windowing (Decision 2), not rule assignment; the two may coincidentally match but neither determines the other.
   2. If/when a more specific profile can exist, one created later that would now apply to an existing criterion causes that criterion to be reassigned to it, treated as an edit for the in-use warning (ADR 0003 Decision 4).
   3. A user sets a per-criterion override (for example, editing a ``CompetencyCriteriaGroup``'s default rule, which cascades to every ``CompetencyCriterion`` under that group): ``competency_rule_profile_id`` is set to null and the override fields are set instead.
   4. A user's override is changed to match what the computation in (1)/(2) would already produce for this criterion: the criterion is reassigned back to that profile and the override fields are cleared, rather than keeping a redundant override in place.

   (A future authoring action to revert a criterion to the next-closest scope, once course/organization scoping exists, would be a fifth trigger using the same computation; out of scope for this phase.)

   In no case is the FK re-resolved dynamically at evaluation time -- only these explicit write events change it.

   A course rerun copies criteria from the source run to the new run. The copy is not one of these write events: a copied criterion keeps the ``competency_rule_profile_id`` or the override fields of the criterion it was copied from, and the assignment computation is not run for it.

   Which profile a criterion is assigned, by which profile rows exist for its context:

   .. list-table::
      :header-rows: 1

      * - Course profile exists?
        - Org profile exists?
        - Taxonomy profile exists?
        - Assigned
        - Notes
      * - Yes
        - (any)
        - (any)
        - Course
        - Always wins outright, no exceptions.
      * - No
        - Yes
        - Yes
        - See below
        - The only contested case.
      * - No
        - Yes
        - No
        - Organization
        - Nothing else to compete with.
      * - No
        - No
        - Yes
        - Taxonomy
        - Nothing else to compete with.
      * - No
        - No
        - No
        - System default
        - Nothing else exists.

   The contested case (no course profile; both an organization-scoped row and a taxonomy-scoped row exist) is resolved by ``CompetencyTaxonomy.taxonomy_overrides_org`` (Decision 1):

   .. list-table::
      :header-rows: 1

      * - ``taxonomy_overrides_org``
        - Example
        - Assigned
      * - ``false`` (default)
        - A general skill taxonomy ("Communication") used by multiple departments, each wanting its own threshold
        - Organization
      * - ``true``
        - A taxonomy adopted from a third-party standard body ("Nursing"), which should not be locally weakened
        - Taxonomy

   MVP note: only the system-default profile exists in this phase, so every ``CompetencyCriterion`` created in this phase is assigned it -- the only authoring screens that exist today (Competency Management, and eventually Libraries) supply a competency tag but no taxonomy, course, or organization context to resolve a more specific profile from. Organization scoping in particular has no defined source yet: no authoring screen has been decided to expose an organization context, so there is nothing to assign an organization-scoped profile from until that is decided. If/when taxonomy-, course-, and organization-scoped competency rule profiles exist, resolution follows the tables above; no schema change is needed to enable them then.

5. Indexes for common lookups

   1. ``CompetencyCriteriaGroup(oel_tagging_tag_id, course_id)``
   2. ``CompetencyCriteriaGroup(parent_id)``
   3. ``oel_tagging_objecttag(object_id)``
   4. ``CompetencyCriteria(oel_tagging_objecttag_id)``
   5. ``CompetencyCriteria(competency_criteria_group_id)``
   6. ``StudentCompetencyCriteriaStatus(user_id, competency_criteria_id)`` (unique -- each learner status table holds exactly one row per learner and target entity, updated in place; see ADR 0003 Decision 5)
   7. ``StudentCompetencyCriteriaGroupStatus(user_id, competency_criteria_group_id)`` (unique)
   8. ``StudentCompetencyStatus(user_id, oel_tagging_tag_id)`` (unique)
   9. ``CompetencyCriteriaGroup(scope_code)`` (unique -- at most one root group per competency, archived or not; see the ``scope_code`` column in Decision 2)
   10. ``CompetencyCriteriaGroup(oel_tagging_tag_id, course_id, parent_id)`` (unique -- at most one course-level group per competency and course)
   11. ``CompetencyRuleProfile(scope_code)`` (unique -- at most one profile per distinct scope value; a plain unique constraint on the three raw nullable scope columns would not enforce this, since SQL never treats two ``NULL`` values as equal and this project's MySQL backend does not support the conditional/partial unique indexes that would otherwise route around that; see the ``scope_code`` column in Decision 3)
   12. ``CompetencyMasteryStatuses(status)`` (unique)

6. Learner progress status concepts (``StudentCompetency*Status`` database tables)

   When a completion event (graded, completed, mastered, etc.) occurs for an object, determine and track the learner's status in earning the competency. To reduce recalculation frequency, store results at each level.

   Relationship to other concepts:

   - ``StudentCompetencyCriteriaStatus`` tracks status at ``CompetencyCriterion`` leaf level.
   - ``StudentCompetencyCriteriaGroupStatus`` tracks status at ``CompetencyCriteriaGroup`` node level.
   - ``StudentCompetencyStatus`` tracks top-level competency demonstration state.
   - All learner status rows use a shared lookup table (``CompetencyMasteryStatuses``) so status semantics live in one place and student status tables stay structurally consistent.

   Intended update flow (bottom-up materialization):

   - A grade event writes the learner's ``StudentCompetencyCriteriaStatus`` row for each graded criterion inside the grade's own transaction. Everything below runs afterwards, in an asynchronous task (:ref:`openedx-learning-adr-0004`).
   - Recompute ancestor ``CompetencyCriteriaGroup`` statuses upward to the root, one level at a time. At each level, read the stored status of every child (child groups and criteria) in one batch and combine them as a set under the group's ``logic_operator``. An ``AND`` group is ``Demonstrated`` only when every child is, and ``AttemptedNotDemonstrated`` as soon as any child is. An ``OR`` group is ``Demonstrated`` as soon as any child is, and ``AttemptedNotDemonstrated`` only when every child is. Any other mix is ``PartiallyAttempted``, and a group none of whose children has a status gets none. Sibling order and ``ordering`` play no part, and there is no short-circuit: the batch read costs the same whatever the result.
   - When a root group is recomputed, write the competency's ``StudentCompetencyStatus`` from it, mapping ``AttemptedNotDemonstrated`` to ``PartiallyAttempted`` because that table holds only ``Demonstrated`` and ``PartiallyAttempted``.
   - Then recompute each parent competency up the taxonomy, one level at a time. A parent's status is the better of two inputs: its own criteria result, which is its root group's status mapped the same way, and its sub-competency result, which is ``Demonstrated`` when every direct sub-competency is ``Demonstrated`` and ``PartiallyAttempted`` when at least one has a status. A competency with no criteria tree of its own gets a status row only through its sub-competencies; a competency with neither a root group nor a sub-competency with a status gets no row.
   - Every write only ever raises a stored status, and each level commits before the next is read. :ref:`openedx-learning-adr-0004` records why.
   - An archived criterion is not evaluated when a grade is recorded, and a group's status is combined from its non-archived children only. Because no write lowers a stored status, a status already earned through a child that has since been archived is kept. Archiving recomputes nothing by itself: the change reaches a learner's statuses the next time a grade raises the status of a non-archived criterion beneath the archived item's parent group, or when an operator recomputes them.

   1. Add new database table for ``CompetencyMasteryStatuses`` with these columns:

      1. ``id``: unique primary key
      2. ``status``: unique status value (seeded values: “Demonstrated”, “AttemptedNotDemonstrated”, and “PartiallyAttempted”)

      Notes:

      - This table is system-owned lookup data and should be treated as immutable configuration, not user-authored rows.

   2. Add new database table for ``StudentCompetencyCriteriaStatus`` with these columns:

      1. ``id``: unique primary key
      2. ``competency_criteria_id``: Foreign key to ``CompetencyCriterion.id``
      3. ``user_id``: Foreign key pointing to user_id (presumably the learner's id, although it appears that it is possible for staff to get grades as well) in ``auth_user`` table
      4. ``status_id``: Foreign key to ``CompetencyMasteryStatuses.id``
      5. ``created``: The timestamp at which the student's criterion status row was first written.
      6. ``modified``: The timestamp at which the student's criterion status was last updated.

   3. Add a new database table for ``StudentCompetencyCriteriaGroupStatus`` with these columns:

      1. ``id``: unique primary key
      2. ``competency_criteria_group_id``: Foreign key to ``CompetencyCriteriaGroup.id``
      3. ``user_id``: Foreign key pointing to user_id (presumably the learner's id, although it appears that it is possible for staff to get grades as well) in ``auth_user`` table
      4. ``status_id``: Foreign key to ``CompetencyMasteryStatuses.id``
      5. ``created``: The timestamp at which the student's criteria-group status row was first written.
      6. ``modified``: The timestamp at which the student's criteria-group status was last updated.

   4. Add a new database table for ``StudentCompetencyStatus`` with these columns:

      1. ``id``: unique primary key
      2. ``oel_tagging_tag_id``: Foreign key pointing to Tag id
      3. ``user_id``: Foreign key pointing to user_id (presumably the learner's id, although it appears that it is possible for staff to get grades as well) in ``auth_user`` table
      4. ``status_id``: Foreign key to ``CompetencyMasteryStatuses.id``. This table should have a constraint to only allow status values of “Demonstrated” and “PartiallyAttempted” since it represents overall competency demonstration state, not in-progress states.
      5. ``created``: The timestamp at which the student's competency status row was first written.
      6. ``modified``: The timestamp at which the student's competency status was last updated.

7. Delete protection boundaries

   - If no related row exists in ``StudentCompetencyCriteriaStatus`` (the leaf-level learner status table, Decision 6) for a competency definition, delete behaves as it does today: a hard delete that cascades through competency metadata tables.
   - Once a related row exists in ``StudentCompetencyCriteriaStatus``, deletion of the associated competency definition row still succeeds, but as an archive (soft delete) instead of a hard delete: the row is hidden from authoring and new associations but remains queryable, so existing learner status rows stay resolvable. This archive-vs-hard-delete rule applies to ``oel_tagging_tag``, ``oel_tagging_taxonomy``, ``CompetencyTaxonomy``, ``oel_tagging_objecttag``, ``CompetencyCriteriaGroup``, and ``CompetencyCriteria``; see :ref:`openedx-learning-adr-0003` Decision 3 for ``oel_tagging_objecttag``'s own archive rule and traceability exception.
   - ``StudentCompetencyCriteriaStatus`` is what determines whether a record is protected. ``StudentCompetencyCriteriaGroupStatus`` and ``StudentCompetencyStatus`` are roll-up tables derived from it (Decision 6) and are never relied on alone for this purpose: :ref:`openedx-learning-adr-0004` writes the leaf table synchronously with the grade but rolls the two roll-up tables up later via an asynchronous task, which can lag behind the leaf or, per that ADR's Decision 5, need manual recovery. Checking only the roll-up tables could therefore miss real learner progress that has not rolled up yet.
   - Direct deletion of a ``CompetencyRuleProfile`` is never a hard delete; retirement is always archive-only, via a normal update to its ``archived`` column (Decision 3). However, if a taxonomy or course that is associated with a taxonomy- or course-scoped profile is deleted, then this profile will be deleted along with it.
   - For MVP, archiving a ``CompetencyCriteriaGroup`` or a ``CompetencyCriteria`` row is permanent, with one exception: an archived root ``CompetencyCriteriaGroup`` is reactivated when a new criterion is added for its competency (Decision 2). ``oel_tagging_objecttag`` follows :ref:`openedx-learning-adr-0003` Decision 3 instead.

.. image:: images/CompetencyCriteriaModel.png
   :alt: Competency Criteria Model
   :width: 80%
   :align: center


Example
-------
The following example illustrates how the decision model supports both defaults and overrides without requiring authors to specify every rule by hand.

Competency: "Writing Poetry" (a competency taxonomy tag)

Course: "Course X"

Content objects:

- Assignment 7: "Submit a Poem"
- Assignment 9: "Remix a Poem"

1. ``oel_tagging_objecttag``:

   - Assignment 7 tagged with "Writing Poetry"
   - Assignment 9 tagged with "Writing Poetry"

2. ``CompetencyRuleProfile``:

   - Taxonomy-scoped default: ``Grade >= 75%`` for this competency taxonomy

3. ``CompetencyCriteriaGroup``:

   - Root group uses ``OR``
   - Group A uses ``AND``
   - Group B uses ``AND``

4. ``CompetencyCriteria``:

   - Group A + Assignment 7 (uses default rule profile)
   - Group A + Assignment 9 (override to ``Grade >= 85%``)
   - Group B + Assignment 7 (uses default rule profile)
   - Group B + Assignment 9 (uses default rule profile)

This allows authors to set a single default rule for most tagged content, and only override where needed. It also lets the same tag/object association participate in multiple criteria groups without duplicating tagging rows.


Rejected Alternatives
---------------------
1. Update ``oel_tagging_taxonomy`` to have a new column for ``taxonomy_type`` where the value could be “Competency” or “Tag”.

   1. Pros

      1. Simpler model with fewer tables
      2. Reuses existing taxonomy table and keeps reads straightforward when checking taxonomy usage
      3. Avoids introducing an additional join for queries that only need to know whether a taxonomy is competency-enabled
   2. Cons

      1. Couples CBE concerns directly into the generic tagging domain model, reducing separation of concerns
      2. Makes ``oel_tagging_taxonomy`` less generic and encourages enum/flag growth as new specialized usages are added
      3. Prevents strong foreign key guarantees for CBE tables, since they can only point to ``oel_tagging_taxonomy`` and not specifically to competency-enabled taxonomies
      4. Makes it harder to keep competency features optional for deployments that only want generic tagging
      5. Increases risk of future refactor/migration work if the competency domain later needs to be split from tagging

2. Same as above except combine the ``CompetencyCriteria`` and ``oel_tagging_objecttag`` tables by adding the rule information as columns on the ``oel_tagging_objecttag`` table. This would be a more denormalized approach that would reduce the number of joins needed to retrieve competency achievement criteria information but would add complexity to the ``oel_tagging_objecttag`` table and make it less flexible for other uses.

   1. Pros

      1. Reduces number of joins needed to retrieve competency achievement criteria information
      2. Single-row lookup per object tag when the competency criteria is a 1:1 mapping to a tag/object association
      3. Potentially simpler UI/API if all consumers already pivot around ``objecttag`` and do not need criteria grouping
   2. Cons

      1. Dilutes semantics as ``objecttag`` stops being a pure generic tagging junction.
      2. Many nullable columns. Most tags won't be criteria; you'll add mostly-null fields unless they're scoped with a type discriminator and partial indexes.
      3. It becomes easy to create criteria rows missing required fields (rule profile, overrides) unless enforced with a discriminator and additional constraints.
      4. It breaks or complicates criteria grouping because a single ``objecttag`` may need to participate in multiple criteria groups. You would need to duplicate ``objecttag`` rows or add another join table, which defeats the intended simplification.
      5. Down the road, permissioning differences in who can create/edit criteria vs who can create/edit generic tags would be harder to implement and audit.
      6. Performance risk if the objecttag table becomes very large and is queried for both generic tagging and competency criteria use cases with mostly-null criteria fields.
      7. Future rule types may require different fields, further bloating ``objecttag`` and reducing performance for non-competency use cases.

3. Add a generic oel\_tagging\_objecttag\_metadata table to attempt to assist with pluggable metadata concept. This table would have foreign keys to each metadata table, currently only competency\_criteria\_group and competency\_criteria as well as a type field to indicate what metadata table is being pointed to.

   1. Pros

      1. Centrally organizes metadata associations in one place
   2. Cons

      1. Adds additional overhead to retrieve specific metadata

4. Split rule storage into per-type tables (for example, ``competency_criteria_grade_rule`` and ``competency_criteria_mastery_rule``) instead of a single JSON payload.

   1. Pros

      1. Provides stricter schemas and validation per rule type
   2. Cons

      1. Increases table count and join complexity as new rule types are added

5. Require a strict, always-cascading scope on ``CompetencyRuleProfile`` (organization always set; taxonomy only settable alongside organization; course only settable alongside both), instead of letting each row be scoped by at most one of the three independently.

   1. Pros

      1. At most one profile can ever apply to a given criterion by construction, without a separate uniqueness constraint or tiebreak field.
   2. Cons

      1. Does not fit taxonomies that span multiple organizations: a single taxonomy-wide default would need one duplicate profile per associated organization.
      2. Requires reconciling profiles whenever an organization is added to or removed from a taxonomy.
      3. Organization and taxonomy are not naturally nested (a taxonomy can belong to many organizations and vice versa), so forcing one to always contain the other does not reflect the actual relationship between them.

6. Enforce ``CompetencyRuleProfile`` scope uniqueness with per-scope conditional/partial unique constraints (Django ``UniqueConstraint(condition=Q(...))``) directly on the three nullable scope columns, instead of the derived ``scope_code`` column (Decision 3).

   1. Pros

      1. No new column; the constraint reads directly off the existing scope columns.
      2. The commonly-recommended Django pattern for "unique except when null" scoping.
   2. Cons

      1. Silently does not work on this project's tested and production database backend. Django compiles a conditional ``UniqueConstraint`` to a partial index, which MySQL does not support; Django raises only a non-fatal system-check warning (``models.W036``) and skips creating the constraint, leaving the uniqueness rule completely unenforced at the database level.
      2. The gap would surface only as a data-integrity incident under concurrent writes, not as a test or migration failure, since SQLite (used for quick local test runs) does support partial indexes and would mask the problem in that environment.

7. Let a new root replace an archived root for the same competency, by nulling the root's ``scope_code`` while archived as ``CompetencyRuleProfile`` does (Decision 3), instead of reactivating the archived root.

   1. Pros

      1. Both ``scope_code`` columns follow the same rule.
      2. An archived tree is never modified again.
   2. Cons

      1. Each learner has a single ``StudentCompetencyStatus`` row per competency, derived from the root. With a live root beside archived ones, every rollup and every read across learners' statuses would first have to decide which root counts.

Changelog
---------

2026-07-27:

* Made the learner status indexes unique, so there is one row per learner and node. This is what
  the in-place, monotone status updates in :ref:`openedx-learning-adr-0004` read, lock, and update.

2026-09-01:

* Amended Decisions 2, 3, 4, and 7 for issue #655: added archive-vs-hard-delete guardrails on
  records referenced by learner status (``CompetencyCriteriaGroup``, ``CompetencyCriteria``,
  ``Tag``, and ``Taxonomy``/``CompetencyTaxonomy``), and narrowed ``CompetencyRuleProfile`` scope
  to the single system-default row for this MVP. This entry supersedes the 2026-07-27 entry's
  characterization of :ref:`openedx-learning-adr-0004`'s locking behavior: the accepted ADR 0004
  has only its staff-correction path take a lock, not every update. That entry is left as
  originally written rather than edited in place.

2026-09-04:

* For issue #676: clarified that ``course_id`` applies to every group in a
  course-scoped subtree, not just the top one, and can't change after creation.
  Simplified retrieval scope and dropped the pagination note, since both assumed
  course-date windowing, which #676's new read path doesn't use.

2026-09-09:

* ``scope_code`` on ``CompetencyRuleProfile`` is now computed by
  application code instead of being database-generated, and is set to null while a
  profile is archived, freeing its scope for a replacement.

2026-10-22:

* For issue #872: added ``scope_code`` to ``CompetencyCriteriaGroup`` so the database holds at
  most one root per competency, made ``oel_tagging_tag_id`` and ``parent_id`` immutable after
  creation, scoped permanent archiving to groups and criteria for MVP with the archived root as
  the one reversible exception, and added Rejected Alternative 7. Corrected ``course_id`` and the root scope: only
  the course-level group carries ``course_id``, which supersedes the 2026-09-04 entry's statement
  that every group in a course-scoped subtree does. That entry is left as originally written.

2026-10-30:

* Amended Decisions 2 and 6 for issue #643. Evaluation combines a group's children as a set
  and ignores ``ordering``, which only gives the read API a stable sibling order; this
  supersedes the ordered, short-circuited evaluation the earlier text described. Decision 6's update flow now continues past the root group to the
  competency's own status row and up through parent competencies, and states what a
  competency with no criteria tree of its own receives.

2026-11-04:

* Clarified Decision 7: the roll-up tables are never relied on alone to protect a record.

2026-11-06:

* Decision 4 states that no ancestor or descendant of a competency tag may hold live criteria
  in the same course as that tag, and why.
* Amended Decision 6 for issue #815: a group is combined from its non-archived children only,
  a status already earned is kept, and archiving by itself recomputes nothing.

2026-11-17:

* For issue #694: recorded in Decisions 3 and 4 that a criterion copied to a new course run by a
  course rerun keeps its source criterion's rule profile or overrides, including an archived
  profile, and that course-scoped profiles leave open which profile a copied criterion gets.

2026-11-18:

* For issue #919: added ``subtree_course_id`` to ``CompetencyCriteriaGroup`` so a scoped read can
  select a course's groups in the database. The groups below a course-level group do not carry
  ``course_id``, because ``course_id`` identifies the course-level group, and its unique constraint
  allows one group per competency, course, and parent.
