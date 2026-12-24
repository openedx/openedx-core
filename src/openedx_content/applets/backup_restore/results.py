"""
The values we hand back after loading a Learning Package from an archive.

These live in their own module (rather than next to either the reading or the
writing code) because both the archive format and the database models change
independently of the summary we report to callers.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..publishing.models import LearningPackage


@dataclass(frozen=True, kw_only=True, slots=True)
class ArchiveInfo:
    """
    What an archive says about itself.

    None of this can be trusted, because whoever made the archive could have
    written anything they liked here. It's meant to be shown to the person doing
    the restore, to help them confirm that they have the archive they think they
    have.
    """

    # The package_ref that the Learning Package had where it was backed up. This
    # is a suggestion at most. The package we created was given a different one,
    # unless the caller asked for this one by name.
    package_ref: str

    format_version: int | float
    created_at: datetime | None
    created_by: str | None
    created_by_email: str | None
    origin_server: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class LoadResult:
    """
    What we loaded, and where it came from.
    """

    # The Learning Package that everything was loaded into.
    learning_package: LearningPackage

    archive: ArchiveInfo

    num_components: int
    num_collections: int

    # How many Containers of each type were loaded, by the type's code, e.g.
    # {"section": 1, "subsection": 3, "unit": 12}. Types that there were none
    # of are left out.
    num_containers_by_type: dict[str, int]

    @property
    def num_containers(self) -> int:
        """
        How many Containers were loaded, of every type.
        """
        return sum(self.num_containers_by_type.values())
