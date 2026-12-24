"""
Archive-agnostic validation of the input data models.

This sits between ``payload.py`` (which knows about files) and ``loading.py``
(which knows about the database). It answers one question: is this input good
enough to load? It never raises -- every problem it finds is collected onto
``ValidatedLearningPackageInput.errors`` so that someone repairing an archive by
hand can see everything that's wrong in one pass.

There are three sources of errors here:

1. Errors that ``payload.py`` already found while reading the files. Those are
   ``ExtractionError`` instances and are carried through as-is.
2. Schema errors. Each part of the input ("meta", "learning_package", every
   entity and every collection) is validated on its own, against its own
   pydantic model. Doing it piece by piece means that we know which file an
   error belongs to, and that one broken file doesn't keep us from checking the
   rest.
3. Consistency errors -- cross-references that pydantic has no way to express,
   like a container listing a child that isn't anywhere in the archive. These
   are checked across every part that passed the step before.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TypeVar

import attrs
from fsspec.implementations.dirfs import DirFileSystem
from pydantic import ValidationError

from ..containers import api as containers_api
from .errors import (
    BackupRestoreError,
    ConsistencyError,
    ContainerCycleError,
    DuplicateEntityVersionError,
    DuplicateKeyError,
    MissingEntityVersionError,
    SchemaError,
    UnknownContainerTypeError,
    UnresolvedChildError,
    UnresolvedCollectionMemberError,
)
from .ordering import order_containers
from .payload import UnvalidatedLearningPackageInput
from .schema import (
    CollectionInputData,
    CompletePackageInputData,
    EntityInputData,
    InputData,
    LearningPackageInputData,
    MetaInputData,
)

InputDataT = TypeVar("InputDataT", bound=InputData)


@attrs.define(frozen=True)
class ValidatedLearningPackageInput:
    """
    The result of validating an archive's contents.

    ``errors`` being non-empty means that the restore must not proceed. ``data``
    is the validated input, and is ``None`` whenever there are errors.
    """
    data: CompletePackageInputData | None
    errors: list[BackupRestoreError]

    # The re-rooted filesystem from extraction. ``fs.path`` is the folder inside
    # the archive that was treated as its root, or "" if there wasn't one. See
    # UnvalidatedLearningPackageInput.fs comments for more details.
    fs: DirFileSystem


@attrs.define(frozen=True)
class _ValidParts:
    """
    The parts of the input that passed schema validation.

    This is what the consistency checks get to look at. It can be less than the
    whole input, because we still want to run those checks on the files that are
    fine when some other file is broken.
    """
    entities: list[EntityInputData]
    collections: list[CollectionInputData]

    # The key of every entity that the archive defines, *including* the ones
    # that failed schema validation. A reference to a broken entity is not a
    # dangling reference, and reporting it as one would send the user looking
    # for a second problem that isn't there.
    declared_entity_keys: frozenset[str]


def validate(
    unvalidated_lp: UnvalidatedLearningPackageInput,
) -> ValidatedLearningPackageInput:
    """
    Validate extracted archive data, gathering every error we can find.
    """
    raw_data = unvalidated_lp.raw_data

    # Extraction errors are already BackupRestoreErrors, so they just come along.
    errors: list[BackupRestoreError] = list(unvalidated_lp.errors)

    # If extraction couldn't read package.toml, then it has already said so, and
    # we don't need to add that the two parts that come from it are missing.
    # But if nothing went wrong and they're still not here, that's an error.
    report_if_missing = not unvalidated_lp.errors
    meta = _validate_required_part(MetaInputData, raw_data, "meta", errors, report_if_missing)
    learning_package = _validate_required_part(
        LearningPackageInputData, raw_data, "learning_package", errors, report_if_missing
    )

    raw_entities = _raw_items(raw_data, "entities", errors)
    raw_collections = _raw_items(raw_data, "collections", errors)
    valid_parts = _ValidParts(
        entities=_validate_items(EntityInputData, raw_entities, errors),
        collections=_validate_items(CollectionInputData, raw_collections, errors),
        declared_entity_keys=frozenset(
            # Strip the keys like the schema would, so that they compare equal.
            raw_entity["key"].strip()
            for raw_entity in raw_entities
            if isinstance(raw_entity, dict) and isinstance(raw_entity.get("key"), str)
        ),
    )

    for check in _CONSISTENCY_CHECKS:
        errors.extend(check(valid_parts))

    if errors or meta is None or learning_package is None:
        data = None
    else:
        data = CompletePackageInputData(
            meta=meta,
            learning_package=learning_package,
            entities=valid_parts.entities,
            collections=valid_parts.collections,
        )

    return ValidatedLearningPackageInput(data=data, errors=errors, fs=unvalidated_lp.fs)


# --- Schema validation, one part at a time ---


def _validate_required_part(
    model_cls: type[InputDataT],
    raw_data: dict,
    part_name: str,
    errors: list[BackupRestoreError],
    report_if_missing: bool,
) -> InputDataT | None:
    """
    Validate one of the two parts that every archive has exactly one of.

    Returns None if the part is missing or isn't valid.
    """
    if part_name not in raw_data:
        if report_if_missing:
            errors.append(SchemaError("Field required", location=(part_name,)))
        return None

    # Errors in these get the name of the part in front of their location, to
    # distinguish the two of them: they come from the same file.
    return _validate(model_cls, raw_data[part_name], errors, location_prefix=(part_name,))


def _raw_items(raw_data: dict, part_name: str, errors: list[BackupRestoreError]) -> list:
    """
    Return the list of raw entities or collections, or an error if it isn't one.
    """
    raw_items = raw_data.get(part_name, [])
    if not isinstance(raw_items, list):
        errors.append(SchemaError("Input should be a valid list", location=(part_name,)))
        return []
    return raw_items


def _validate_items(
    model_cls: type[InputDataT],
    raw_items: list,
    errors: list[BackupRestoreError],
) -> list[InputDataT]:
    """
    Validate each entity or collection on its own, and return the valid ones.
    """
    valid_items = []
    for raw_item in raw_items:
        item = _validate(model_cls, raw_item, errors)
        if item is not None:
            valid_items.append(item)
    return valid_items


def _validate(
    model_cls: type[InputDataT],
    raw: object,
    errors: list[BackupRestoreError],
    location_prefix: tuple = (),
) -> InputDataT | None:
    """
    Validate ``raw`` against ``model_cls``, adding to ``errors`` if it fails.

    Pydantic reports every problem that it finds in one go, and we make a
    SchemaError for each of them. They are reported against the file that the
    data came from, which every part of the input records as its "src_path".
    """
    try:
        return model_cls.model_validate(raw)
    except ValidationError as validation_error:
        src_path = raw.get("src_path") if isinstance(raw, dict) else None
        if not isinstance(src_path, str):
            src_path = None

        for error_details in validation_error.errors():
            errors.append(
                SchemaError(
                    # This is how pydantic starts the message for any error
                    # that comes from our own validators.
                    message=error_details["msg"].removeprefix("Value error, "),
                    path=src_path,
                    location=(*location_prefix, *error_details["loc"]),
                )
            )
        return None


# --- Consistency checks ---
#
# Every check here corresponds to something that would otherwise blow up in the
# middle of ``loading.py``, with a traceback pointing at our code instead of at
# the part of the archive that's actually wrong.
#
# Each one is a function that takes the valid parts of the input and yields an
# error for every problem that it finds. They don't depend on each other. To add
# a check, write the function and add it to _CONSISTENCY_CHECKS at the bottom.


def _check_for_duplicate_keys(parts: _ValidParts) -> Iterator[ConsistencyError]:
    """
    Check: no two entities share a key, and no two collections do either.

    This is what the entities and collections are kept in lists for. Had they
    been put into dicts by key, a second definition would have replaced the
    first without a trace.
    """
    for label, items in (("Entity", parts.entities), ("Collection", parts.collections)):
        first_seen_in: dict[str, str | None] = {}
        for item in items:
            if item.key in first_seen_in:
                yield DuplicateKeyError(
                    f'{label} "{item.key}" is already defined in {first_seen_in[item.key]}',
                    path=item.src_path,
                )
            else:
                first_seen_in[item.key] = item.src_path


def _check_container_types(parts: _ValidParts) -> Iterator[ConsistencyError]:
    """
    Check: every Container is of a type that this system knows how to create.

    Which types those are depends on what's installed, so the schema can't know.
    """
    for entity in parts.entities:
        type_code = entity.container_type_code
        if type_code is None:
            continue
        try:
            containers_api.get_container_subclass(type_code)
        except containers_api.ContainerImplementationMissingError:
            yield UnknownContainerTypeError(
                f'Entity "{entity.key}" is a container of type "{type_code}", '
                "which this system does not support",
                path=entity.src_path,
            )


def _check_versions(parts: _ValidParts) -> Iterator[ConsistencyError]:
    """
    Check: an entity's versions are distinct, and its pointers land on them.
    """
    for entity in parts.entities:
        version_nums = [version.version_num for version in entity.versions]

        # Check: no version_num declared twice for the same entity.
        for duplicated in sorted({num for num in version_nums if version_nums.count(num) > 1}):
            yield DuplicateEntityVersionError(
                f'Entity "{entity.key}" declares version {duplicated} more than once',
                path=entity.src_path,
            )

        # Check: the draft/published pointers name versions that exist here.
        for label, pointer in (("draft", entity.draft), ("published", entity.published)):
            if pointer.version_num is not None and pointer.version_num not in version_nums:
                yield MissingEntityVersionError(
                    f'Entity "{entity.key}" points [entity.{label}] at version '
                    f"{pointer.version_num}, which is not in the archive",
                    path=entity.src_path,
                )


def _check_children(parts: _ValidParts) -> Iterator[ConsistencyError]:
    """
    Check: every child of every container version is in the archive.

    We don't check here that it's the right *type* of child, e.g. that a Unit
    only holds Components. Each type of Container has its own rules for that,
    and they're written against the models, which don't exist until we load.
    The loader reports it if one of those rules turns a child away.
    """
    for entity in parts.entities:
        for version in entity.versions:
            if version.container is None:
                continue
            for child_key in version.container.children:
                if child_key not in parts.declared_entity_keys:
                    yield UnresolvedChildError(
                        f'Entity "{entity.key}" v{version.version_num} lists child '
                        f'"{child_key}", which is not defined in the archive',
                        path=entity.src_path,
                    )


def _check_for_container_cycles(parts: _ValidParts) -> Iterator[ConsistencyError]:
    """
    Check: no Container contains itself, directly or through its children.

    The loader creates children before the Containers that hold them, and there
    is no order that it could do that in if the Containers go around in a loop.

    Containers can be tangled into a great many loops that share entities with
    each other, so we don't try to list them all. We report one. If there are
    more, the next attempt will report the next one.
    """
    _ordered_keys, stuck = order_containers(parts.entities)
    if not stuck:
        return

    # Every Container that's stuck is waiting for at least one child that is
    # also stuck. So if we keep stepping from parent to child, we have to come
    # back around to somewhere that we've already been, and that's a loop.
    steps_to: dict[str, int] = {}
    key = min(stuck)  # Wherever we start, we want to start there every time.
    while key not in steps_to:
        steps_to[key] = len(steps_to)
        key = min(stuck[key])
    loop = list(steps_to)[steps_to[key]:]

    src_paths = {entity.key: entity.src_path for entity in parts.entities}
    yield ContainerCycleError(
        f'Entity "{key}" contains itself: {" > ".join([*loop, key])}',
        path=src_paths[key],
    )


def _check_collection_members(parts: _ValidParts) -> Iterator[ConsistencyError]:
    """
    Check: everything that a collection lists is in the archive.
    """
    for collection in parts.collections:
        for entity_key in collection.entities:
            if entity_key not in parts.declared_entity_keys:
                yield UnresolvedCollectionMemberError(
                    f'Collection "{collection.key}" lists entity "{entity_key}", '
                    "which is not defined in the archive",
                    path=collection.src_path,
                )


_CONSISTENCY_CHECKS: tuple[Callable[[_ValidParts], Iterator[ConsistencyError]], ...] = (
    _check_for_duplicate_keys,
    _check_container_types,
    _check_versions,
    _check_children,
    _check_for_container_cycles,
    _check_collection_members,
)
