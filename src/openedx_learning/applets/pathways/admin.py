"""
Django Admin pages for Pathways models.

These pages are read-oriented on purpose. Pathway content is versioned, and versions are immutable, so editing rows in
place here would corrupt the record of what the definition was at a given moment. Create new versions through
``openedx_learning.api`` instead.
"""

from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from openedx_django_lib.admin_utils import ReadOnlyModelAdmin

from .models import FulfillmentOption, Pathway, PathwayItem, PathwayItemVersion, PathwayVersion, PathwayVersionRow

__all__ = [
    "PathwayAdmin",
    "PathwayItemAdmin",
    "PathwayItemVersionAdmin",
    "PathwayVersionAdmin",
]


class PathwayAdmin(ReadOnlyModelAdmin):
    """
    The Pathway model admin.
    """

    list_display = ["catalog_pathway", "publishable_entity__learning_package", "created"]
    list_filter = ["catalog_pathway__category"]
    list_select_related = ["catalog_pathway__org", "publishable_entity__learning_package"]
    search_fields = ["catalog_pathway__title", "catalog_pathway__pathway_code"]


admin.site.register(Pathway, PathwayAdmin)


class PathwayVersionRowInline(admin.TabularInline):
    """The ordered list of Items in a Pathway version."""

    model = PathwayVersionRow
    fields = ["order_num", "pathway_item"]
    readonly_fields = ["order_num", "pathway_item"]
    can_delete = False
    extra = 0

    def has_add_permission(self, request, obj=None) -> bool:
        return False


class PathwayVersionAdmin(ReadOnlyModelAdmin):
    """
    The PathwayVersion model admin.
    """

    list_display = ["__str__", "pathway", "item_count"]
    list_filter = ["pathway__catalog_pathway__category"]
    list_select_related = ["pathway__catalog_pathway__org", "publishable_entity_version__entity"]
    inlines = [PathwayVersionRowInline]

    @admin.display(description=_("Items"))
    def item_count(self, obj: PathwayVersion) -> int:
        """How many Items this version of the Pathway holds"""
        return obj.item_rows.count()  # type: ignore


admin.site.register(PathwayVersion, PathwayVersionAdmin)


class PathwayItemAdmin(ReadOnlyModelAdmin):
    """
    The PathwayItem model admin.
    """

    list_display = ["item_code", "pathway", "created"]
    list_filter = ["pathway__catalog_pathway__category"]
    list_select_related = ["pathway__catalog_pathway__org", "publishable_entity"]
    search_fields = ["item_code", "pathway__catalog_pathway__title", "pathway__catalog_pathway__pathway_code"]


admin.site.register(PathwayItem, PathwayItemAdmin)


class FulfillmentOptionInline(admin.TabularInline):
    """
    The options that fulfill a version of a Pathway Item, of every type, in priority order.
    """

    model = FulfillmentOption
    fields = ["order_num", "fulfillment_type_code", "requirement"]
    readonly_fields = ["order_num", "fulfillment_type_code", "requirement"]
    can_delete = False
    extra = 0

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*FulfillmentOption.select_related_paths())

    @admin.display(description=_("Requirement"))
    def requirement(self, obj: FulfillmentOption) -> str:
        """What the option requires, as its concrete type describes it"""
        concrete = obj.get_concrete_option()
        if concrete is obj:
            return str(_("(type not installed)"))
        return str(concrete)


class PathwayItemVersionAdmin(ReadOnlyModelAdmin):
    """
    The PathwayItemVersion model admin.
    """

    list_display = ["__str__", "pathway_item", "fulfillment_option_count"]
    inlines = [FulfillmentOptionInline]

    @admin.display(description=_("Fulfillment options"))
    def fulfillment_option_count(self, obj: PathwayItemVersion) -> int:
        """How many options can fulfill this version of the Item"""
        return obj.fulfillment_options.count()  # type: ignore


admin.site.register(PathwayItemVersion, PathwayItemVersionAdmin)
