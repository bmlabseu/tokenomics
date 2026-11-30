"""Django admin for tenants.

Covers the models an operator actually needs to touch before self-serve is the
only path in: the tenant, its policy, its keys, its structure. Encrypted
credential fields on AnthropicConnection are intentionally not registered here
-- there is nothing an admin view could safely show for a BinaryField holding
ciphertext, and listing it invites someone to try.
"""

from __future__ import annotations

from django.contrib import admin

from tenants.models import DataPolicy, Developer, DeveloperIdentity, IngestKey, Team, Tenant


class DataPolicyInline(admin.StackedInline):
    model = DataPolicy
    can_delete = False


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ["slug", "name", "shape", "created_at"]
    list_filter = ["shape"]
    search_fields = ["slug", "name"]
    inlines = [DataPolicyInline]


@admin.register(IngestKey)
class IngestKeyAdmin(admin.ModelAdmin):
    list_display = ["label", "tenant", "prefix", "created_at", "revoked_at", "last_seen_at"]
    list_filter = ["tenant"]
    search_fields = ["label", "tenant__slug", "prefix"]
    readonly_fields = ["prefix", "key_hash", "created_at", "last_seen_at"]


@admin.register(Team)
class TeamAdmin(admin.ModelAdmin):
    list_display = ["name", "tenant", "external_id", "cost_center"]
    list_filter = ["tenant"]
    search_fields = ["name", "external_id", "tenant__slug"]


class DeveloperIdentityInline(admin.TabularInline):
    model = DeveloperIdentity
    extra = 0


@admin.register(Developer)
class DeveloperAdmin(admin.ModelAdmin):
    list_display = [
        "display_name",
        "tenant",
        "team",
        "billing_mode",
        "billing_plan",
        "excluded_from_reporting",
    ]
    list_filter = ["tenant", "billing_mode", "excluded_from_reporting"]
    search_fields = ["display_name", "tenant__slug"]
    inlines = [DeveloperIdentityInline]
