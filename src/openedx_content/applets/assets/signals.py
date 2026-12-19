"""
Low-level events/signals emitted by openedx_content
"""

from attrs import define
from openedx_events.tooling import OpenEdxPublicSignal  # type: ignore[import-untyped]

from ..publishing.signals import LearningPackageEventData, UserAttributionEventData
from .models import Asset

# Public API available via openedx_content.api
__all__ = [
    # All event data structures should end with "...Data":
    "AssetSettingsData",
    "AssetSettingsChangeData",
    # All events:
    "ASSET_SETTINGS_CHANGED",
]


@define
class AssetSettingsData:
    """The unversioned settings of an ``Asset``, for event purposes"""

    permissions: str
    """One of the ``AssetPermissions`` values, e.g. ``"public"``"""
    allow_scripts: bool
    legacy_flat_path: str | None


@define
class AssetSettingsChangeData:
    """A change to the unversioned settings of an ``Asset``, for event purposes"""

    asset_id: Asset.ID
    """The asset's ID, which is the same as its ``PublishableEntity`` ID."""
    path: str
    """The asset's path (filename), e.g. ``"images/photo.png"``. This never changes."""
    old: AssetSettingsData
    """All of the settings before this change"""
    new: AssetSettingsData
    """All of the settings after this change. At least one is different from ``old``."""


ASSET_SETTINGS_CHANGED = OpenEdxPublicSignal(
    event_type="org.openedx.content.assets.asset_settings_changed.v1",
    data={
        "learning_package": LearningPackageEventData,
        "changed_by": UserAttributionEventData,
        "change": AssetSettingsChangeData,
    },
)
"""
One or more of an existing ``Asset``'s unversioned settings (``permissions``,
``allow_scripts``, or ``legacy_flat_path``) have been changed.

These settings apply to every version of the asset and take effect immediately,
without being published, so changes to them are not covered by
``ENTITIES_DRAFT_CHANGED`` or ``ENTITIES_PUBLISHED``. This event can be used to
audit them.

This is only emitted when a value has actually changed. That includes when
uploading a file restores a deleted asset and changes its settings.

⚠️ This is NOT emitted when an asset is created, whatever its initial settings
are. Creating the first version of an asset, creating subsequent versions
(including changes to the title), and deleting or restoring an asset all emit
``ENTITIES_DRAFT_CHANGED``. Handlers that need to know the initial settings
should listen for that event and then look up the asset.

``changed_by.user_id`` is ``None`` if the code that made the change didn't
specify a user.

💾 This event is only emitted after the enclosing database transaction has
been committed. If the transaction is rolled back, no event is emitted.

⏳ This event is emitted **synchronously**. Handlers that do anything possibly
slow should dispatch an asynchronous task for processing the event.
"""
