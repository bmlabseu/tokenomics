"""Django admin for accounts.

The only way to operate on a customer today besides a shell -- there is no
settings UI yet, so this is where a support engineer looks up a membership or
revokes a stray API key.
"""

from __future__ import annotations

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin

from accounts.invites import Invitation
from accounts.models import Membership, ReadApiKey, TenantDomain, User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    # DjangoUserAdmin assumes a `username` field throughout; every fieldset and
    # list view here is overridden because AGen's User has none.
    ordering = ["email"]
    list_display = ["email", "display_name", "is_staff", "is_active", "date_joined"]
    list_filter = ["is_staff", "is_active"]
    search_fields = ["email", "display_name"]
    readonly_fields = ["date_joined", "last_login", "email_verified_at"]
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Profile", {"fields": ("display_name", "email_verified_at")}),
        (
            "Permissions",
            {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")},
        ),
        ("Dates", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("email", "password1", "password2")}),)


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    list_display = ["user", "tenant", "role", "team", "source", "created_at"]
    list_filter = ["role", "source"]
    search_fields = ["user__email", "tenant__slug"]
    autocomplete_fields = ["user", "tenant", "team"]


@admin.register(TenantDomain)
class TenantDomainAdmin(admin.ModelAdmin):
    list_display = ["domain", "tenant", "is_verified", "created_at"]
    search_fields = ["domain", "tenant__slug"]
    readonly_fields = ["verification_token"]


@admin.register(ReadApiKey)
class ReadApiKeyAdmin(admin.ModelAdmin):
    list_display = ["label", "tenant", "prefix", "is_active", "last_used_at", "created_at"]
    list_filter = ["tenant"]
    readonly_fields = ["prefix", "key_hash", "created_at", "last_used_at"]


@admin.register(Invitation)
class InvitationAdmin(admin.ModelAdmin):
    list_display = ["email", "tenant", "role", "is_pending", "expires_at", "created_at"]
    list_filter = ["role", "tenant"]
    search_fields = ["email", "tenant__slug"]
    readonly_fields = ["token_hash", "created_at"]
