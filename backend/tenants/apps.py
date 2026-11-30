"""Tenant app config, and the signal that guarantees a policy exists."""

from __future__ import annotations

from django.apps import AppConfig


class TenantsConfig(AppConfig):
    name = "tenants"

    def ready(self) -> None:
        from tenants import signals  # noqa: F401  -- import registers the receiver
