"""
Tests for the ASSET_SETTINGS_CHANGED signal.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet

from openedx_content import api
from openedx_content.applets.assets import api as assets_api
from openedx_content.applets.assets.signals import ASSET_SETTINGS_CHANGED, AssetSettingsChangeData, AssetSettingsData
from openedx_content.models_api import Asset, LearningPackage
from tests.utils import abort_transaction, capture_events

pytestmark = pytest.mark.django_db(transaction=True)
now = datetime.now(tz=UTC)

PUBLIC = api.AssetPermissions.PUBLIC
ENROLLED = api.AssetPermissions.ENROLLED
STAFF = api.AssetPermissions.STAFF

DEFAULTS = AssetSettingsData(permissions="public", allow_scripts=False, legacy_flat_path=None)


@pytest.fixture(name="lp")
def _lp() -> LearningPackage:
    return api.create_learning_package(package_ref="lp1", title="Test LP 📦")


@pytest.fixture(name="asset")
def _asset(lp: LearningPackage) -> Asset:
    """An asset with one version and the default settings"""
    asset, _version = api.create_asset_and_version(lp.id, path="page.html", media=b"v1", created=now)
    return asset


# Changing settings


@pytest.mark.parametrize(
    "changes, expected_new",
    [
        ({"permissions": STAFF}, AssetSettingsData("staff", False, None)),
        ({"allow_scripts": True}, AssetSettingsData("public", True, None)),
        ({"legacy_flat_path": "page.html"}, AssetSettingsData("public", False, "page.html")),
        # Changing several settings at once emits only one event:
        (
            {"permissions": ENROLLED, "allow_scripts": True, "legacy_flat_path": "page.html"},
            AssetSettingsData("enrolled", True, "page.html"),
        ),
    ],
)
def test_update_asset(
    lp: LearningPackage, asset: Asset, admin_user, changes: dict[str, Any], expected_new: AssetSettingsData
) -> None:
    """Changing an asset's settings emits one event with the old and new settings."""
    with capture_events(expected_count=1) as captured:
        api.update_asset(asset, **changes, updated_by=admin_user.id)

    event = captured[0]
    assert event.signal is ASSET_SETTINGS_CHANGED
    assert event.kwargs["learning_package"].id == lp.id
    assert event.kwargs["learning_package"].title == "Test LP 📦"
    assert event.kwargs["changed_by"].user_id == admin_user.id
    assert event.kwargs["change"] == AssetSettingsChangeData(
        asset_id=asset.id, path="page.html", old=DEFAULTS, new=expected_new
    )
    asset.refresh_from_db()
    assert asset.permissions == expected_new.permissions
    assert asset.allow_scripts == expected_new.allow_scripts
    assert asset.legacy_flat_path == expected_new.legacy_flat_path


def test_permissions_are_plain_strings(asset: Asset) -> None:
    """The event data has plain strings, even though callers pass in enum members."""
    with capture_events(expected_count=1) as captured:
        api.update_asset(asset, permissions=STAFF)
    assert type(captured[0].kwargs["change"].new.permissions) is str  # pylint: disable=unidiomatic-typecheck


def test_update_asset_without_user(asset: Asset) -> None:
    """``updated_by`` is optional"""
    with capture_events(expected_count=1) as captured:
        api.update_asset(asset.id, permissions=STAFF)
    assert captured[0].kwargs["changed_by"].user_id is None


def test_update_asset_no_change(asset: Asset) -> None:
    """No event is emitted if the settings already have the requested values."""
    api.update_asset(asset, legacy_flat_path="page.html")
    with capture_events(expected_count=0):
        api.update_asset(asset)
        api.update_asset(asset, permissions=PUBLIC, allow_scripts=False, legacy_flat_path="page.html")


def test_update_asset_failure(lp: LearningPackage, asset: Asset) -> None:
    """No event is emitted if the update fails, and nothing is changed."""
    api.create_asset(lp.id, "other.html", now, None, legacy_flat_path="taken.html")
    with capture_events(expected_count=0):
        with pytest.raises(api.LegacyFlatPathAlreadyExists):
            api.update_asset(asset, permissions=STAFF, legacy_flat_path="taken.html")
        with pytest.raises(ValidationError):
            api.update_asset(asset, permissions="invalid", allow_scripts=True)  # type: ignore[arg-type]
    for _ in range(2):
        assert asset.permissions == PUBLIC
        assert asset.allow_scripts is False
        assert asset.legacy_flat_path is None
        asset.refresh_from_db()


def test_update_asset_transaction(asset: Asset) -> None:
    """The event is only emitted once the transaction commits, and never if it's rolled back."""
    with capture_events(expected_count=0):
        with abort_transaction():
            api.update_asset(asset.id, permissions=STAFF)

    with capture_events(expected_count=1) as captured:
        with transaction.atomic():
            api.update_asset(asset.id, permissions=STAFF)
            assert not captured


# Stale instances and concurrent changes


def test_update_asset_stale_instance(asset: Asset) -> None:
    """The old settings come from the database, not from the (possibly stale) instance that was passed in."""
    stale = api.get_asset(asset.id)
    api.update_asset(asset, permissions=STAFF)
    assert stale.permissions == PUBLIC

    # This looks like a no-op according to the stale instance, but it's a real change:
    with capture_events(expected_count=1) as captured:
        api.update_asset(stale, permissions=PUBLIC)
    assert captured[0].kwargs["change"].old.permissions == "staff"
    assert captured[0].kwargs["change"].new.permissions == "public"
    asset.refresh_from_db()
    assert asset.permissions == PUBLIC


def test_update_asset_concurrent_change(asset: Asset) -> None:
    """If the settings change after we read them, the event still has the correct old settings."""
    original_update = QuerySet.update
    raced = False

    def racing_update(self, **kwargs):
        """Before our first update, pretend that another process changes the same asset."""
        nonlocal raced
        if not raced:
            raced = True
            original_update(Asset.objects.filter(pk=asset.id), permissions="enrolled", allow_scripts=True)
        return original_update(self, **kwargs)

    with capture_events(expected_count=1) as captured, patch.object(QuerySet, "update", racing_update):
        api.update_asset(asset, permissions=STAFF)

    assert captured[0].kwargs["change"].old == AssetSettingsData("enrolled", True, None)
    assert captured[0].kwargs["change"].new == AssetSettingsData("staff", True, None)
    asset.refresh_from_db()
    assert asset.permissions == STAFF
    assert asset.allow_scripts is True  # The other process's change was not lost


def test_update_asset_gives_up(asset: Asset) -> None:
    """We don't keep retrying forever"""
    with capture_events(expected_count=0), patch.object(QuerySet, "update", return_value=0) as mock_update:
        with pytest.raises(RuntimeError, match="Unable to update asset"):
            api.update_asset(asset, permissions=STAFF)
    assert mock_update.call_count == assets_api._MAX_UPDATE_ATTEMPTS  # pylint: disable=protected-access
    assert asset.permissions == PUBLIC


# Other changes to assets


def test_restore_asset(lp: LearningPackage, asset: Asset, admin_user) -> None:
    """Uploading a file over a deleted asset can change its settings, which emits an event."""
    api.update_asset(asset, permissions=STAFF, allow_scripts=True)
    api.soft_delete_draft(asset.id)

    with capture_events([ASSET_SETTINGS_CHANGED], expected_count=1) as captured:
        # Unless specified, this keeps the previous permissions but resets allow_scripts.
        api.create_asset_and_version(lp.id, path="page.html", media=b"v2", created_by=admin_user.id)
    assert captured[0].kwargs["changed_by"].user_id == admin_user.id
    assert captured[0].kwargs["change"] == AssetSettingsChangeData(
        asset_id=asset.id,
        path="page.html",
        old=AssetSettingsData("staff", True, None),
        new=AssetSettingsData("staff", False, None),
    )

    # Restoring it again doesn't change any settings:
    api.soft_delete_draft(asset.id)
    with capture_events([ASSET_SETTINGS_CHANGED], expected_count=0):
        api.create_asset_and_version(lp.id, path="page.html", media=b"v3")


def test_no_event_for_other_changes(lp: LearningPackage) -> None:
    """Creating, editing, publishing, and deleting assets are covered by other events."""
    with capture_events([ASSET_SETTINGS_CHANGED], expected_count=0):
        api.create_asset(lp.id, "placeholder.html", now, None, permissions=STAFF, allow_scripts=True)
        asset, _v1 = api.create_asset_and_version(
            lp.id, path="page.html", media=b"v1", permissions=STAFF, allow_scripts=True
        )
        api.create_next_asset_version(asset, media=b"v2", title="New title", created=now, created_by=None)
        api.publish_all_drafts(lp.id)
        api.soft_delete_draft(asset.id)


def test_public_api() -> None:
    """The event is available from the public API"""
    assert api.signals.ASSET_SETTINGS_CHANGED is ASSET_SETTINGS_CHANGED
