"""Feature flags. Core declares every flag with a default; plugins install
handlers that answer per tenant.

SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import logging
from typing import Protocol

from django.conf import settings

logger = logging.getLogger(__name__)


class FeatureHandler(Protocol):
    def has(self, name: str, tenant) -> bool | None:
        """Return None to defer to the next handler."""
        ...


_handlers: list[FeatureHandler] = []


def add_handler(handler: FeatureHandler) -> None:
    _handlers.insert(0, handler)


def reset_handlers() -> None:
    """Test helper."""
    _handlers.clear()


def has(name: str, tenant=None) -> bool:
    defaults = getattr(settings, "TOKENOMICS_FEATURES", {})

    # A typo in a template degrades to "off" rather than white-screening a page.
    if name not in defaults:
        logger.warning("Unknown feature flag %r", name)
        return False

    for handler in _handlers:
        try:
            answer = handler.has(name, tenant)
        except Exception:
            # A billing lookup failing must not take the product down.
            logger.exception("Feature handler failed for %r", name)
            continue
        if answer is not None:
            return answer

    return bool(defaults[name])


def all_for(tenant=None) -> dict[str, bool]:
    """Every flag resolved for one tenant, for /api/v1/me."""
    return {name: has(name, tenant) for name in getattr(settings, "TOKENOMICS_FEATURES", {})}


def plugin_declared() -> list[str]:
    """Every flag name at least one installed plugin's `TokenomicsPluginConfig`
    declares via `provides_features`, regardless of whether any tenant is
    entitled to it.

    Nothing read `provides_features` before this -- a plugin could declare
    "I implement SSO" and the declaration went nowhere. This is what lets
    `/api/v1/me` (and `FeatureGate` on top of it) tell "off, not entitled"
    (an upgrade this deployment could actually sell) from "off, no plugin
    installed provides this at all" (an upgrade affordance for a feature
    this deployment can never turn on would be actively misleading).
    """
    from plugins import iter_plugin_configs

    declared: set[str] = set()
    for config in iter_plugin_configs():
        declared.update(getattr(config, "provides_features", None) or [])
    return sorted(declared)
