"""
Helpers for the restore tests: building small archives, and comparing what ended
up in the database.
"""
from __future__ import annotations

from pathlib import Path

from openedx_content.applets.collections import api as collections_api
from openedx_content.applets.containers import api as containers_api
from openedx_content.applets.publishing import api as publishing_api
from openedx_content.models_api import ComponentVersionMedia, LearningPackage, PublishableEntityVersion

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
