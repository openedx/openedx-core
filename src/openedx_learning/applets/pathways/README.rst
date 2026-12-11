Pathways Applet
===============

A Pathway is a set of requirements a learner works through to earn some larger achievement. Each requirement is a
**Pathway Item**. The ADRs behind this applet are in ``docs/openedx_learning/decisions/``.

Where things live
-----------------

A Pathway is split in two, for the same reasons courses are.

The **catalog half** is ``openedx_catalog.models.CatalogPathway``: display name, ``PathwayCategory``, description,
and enrollment. It is *not* versioned, because marketing copy is revised frequently and casually and is
typically maintained by different people than the definition.

The **content half** is this applet: ``Pathway`` and ``PathwayItem``, both ``PublishableEntity`` subclasses, so the
definition is versioned and can always be inspected as of a given moment.

The link between them, ``Pathway.catalog_pathway``, lives here and never in ``openedx_catalog`` - that app must not know
about anything above it. It is one-to-one, so a Catalog Pathway is implemented by at most one Pathway, and it is fixed
for the Pathway's whole life, so it isn't versioned. A ``CatalogPathway`` cannot tell you what implements it; ask
``get_pathway_for_catalog_pathway()``, which looks it up from this side. To list Pathways, list their Catalog Pathways
with ``openedx_catalog.api.get_catalog_pathways()``, which filters by org and category.

A Pathway and its Items live in one Learning Package, reachable as ``pathway.publishable_entity.learning_package``.
By default, ``create_pathway_and_version()`` creates a new package, named after the Catalog Pathway, but a caller may
pass an existing one instead. Nothing may assume that a package holds a single Pathway, or that a Pathway's package can
be found from its Catalog Pathway (``openedx_content`` ADR 0012).

The Pathway/Item boundary
-------------------------

``Pathway`` holds an ordered list of ``PathwayItem`` objects through ``PathwayVersionRow``. The order is author-defined
and is the presentation order; it does not yet constrain the order of completion.

A Pathway owns its Items: each ``PathwayItem`` belongs to exactly one Pathway (``PathwayItem.pathway``) and is never
listed in another. What Pathways share is what options require - the same course run, for example, may fulfill Items in
several Pathways. Because an Item needs its Pathway to exist first, a new Pathway starts with an empty version; its Items
are created afterwards and listed in the next version.

Item completion and Pathway completion are separate concerns. An Item is complete or not, decided by its own fulfillment
rules. A Pathway's completion is computed from its Items' completion and never reaches past that boundary. In the MVP a
Pathway is complete when all of its Items are; configurable criteria are expected later.

That boundary is why new fulfillment types - section completion, competency attainment, admin override - can be added
without restructuring Pathways or rewriting how Pathway completion is computed.

Fulfillment options
-------------------

A ``PathwayItemVersion`` holds a list of ``FulfillmentOption`` rows: the ways to fulfill the Item. Fulfilling *any one*
of them fulfills the Item. ``FulfillmentOption`` is generic - it records only the Item version and the option's
priority - and what an option requires lives in a concrete subclass, through multi-table inheritance. An Item version has
no direct relationship to any concrete type, so code that reads an Item has to ask what kind of option it is looking at
(``get_concrete_option()``) instead of assuming one type.

This applet knows nothing about any concrete type. Each type is a subclass defined in another applet or a plugin, with
a ``type_code``, registered with ``@FulfillmentOption.register_subclass``. It can name the relations to fetch along with
it (``select_related_fields``) and check the options of its type that one Item version lists together
(``validate_options()``), e.g. to reject a duplicate. The API takes options as instances of their concrete types and
copies them into each new Item version, so everything that defines an option has to live in its own table's fields.
Every option stores its type's code, so options of a type whose code has been uninstalled can still be recognized, and
are never silently dropped from the next version. This layer may need reworking as new types arrive, such as section
completion or a nested Pathway.

The list is ordered by **priority**, and priority matters only outside fulfillment. It picks the option a learner starts
on when they begin the Item, and, for a learner already working on several of them, the one to show on their dashboard.
Fulfillment itself ignores the order and considers every option in the list.

For now, the only type is passing a course run, defined by the ``pathway_course_runs`` applet. ``.importlinter`` keeps
this applet from depending on it, so course runs use the same extension points as any other type.

Pathways define no grading of their own, for any type of option.

What isn't here yet
-------------------

**Evaluating and storing fulfillment for a learner.** This applet only defines what fulfills each Item. When, and how,
a learner's fulfillment of an Item is determined and recorded is a separate design, and nothing here assumes one.

The read-only lookups that evaluation is likely to need already exist: ``get_pathways_with_fulfillment_options()`` finds
every Pathway that a set of options counts towards, and ``get_pathway_items_with_fulfillment_options()`` the Items. Each
concrete type builds on them, e.g. ``get_pathways_containing_course_run()``. For a change to an Item, the Item's own
``pathway`` is the only Pathway affected.

**Learner-state models.** No fulfillment or completion records exist yet. Nothing in the current models has to be
revisited to add them - Item completion is a yes/no contract that can be extended additively, and a record of how a
learner fulfilled an Item can point at the ``FulfillmentOption`` they took, whatever its type.
