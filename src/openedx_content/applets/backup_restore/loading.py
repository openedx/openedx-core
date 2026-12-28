"""
Logic for taking the logical schema model for a Learning Package and loading it
into the database.
"""
from __future__ import annotations

import mimetypes
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache, partial

from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError
from django.db.transaction import atomic
from fsspec.implementations.dirfs import DirFileSystem

from ..collections import api as collections_api
from ..components import api as components_api
from ..components.models import Component
from ..containers import api as containers_api
from ..containers.models import Container
from ..media import api as media_api
from ..media.models import Media
from ..publishing import api as publishing_api
from ..publishing.models import LearningPackage, PublishableEntity
from .errors import LoadError
from .ordering import order_containers
from .results import ArchiveInfo, LoadResult
from .schema import CompletePackageInputData, EntityInputData, FileMediaInputData, TextMediaInputData
from .validation import ValidatedLearningPackageInput

# These are what the content APIs raise when they're handed something that they
# won't save, as opposed to when something has gone wrong with the database.
_REFUSALS = (ValidationError, IntegrityError, DataError)


@dataclass(kw_only=True, slots=True)
class _LoadedEntity:
    """
    An entity that we've created, and what we need to remember about it.
    """
    entity_input: EntityInputData
    entity_id: PublishableEntity.ID

    # The Component or Container itself. This is what a Container version is
    # given as a child.
    model: Component | Container

    # The versions we created, as {version_num: PublishableEntityVersion id}.
    version_ids: dict[int, int]

    # The version_num that its Draft points to right now, which changes as we go
    # along. Keeping track of it here saves us from asking the database.
    draft_version_num: int | None


class Loader:
    """
    Loads the validated input into a Learning Package in the database.

    This class does not understand the specifics of the archive file format. It
    only needs the ValidatedLearningPackageInput.
    """

    @dataclass(frozen=True, kw_only=True, slots=True)
    class Target:
        """
        Where to load the input, on whose behalf, and what time to call it.
        """
        learning_package: LearningPackage
        user_id: int | None
        loaded_at: datetime

    def __init__(self, validated_input: ValidatedLearningPackageInput):
        if validated_input.data is None:
            raise ValueError(
                "Cannot load a LearningPackage from input that failed validation."
            )
        self.data: CompletePackageInputData = validated_input.data
        self.fs: DirFileSystem = validated_input.fs

        # Sorted so that creation order stays deterministic regardless of the
        # order the archive's files happened to be read in.
        entity_inputs = sorted(self.data.entities, key=lambda entity: entity.key)
        self.component_inputs = [entity for entity in entity_inputs if entity.component is not None]

        # Containers have to be created after everything that they hold.
        container_inputs = {entity.key: entity for entity in entity_inputs if entity.container is not None}
        ordered_keys, stuck = order_containers(container_inputs.values())
        if stuck:
            # validation.py should have rejected this already.
            raise ValueError(f"These containers contain themselves: {', '.join(sorted(stuck))}")
        self.container_inputs = [container_inputs[key] for key in ordered_keys]

        # Look these up now, so that a type we can't create stops us before we
        # write anything. This is another thing that validation.py checks for.
        self.container_classes = {
            type_code: containers_api.get_container_subclass(type_code)
            for type_code in {entity.container_type_code for entity in self.container_inputs}
            if type_code is not None
        }

    def load_into(self, target: Target) -> LoadResult:
        """
        This method intentionally takes a target (LearningPackage, User,
        Datetime) instead of putting that information into Loader object state.
        My hope is that this pattern will make it easier to adapt into handling
        incremental imports where we have to test the same input being imported
        into multiple Learning Packages with existing state.

        Everything is loaded, or nothing is. If any part of the input is refused
        on its way into the database, we raise a ``LoadError`` and whatever was
        written before that point is rolled back.
        """
        with atomic(savepoint=False):
            bulk_change_context_for_time = partial(
                publishing_api.bulk_draft_changes_for,
                target.learning_package.id,
                changed_by=target.user_id,
            )

            # DraftChangeLog 1: Add all the PublishableEntities and their versions,
            # and set their versions to prepare for for publishing.
            with bulk_change_context_for_time(changed_at=target.loaded_at):
                loaded_entities = self.load_components_into(target)
                self.load_containers_into(target, loaded_entities)
                self.set_draft_versions(target.loaded_at, target, loaded_entities, for_publishing=True)

            publishing_api.publish_all_drafts(
                target.learning_package.id,
                published_at=target.loaded_at,
                published_by=target.user_id,
                message="Restore from backup.",
            )

            # DraftChangeLog 2: Set all PublishableEntities to their proper draft.
            # At this point, all versions have been loaded, and the correct versions
            # have been published, but the current draft version might be wrong.
            #
            # The history display will want draft changes to be slightly after the
            # published log entry.
            changed_at = target.loaded_at + timedelta(seconds=1)
            with bulk_change_context_for_time(changed_at=changed_at):
                self.set_draft_versions(changed_at, target, loaded_entities, for_publishing=False)

            # Collections are added at the end, in case publishing of contents would
            # cause more thrashing w.r.t. search indexing.
            self.load_collections_into(target, loaded_entities)

        return self.build_load_result(target)

    def build_load_result(self, target: Target) -> LoadResult:
        """
        Summarize what we just loaded.

        Everything was loaded or nothing was, so we can count what's in the
        input rather than going back to the database for it.
        """
        return LoadResult(
            learning_package=target.learning_package,
            archive=ArchiveInfo(
                package_ref=self.data.learning_package.key,
                format_version=self.data.meta.format_version,
                created_at=self.data.meta.created_at,
                created_by=self.data.meta.created_by,
                created_by_email=self.data.meta.created_by_email,
                origin_server=self.data.meta.origin_server,
            ),
            num_components=len(self.component_inputs),
            num_collections=len(self.data.collections),
            num_containers_by_type=dict(
                Counter(str(entity.container_type_code) for entity in self.container_inputs)
            ),
        )

    def load_components_into(self, target: Target) -> dict[str, _LoadedEntity]:
        """
        Create every Component and its versions, and return them by key.

        The returned mapping is what containers use to resolve their
        children, so this has to run before any container is loaded.
        """

        @cache  # inner fn, so won't persist across calls to load_components_into
        def _get_component_type(namespace: str, name: str):
            return components_api.get_or_create_component_type(namespace, name)

        @cache  # inner fn, so won't persist across calls to load_components_into
        def _get_media_type_id(mime_type: str) -> int:
            return media_api.get_or_create_media_type(mime_type).id

        loaded_entities = {}
        for entity_input in self.component_inputs:
            assert entity_input.component is not None
            try:
                component_type = _get_component_type(
                    entity_input.component.namespace, entity_input.component.type_name
                )
                component = components_api.create_component(
                    target.learning_package.id,
                    component_type=component_type,
                    component_code=entity_input.component.component_code,
                    created=entity_input.created,
                    created_by=target.user_id,
                    can_stand_alone=entity_input.can_stand_alone,
                )

                version_ids = {}
                for version_input in sorted(entity_input.versions, key=lambda v: v.version_num):
                    version_media = version_input.component.media if version_input.component else {}
                    media_ids: dict[str, Media.ID | Media | bytes | None] = {}
                    for path, media_input in version_media.items():
                        media_type_id = _get_media_type_id(self.mime_type_for(path, component_type.name))
                        match media_input:
                            case TextMediaInputData():
                                media = media_api.get_or_create_text_media(
                                    target.learning_package.id,
                                    media_type_id,
                                    text=media_input.text,
                                    created=target.loaded_at,
                                )
                            case FileMediaInputData():
                                media = media_api.get_or_create_file_media(
                                    target.learning_package.id,
                                    media_type_id,
                                    data=self.fs.read_bytes(media_input.file),
                                    created=target.loaded_at,
                                )
                        media_ids[path] = media.id

                    # TODO: Modify create_next_component_version to take a Component
                    # as an option, to save the needless fetches.
                    component_version = components_api.create_next_component_version(
                        component.id,
                        title=version_input.title,
                        media_to_replace=media_ids,
                        created=target.loaded_at,
                        created_by=target.user_id,
                        force_version_num=version_input.version_num,
                        # The archive has all of the media for every version, so
                        # each version gets exactly what's listed for it. If we
                        # let a version start from the one before it, then a
                        # file that had been taken out would come back.
                        ignore_previous_media=True,
                    )
                    version_ids[version_input.version_num] = component_version.pk
            except _REFUSALS as exc:
                raise self._load_error_for(entity_input, exc) from exc

            loaded_entities[entity_input.key] = _LoadedEntity(
                entity_input=entity_input,
                entity_id=component.publishable_entity_id,
                model=component,
                version_ids=version_ids,
                # Creating a version also points the Draft at it, and we created
                # them in order, so the Draft is at the last one.
                draft_version_num=max(version_ids, default=None),
            )

        return loaded_entities

    @staticmethod
    def mime_type_for(media_path: str, component_type_name: str) -> str:
        """
        Work out the MIME type of a piece of a Component version's media.

        The archive doesn't record this, so we go by the name of the file.
        """
        if media_path == "block.xml":
            return f"application/vnd.openedx.xblock.v1.{component_type_name}+xml"

        mime_type, _encoding = mimetypes.guess_type(media_path)
        return mime_type or "application/octet-stream"

    def load_containers_into(self, target: Target, loaded_entities: dict[str, _LoadedEntity]) -> None:
        """
        Create every Container and its versions, and add them to loaded_entities.

        ``self.container_inputs`` is in an order that has every Container after
        whatever it holds, so the children of each one are already in
        ``loaded_entities`` by the time that we get to it.
        """
        for entity_input in self.container_inputs:
            try:
                container = containers_api.create_container(
                    target.learning_package.id,
                    # A Container's code is the same as its entity ref (i.e. its
                    # key here). That is how Containers are created at the
                    # moment, and the schema checks that the key will do as a
                    # code.
                    entity_input.key,
                    created=entity_input.created,
                    created_by=target.user_id,
                    container_cls=self.container_classes[str(entity_input.container_type_code)],
                    can_stand_alone=entity_input.can_stand_alone,
                )

                version_ids = {}
                for version_input in sorted(entity_input.versions, key=lambda v: v.version_num):
                    child_keys = version_input.container.children if version_input.container else []
                    container_version = containers_api.create_next_container_version(
                        container,
                        title=version_input.title,
                        entities=[loaded_entities[child_key].model for child_key in child_keys],
                        created=target.loaded_at,
                        created_by=target.user_id,
                        force_version_num=version_input.version_num,
                    )
                    version_ids[version_input.version_num] = container_version.pk
            except _REFUSALS as exc:
                raise self._load_error_for(entity_input, exc) from exc

            loaded_entities[entity_input.key] = _LoadedEntity(
                entity_input=entity_input,
                entity_id=container.publishable_entity_id,
                model=container,
                version_ids=version_ids,
                draft_version_num=max(version_ids, default=None),
            )

    def load_collections_into(self, target: Target, loaded_entities: dict[str, _LoadedEntity]) -> None:
        """
        Create Collections and add their members.
        """
        for collection_input in self.data.collections:
            try:
                collections_api.create_collection(
                    target.learning_package.id,
                    collection_code=collection_input.key,
                    title=collection_input.title,
                    created_by=target.user_id,
                    description=collection_input.description or "",
                )
                member_ids = [loaded_entities[key].entity_id for key in collection_input.entities]
                if member_ids:
                    collections_api.add_to_collection(
                        target.learning_package.id,
                        collection_code=collection_input.key,
                        entities_qset=publishing_api.get_publishable_entities(
                            target.learning_package.id
                        ).filter(id__in=member_ids),
                        created_by=target.user_id,
                    )
            except _REFUSALS as exc:
                raise LoadError(
                    f'Could not load collection "{collection_input.key}": {_reason_for(exc)}',
                    path=collection_input.src_path,
                ) from exc

    def set_draft_versions(
        self,
        set_at: datetime,
        target: Target,
        loaded_entities: dict[str, _LoadedEntity],
        for_publishing: bool,
    ) -> None:
        """
        Point every entity's draft at the version the archive asks for.

        This runs twice. The first pass (``for_publishing=True``) sets each
        draft to the version that should end up published, so that
        ``publish_all_drafts`` publishes the right thing. The second pass
        sets the drafts to their real values.

        In either pass, the version asked for can be None. For the first pass,
        that's an entity that has never been published. For the second, it's one
        whose draft has been deleted.
        """
        for loaded_entity in loaded_entities.values():
            entity_input = loaded_entity.entity_input
            if for_publishing:
                wanted_version_num = entity_input.published.version_num
            else:
                wanted_version_num = entity_input.draft.version_num

            # The version we want to set is already the current draft, which
            # means there's nothing to do.
            if wanted_version_num == loaded_entity.draft_version_num:
                continue

            if wanted_version_num is None:
                wanted_version_id = None
            else:
                wanted_version_id = loaded_entity.version_ids[wanted_version_num]

            publishing_api.set_draft_version(
                loaded_entity.entity_id,
                wanted_version_id,
                set_at=set_at,
                set_by=target.user_id,
            )
            loaded_entity.draft_version_num = wanted_version_num

    @staticmethod
    def _load_error_for(entity_input: EntityInputData, exc: Exception) -> LoadError:
        """
        Make the LoadError for an entity that was refused.
        """
        return LoadError(
            f'Could not load entity "{entity_input.key}": {_reason_for(exc)}',
            path=entity_input.src_path,
        )


def _reason_for(exc: Exception) -> str:
    """
    Describe why something was refused, in a way that fits on one line.
    """
    if isinstance(exc, ValidationError):
        # str() of one of these looks like a Python list: "['Some message']"
        return " ".join(exc.messages)
    return str(exc)
