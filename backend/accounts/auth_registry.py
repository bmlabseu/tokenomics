"""Auth provider registry and home-realm discovery.

SPDX-License-Identifier: Apache-2.0

Core ships local and social login. Commercial plugins register organisation
identity providers into the same registry, so login has one code path.
"""

from __future__ import annotations

from typing import Protocol


class AuthProvider(Protocol):
    key: str
    label: str

    def start_url(self, tenant, next_url: str) -> str: ...


class ProviderManager:
    def __init__(self) -> None:
        self._providers: dict[str, type[AuthProvider]] = {}

    def register(self, provider: type[AuthProvider]) -> type[AuthProvider]:
        key = provider.key
        existing = self._providers.get(key)
        # Two plugins claiming one key would make login depend on import order.
        if existing is not None and existing is not provider:
            raise ValueError(f"Auth provider {key!r} already registered by {existing!r}")
        self._providers[key] = provider
        return provider

    def unregister(self, key: str) -> None:
        self._providers.pop(key, None)

    def get(self, key: str) -> type[AuthProvider] | None:
        return self._providers.get(key)

    def keys(self) -> list[str]:
        return sorted(self._providers)

    def __contains__(self, key: str) -> bool:
        return key in self._providers


manager = ProviderManager()
register = manager.register
unregister = manager.unregister
get = manager.get


def resolve_realm(email: str) -> dict:
    """How this email should authenticate. Drives the identifier-first login page."""
    from accounts.models import TenantDomain

    domain = email.rsplit("@", 1)[-1].strip().lower()

    # Unverified domains never route, or registering gmail.com would hijack
    # every Gmail user's login.
    record = (
        TenantDomain.objects.select_related("tenant")
        .filter(domain__iexact=domain, verified_at__isnull=False)
        .first()
    )

    if record is None:
        return {"method": "password", "tenant": None, "social": _social_keys()}

    tenant = record.tenant
    binding = get_sso_binding(tenant)

    if binding and binding.get("enabled"):
        return {
            "method": "sso",
            "tenant": tenant.slug,
            "provider": binding["provider"],
            "start_url": binding["start_url"],
            "password_allowed": not binding.get("required", False),
        }

    return {"method": "password", "tenant": tenant.slug, "social": _social_keys()}


def _social_keys() -> list[str]:
    from django.conf import settings

    return sorted(getattr(settings, "SOCIALACCOUNT_PROVIDERS", {}))


# Installed by the cloud SSO plugin. Absent in the open build, so resolve_realm
# always lands on password or social login.
_sso_binding_resolver = None


def set_sso_binding_resolver(resolver) -> None:
    global _sso_binding_resolver
    _sso_binding_resolver = resolver


def get_sso_binding(tenant) -> dict | None:
    if _sso_binding_resolver is None:
        return None
    return _sso_binding_resolver(tenant)
