"""
This module defines the schema that we use when restoring a Learning Package.

The pydantic models defined in this module are all InputData: they describe what
we are willing to read from an archive. They are permissive, with many optional
fields.

When the backup side of this applet moves to pydantic as well, it will get
OutputData models of its own. Those will be stricter, since they're meant for
internal use when generating exports. The two sets are intentionally kept
separate and must not inherit from each other: what we write will change over
time, but everything we have ever written has to stay readable.

Nothing here knows how an archive is laid out, or that it's made of TOML files.
That's the job of ``payload.py``, which assembles the data that these models
validate.
"""
from __future__ import annotations

import re
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)

# Refs are arbitrary identifiers that we do almost no validation of, and are
# mainly there to assure uniqueness within some namespace. The length limit is
# what the database will hold (see openedx_django_lib.fields.ref_field).
REF_CONSTRAINTS = StringConstraints(
    strict=True,
    strip_whitespace=True,
    min_length=1,
    max_length=500,
)

# This is for things like the collection_code, library_code, etc.
CODE_CONSTRAINTS = StringConstraints(
    strict=True,
    strip_whitespace=True,
    max_length=255,
    # Note that we can't use \Z to indicate the end of line in our regex because
    # that's not supported syntax in JavaScript, and pydantic will raise an
    # error when trying to generate a JSON Schema. However, the combination of $
    # and strip_whitespace=True means that we're sure that we won't allow any
    # trailing newlines.
    pattern=r"^[a-zA-Z0-9_.-]+$",
)

# Some codes are allowed to use letters and digits from any language, not only
# the ASCII ones. This matches openedx_django_lib.fields.CODE_REGEX_UNICODE, and
# CODE_CONSTRAINTS above matches CODE_REGEX_ASCII. They're spelled out here
# rather than imported for the reason given in the comment above.
UNICODE_CODE_PATTERN = r"^[\w.-]+$"
UNICODE_CODE_CONSTRAINTS = StringConstraints(
    strict=True,
    strip_whitespace=True,
    max_length=255,
    pattern=UNICODE_CODE_PATTERN,
)

# The path that a piece of media has within a Component version, like
# "block.xml" or "static/figure1.png". It's a relative path that uses forward
# slashes, so it can't start with a slash or have a backslash anywhere in it.
MEDIA_PATH_CONSTRAINTS = StringConstraints(
    strict=True,
    strip_whitespace=True,
    min_length=1,
    max_length=500,
    pattern=r"^[^/\\][^\\]*$",
)

# Titles can be blank, but the database will only hold so much.
TITLE_MAX_LENGTH = 500


class InputData(BaseModel):
    """
    Base class for all inputs, here to set config defaults.

    InputData classes are frozen, i.e. they should only be initialized once from
    the unvalidated input. Allowing gradual mutations makes things much harder
    to debug.

    InputData clases are also set to allow parameters that they don't recognize
    (extra="allow") for the sake of forwards compatibility. As any given file
    format gets iterated on, it will get new attributes. Older installs of the
    platform should ignore these new attributes and just load the things that we
    know how to handle. The reason we don't set this to "ignore" is because
    unrecognized fields could be simple typos of known fields, so we still want
    to capture that information so we can potentially display warnings about it.
    """
    model_config = ConfigDict(frozen=True, extra="allow")


class CompletePackageInputData(InputData):
    """
    The contents of the entire Learning Package.

    This is the whole of what an archive tells us, and so it's the model to
    generate a JSON Schema from. Note that ``validation.py`` validates each part
    on its own (``meta``, ``learning_package``, each entity and each collection)
    and only puts them together into one of these once all of them are valid.
    That way, one broken entity doesn't stop us from reporting what's wrong with
    the others.
    """
    meta: MetaInputData
    learning_package: LearningPackageInputData

    # These are lists rather than dicts keyed by their "key" field, and that is
    # deliberate: a dict can only hold one entry per key, so a duplicated key
    # would silently overwrite its predecessor during extraction and there would
    # be nothing left for validation to complain about. Keeping them as lists is
    # what lets the duplicate checks in validation.py exist at all.
    entities: list[EntityInputData]

    collections: list[CollectionInputData]


class MetaInputData(InputData):
    """
    Input Package Metadata.

    This is data about the backup file itself, as opposed to the Learning
    Package that it contains: who created this backup, when was it created, etc.
    On the input side, the fields here are only here so that we can give useful
    preview information when the user is uploading this to a new instance. None
    of these values are necessary for creating a new Learning Package—in fact,
    none of these can even be trusted, since a malicious actor could manipulate
    them to say whatever they wanted. It's just meant as a sanity check to help
    assure the user that they're restoring the correct package archive.

    The only truly critical field is ``format_version``, since it says how to
    read everything else.
    """

    # This is a number rather than a string so that there's room for a
    # backwards-compatible "1.1". We don't check here that it's a version we
    # can read. Whoever read the archive has already had to decide that (see
    # PayloadExtractor), and it is a fact about them, not about this data.
    format_version: StrictInt | StrictFloat

    created_by: StrictStr | None = None

    # We don't check that this looks like an email address. Nothing depends on
    # it, and the stricter email validators turn away addresses like
    # "admin@localhost" and "staff@studio.local", which are common on test and
    # intranet instances. Refusing to restore a backup because of who made it
    # would be far worse than displaying an odd-looking address.
    created_by_email: StrictStr | None = None

    created_at: AwareDatetime | None = None
    origin_server: StrictStr | None = None

    # The source file this was read from. See the note on
    # CollectionInputData.src_path -- this is for error messages only.
    src_path: str | None = None

    @field_validator("created_by", "created_by_email", "origin_server", mode="before")
    @classmethod
    def blank_means_absent(cls, value):
        """
        Treat a blank string in [meta] as "not supplied".

        The backup side writes these fields unconditionally, so an archive made
        by a user with no email address on file carries
        ``created_by_email = ""``. Since none of this metadata is required (or
        even trustworthy), we'd rather record that we don't know who made the
        archive than carry an empty string around.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value


class LearningPackageInputData(InputData):
    """
    High level data for a Learning Package itself (not its contents).
    """

    title: StrictStr = Field(min_length=1, max_length=TITLE_MAX_LENGTH, default="Untitled Library")
    key: Annotated[
        str,
        REF_CONSTRAINTS,
        Field(
            description=(
                "This is often a LibraryLocatorV2-formatted string, but can be "
                "any arbitrary string at the moment. It must be unique within a"
                " given server instance."
            ),
            examples=[
                "lib:OrgName:LibraryName",
                "lib:Axim:IntroPhysics",
                "lp-restore:Axim:IntroPhysics:1775752130941",
            ],
        ),
    ]
    description: StrictStr | None = Field(default="", max_length=10_000)
    created: AwareDatetime | None = None
    updated: AwareDatetime | None = None

    # The source file this was read from. See the note on
    # CollectionInputData.src_path -- this is for error messages only.
    src_path: str | None = None


class DraftInputData(InputData):
    version_num: Annotated[int, Field(gt=0)] | None = None


class PublishedInputData(InputData):
    version_num: Annotated[int, Field(gt=0)] | None = None


class EntityInputData(InputData):
    """A PublishableEntity: either a Component or a Container."""

    key: Annotated[str, REF_CONSTRAINTS]

    can_stand_alone: bool = True

    created: AwareDatetime

    # Weird edge case: If you create something, never publish it, and then do a
    # "reset to published state", the resulting export in Ulmo would omit the
    # [entity.draft] section entirely, rather than it being an empty dictionary.
    draft: DraftInputData = DraftInputData(version_num=None)
    published: PublishedInputData = PublishedInputData(version_num=None)

    versions: list[VersionInputData] = []

    # Set if this entity is a Component.
    component: ComponentInputData | None = None

    # Set if this entity is a Container. This is a dict with one entry. Its key
    # is the type of Container, e.g. "unit", and its value holds whatever is
    # particular to that type of Container, which is nothing at all for the
    # types we have today. So a Unit is declared as ``{"unit": {}}``.
    #
    # We don't check here that it's a type of Container we know how to create.
    # Which types those are depends on what's installed, and validation.py is
    # the one that asks.
    container: dict[str, dict] | None = None

    # The source file this Entity was defined in. See the note on
    # CollectionInputData.src_path -- this is for error messages only.
    src_path: str | None = None

    @field_validator("container", mode="after")
    @classmethod
    def exactly_one_container_type(cls, container: dict[str, dict] | None):
        """
        Raise a ValueError unless a Container declares exactly one type.
        """
        if container is not None and len(container) != 1:
            declared = ", ".join(sorted(container)) or "none"
            raise ValueError(
                f"A container must declare exactly one container type (found: {declared})"
            )
        return container

    @model_validator(mode="after")
    def component_or_container(self):
        """
        Raise a ValueError unless this is one kind of entity, and a valid one.
        """
        if self.component is not None and self.container is not None:
            raise ValueError("An entity cannot be both a component and a container")
        if self.component is None and self.container is None:
            raise ValueError("An entity must be either a component or a container")

        # The two checks below are here because of how entity refs are assigned
        # at the moment. We don't get to choose the entity ref of a Component or
        # a Container when we create one. It is derived from the other things
        # that identify it. So a key that doesn't match what would be derived is
        # one that we couldn't give to the entity, and everything in the archive
        # that refers to the entity by that key would be left pointing at
        # nothing.

        # A Component's entity ref is made from its type and its code.
        if self.component is not None:
            derived_key = ":".join(
                [self.component.namespace, self.component.type_name, self.component.component_code]
            )
            if self.key != derived_key:
                raise ValueError(
                    f'The key of a component must match its type and code ("{derived_key}"), '
                    f'but this one is "{self.key}"'
                )

        # A Container's entity ref is its code, and a code is pickier about what
        # it's made of than a ref is.
        if self.container is not None:
            if len(self.key) > 255 or not re.fullmatch(UNICODE_CODE_PATTERN, self.key):
                raise ValueError(
                    f'The key of a container must be made up of letters, digits, "_", "." and "-" '
                    f'(at most 255 of them), but this one is "{self.key}"'
                )
        return self

    @property
    def container_type_code(self) -> str | None:
        """
        The type of Container this is, e.g. "unit", or None if it isn't one.
        """
        if self.container is None:
            return None
        return next(iter(self.container))


class ComponentInputData(InputData):
    """
    What makes an entity a Component: the type of Component, and its code.

    For instance, an XBlock problem has the namespace "xblock.v1" and the type
    name "problem".
    """

    namespace: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=100)]
    type_name: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, max_length=100)]
    component_code: Annotated[str, UNICODE_CODE_CONSTRAINTS]


class VersionInputData(InputData):
    version_num: Annotated[int, Field(gt=0)]
    title: str = Field(max_length=TITLE_MAX_LENGTH)
    component: ComponentVersionInputData | None = None
    container: ContainerVersionInputData | None = None


class ComponentVersionInputData(InputData):
    """
    What's particular to a version of a Component: its media.

    ``media`` maps the path that a piece of media has within the Component
    version, e.g. "block.xml" or "static/figure1.png", to where its contents
    are.
    """

    media: dict[Annotated[str, MEDIA_PATH_CONSTRAINTS], TextMediaInputData | FileMediaInputData] = {}


class TextMediaInputData(InputData):
    """
    Media whose contents are text, and are right here.

    Unlike the other input models, this one and FileMediaInputData refuse fields
    that they don't recognize. The name of their one field is all that tells
    them apart, so we can't let either of them match the other's data.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class FileMediaInputData(InputData):
    """
    Media whose contents are in a file in the archive.

    The file isn't read until the Component version is loaded, which keeps large
    files out of memory until we need them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The path of the file, relative to the root of the archive.
    file: Annotated[str, Field(min_length=1)]


class ContainerVersionInputData(InputData):
    children: list[Annotated[str, REF_CONSTRAINTS]]


class CollectionInputData(InputData):
    """A named grouping of PublishableEntities within a Learning Package."""

    title: StrictStr = Field(min_length=1, max_length=TITLE_MAX_LENGTH)
    key: Annotated[
        str,
        CODE_CONSTRAINTS,
        Field(
            description=(
                "A unique slug-like code field. Must be unique within a given Learning Package."
            ),
            examples=[
                "difficult-problems",
                "practice-exams",
            ],
        ),
    ]
    description: StrictStr | None = Field(default="", max_length=10_000)

    # It looks like we weren't actually serializing the modified date.
    created: AwareDatetime | None = None

    # The PublishableEntities that belong to this Collection.
    entities: list[Annotated[str, REF_CONSTRAINTS]] = []

    # This is the source file where this Collection was defined. This is only
    # for being able to create useful error messages. We should never be reading
    # from this file directly because the exact format of this file should be
    # free to change as needed. That's the responsibilty of the payload.py
    # module.
    src_path: str | None = None
