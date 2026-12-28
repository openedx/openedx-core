"""
Helpers for the restore tests: building small archives, and comparing what ended
up in the database.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from openedx_content.applets.collections import api as collections_api
from openedx_content.applets.components import api as components_api
from openedx_content.applets.containers import api as containers_api
from openedx_content.applets.media import api as media_api
from openedx_content.applets.publishing import api as publishing_api
from openedx_content.models_api import (
    Component,
    ComponentVersionMedia,
    LearningPackage,
    PublishableEntityVersion,
    Section,
    Subsection,
    Unit,
)

PACKAGE_TOML = """\
[meta]
format_version = 1
created_by = "eddy"
created_by_email = "eddy@axim.org"
created_at = 2026-03-11T19:20:20.394360Z
origin_server = "studio.local.openedx.io"

[learning_package]
title = "Fun Library"
key = "lib:Axim:FunLib"
description = "My very fun library!"
created = 2026-02-11T16:32:47.524556Z
updated = 2026-02-20T16:32:47.524556Z
"""

ENTITY_CREATED = "2026-04-08T15:22:12.780012Z"


def _entity_toml(
    key: str,
    *,
    draft: int | None,
    published: int | None,
    can_stand_alone: bool,
    created: str,
    container_kind: str | None = None,
) -> list[str]:
    """The lines of the [entity] table that Components and Containers share."""
    lines = [
        "[entity]",
        f"can_stand_alone = {str(can_stand_alone).lower()}",
        f'key = "{key}"',
        f"created = {created}",
        "",
    ]
    # This mirrors what our own backup writes: no [entity.draft] table at all if
    # there's no draft, but an empty [entity.published] table if the entity has
    # never been published.
    if draft is not None:
        lines += ["[entity.draft]", f"version_num = {draft}", ""]
    lines += ["[entity.published]"]
    if published is not None:
        lines += [f"version_num = {published}"]
    lines += [""]
    if container_kind is not None:
        lines += [f"[entity.container.{container_kind}]", ""]
    return lines


def component_toml(
    code: str,
    type_name: str = "html",
    *,
    versions: tuple[int, ...] = (1,),
    draft: int | None = 1,
    published: int | None = 1,
    can_stand_alone: bool = True,
    created: str = ENTITY_CREATED,
) -> str:
    """
    The TOML for an XBlock Component. Its versions are titled "{code} v{num}".
    """
    lines = _entity_toml(
        f"xblock.v1:{type_name}:{code}",
        draft=draft,
        published=published,
        can_stand_alone=can_stand_alone,
        created=created,
    )
    for version_num in versions:
        lines += ["[[version]]", f'title = "{code} v{version_num}"', f"version_num = {version_num}", ""]
    return "\n".join(lines)


def container_toml(
    key: str,
    kind: str,
    children_by_version: dict[int, list[str]],
    *,
    draft: int | None = 1,
    published: int | None = 1,
    can_stand_alone: bool = True,
    created: str = ENTITY_CREATED,
) -> str:
    """
    The TOML for a Container. Its versions are titled "{key} v{num}".
    """
    lines = _entity_toml(
        key,
        draft=draft,
        published=published,
        can_stand_alone=can_stand_alone,
        created=created,
        container_kind=kind,
    )
    for version_num, children in children_by_version.items():
        children_toml = ", ".join(f'"{child_key}"' for child_key in children)
        lines += [
            "[[version]]",
            f'title = "{key} v{version_num}"',
            f"version_num = {version_num}",
            "",
            "[version.container]",
            f"children = [{children_toml}]",
            "",
        ]
    return "\n".join(lines)


def collection_toml(key: str, entities: list[str], title: str | None = None, description: str = "") -> str:
    """The TOML for a Collection."""
    entities_toml = ", ".join(f'"{entity_key}"' for entity_key in entities)
    return "\n".join([
        "[collection]",
        f'title = "{title or key.title()}"',
        f'key = "{key}"',
        f'description = "{description}"',
        "created = 2026-03-11T19:20:20.394360Z",
        f"entities = [{entities_toml}]",
        "",
    ])


def component_path(code: str, type_name: str = "html") -> str:
    """Where our backup would put the TOML file of an XBlock Component."""
    return f"entities/xblock.v1/{type_name}/{code}.toml"


def media_path(code: str, version_num: int, path: str, type_name: str = "html") -> str:
    """Where our backup would put a media file of a version of an XBlock Component."""
    return f"entities/xblock.v1/{type_name}/{code}/component_versions/v{version_num}/{path}"


def write_archive(root: Path | str, files: dict[str, str | bytes]) -> str:
    """
    Write an unzipped archive out under ``root``, and return its path.

    ``files`` maps archive-relative paths to their contents. A package.toml is
    added if there isn't one.
    """
    for rel_path, contents in ({"package.toml": PACKAGE_TOML} | files).items():
        target = Path(root) / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, bytes):
            target.write_bytes(contents)
        else:
            target.write_text(contents, encoding="utf-8")
    return str(root)


def snapshot_of(learning_package_id: LearningPackage.ID) -> dict:
    """
    Describe everything in a Learning Package that a backup is meant to keep.

    Two Learning Packages that hold the same content give equal snapshots, so
    this is how we compare an original to its restored copy, or what two
    different implementations made of the same archive.

    It leaves out whatever is expected to differ: database IDs, the Learning
    Package's own fields, who created things, and the timestamps on versions,
    which the archive format doesn't record.
    """
    entities = {}
    for entity in publishing_api.get_publishable_entities(learning_package_id).order_by("entity_ref"):
        if hasattr(entity, "component"):
            kind = f"component {entity.component.component_type.namespace}:{entity.component.component_type.name}"
        elif hasattr(entity, "container"):
            kind = f"container {containers_api.get_container_type_code_of(entity.container)}"
        else:
            kind = "unknown"

        draft = publishing_api.get_draft_version(entity)
        published = publishing_api.get_published_version(entity)
        entities[entity.entity_ref] = {
            "kind": kind,
            "can_stand_alone": entity.can_stand_alone,
            "created": entity.created,
            "draft": draft.version_num if draft else None,
            "published": published.version_num if published else None,
            "versions": {
                version.version_num: _version_snapshot(version)
                for version in PublishableEntityVersion.objects.filter(entity=entity).order_by("version_num")
            },
        }

    collections = {
        collection.collection_code: {
            "title": collection.title,
            "description": collection.description,
            "entities": sorted(collection.entities.values_list("entity_ref", flat=True)),
        }
        for collection in collections_api.get_collections(learning_package_id).order_by("collection_code")
    }

    return {"entities": entities, "collections": collections}


def _version_snapshot(version: PublishableEntityVersion) -> dict:
    """The part of a snapshot that describes one version of an entity."""
    snapshot: dict = {"title": version.title}
    if hasattr(version, "componentversion"):
        snapshot["media"] = {
            cvm.path: {
                "media_type": str(cvm.media.media_type),
                "hash_digest": cvm.media.hash_digest,
            }
            for cvm in ComponentVersionMedia.objects.filter(
                component_version=version.componentversion
            ).select_related("media__media_type")
        }
    if hasattr(version, "containerversion"):
        snapshot["children"] = containers_api.get_container_children_entity_refs(version.containerversion)
    return snapshot


def build_sample_learning_package(package_ref: str, user_id: int | None = None) -> LearningPackage:
    """
    Build a small Learning Package through the content APIs, to back up.

    It's put together to have one of each situation that a backup has to carry:

    * "plain": a Component that's published, with no changes since.
    * "edited": published, and then edited. The draft dropped one of the two
      static files that the published version has.
    * "unpublished": a Component that has never been published.
    * "deleted": published, and then deleted in the draft.
    * "child-only": a Component that can't stand alone.
    * "unit-1": a Unit whose draft has a child that its published version lacks.
    * "unit-2": a Unit that can't stand alone.
    * "subsection-1" and "section-1", to make a full tree.
    * Two Collections, one of them empty.

    Every version of every entity here is either its draft or its published
    version, because those are the only versions that our backup writes.
    """
    created = datetime(2026, 1, 15, 9, 30, tzinfo=timezone.utc)
    learning_package = publishing_api.create_learning_package(
        package_ref, "Sample Library", description="Built by the tests.", created=created,
    )
    lp_id = learning_package.id

    def media_ids(type_name: str, files: dict[str, str | bytes | None]) -> dict:
        """Turn {path: contents} into {path: Media id}, the way that Studio saves them."""
        ids: dict = {}
        for path, contents in files.items():
            if contents is None:
                ids[path] = None  # i.e. take this file out of the next version
            elif path == "block.xml":
                assert isinstance(contents, str)
                media_type = media_api.get_or_create_media_type(f"application/vnd.openedx.xblock.v1.{type_name}+xml")
                ids[path] = media_api.get_or_create_text_media(lp_id, media_type.id, text=contents, created=created).id
            else:
                mime_type = "image/png" if path.endswith(".png") else "text/plain"
                media_type = media_api.get_or_create_media_type(mime_type)
                data = contents.encode("utf-8") if isinstance(contents, str) else contents
                ids[path] = media_api.get_or_create_file_media(lp_id, media_type.id, data=data, created=created).id
        return ids

    def add_component(code: str, type_name: str, files: dict, minutes_later: int, **kwargs) -> Component:
        component = components_api.create_component(
            lp_id,
            component_type=components_api.get_or_create_component_type("xblock.v1", type_name),
            component_code=code,
            # Give each entity a creation time of its own, so that we'd notice
            # if a restore gave one entity's time to another.
            created=created + timedelta(minutes=minutes_later),
            created_by=user_id,
            **kwargs,
        )
        components_api.create_next_component_version(
            component.id,
            title=f"{code.title()} Component",
            media_to_replace=media_ids(type_name, files),
            created=created,
            created_by=user_id,
        )
        return component

    def add_container(code: str, container_cls, children: list, minutes_later: int, **kwargs):
        container = containers_api.create_container(
            lp_id,
            code,
            created=created + timedelta(minutes=minutes_later),
            created_by=user_id,
            container_cls=container_cls,
            **kwargs,
        )
        containers_api.create_next_container_version(
            container, title=f"{code.title()} Container", entities=children, created=created, created_by=user_id,
        )
        return container

    # Everything that gets published...
    plain = add_component("plain", "html", {"block.xml": "<html>Plain</html>"}, 1)
    edited = add_component(
        "edited",
        "html",
        {
            "block.xml": "<html>Before the edit</html>",
            "static/kept.png": b"\x89PNG kept \xff\xfe",
            "static/removed.png": b"\x89PNG removed \xff\xfe",
            "static/notes.txt": "Olá, 世界\r\n",
        },
        2,
    )
    deleted = add_component("deleted", "html", {"block.xml": "<html>Deleted</html>"}, 3)
    child_only = add_component(
        "child-only", "problem", {"block.xml": "<problem>Child only</problem>"}, 4, can_stand_alone=False
    )
    unit_1 = add_container("unit-1", Unit, [plain, edited, deleted], 5)
    unit_2 = add_container("unit-2", Unit, [child_only], 6, can_stand_alone=False)
    subsection_1 = add_container("subsection-1", Subsection, [unit_1, unit_2], 7)
    add_container("section-1", Section, [subsection_1], 8)

    publishing_api.publish_all_drafts(lp_id, published_at=created + timedelta(hours=1), published_by=user_id)

    # ...and everything that's happened since.
    edited_at = created + timedelta(hours=2)
    components_api.create_next_component_version(
        edited.id,
        title="Edited Component (edited)",
        media_to_replace=media_ids("html", {"block.xml": "<html>After the edit</html>", "static/removed.png": None}),
        created=edited_at,
        created_by=user_id,
    )
    unpublished = add_component("unpublished", "problem", {"block.xml": "<problem>Unpublished</problem>"}, 9)
    publishing_api.soft_delete_draft(deleted.publishable_entity_id, deleted_by=user_id)
    containers_api.create_next_container_version(
        unit_1,
        title="Unit-1 Container (edited)",
        entities=[unpublished, plain, edited],
        created=edited_at,
        created_by=user_id,
    )

    for code, title, description, members in (
        ("favorites", "My Favorites", "The best ones.", [edited, unit_1]),
        ("empty", "Nothing Yet", "", []),
    ):
        collections_api.create_collection(
            lp_id, collection_code=code, title=title, created_by=user_id, description=description
        )
        if members:
            collections_api.add_to_collection(
                lp_id,
                collection_code=code,
                entities_qset=publishing_api.get_publishable_entities(lp_id).filter(
                    id__in=[member.publishable_entity_id for member in members]
                ),
                created_by=user_id,
            )

    return learning_package
