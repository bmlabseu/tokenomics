"""Plugin contract. Apache-2.0, not AGPL — see LICENSING.md.

SPDX-License-Identifier: Apache-2.0

A plugin is a Django app declaring an `tokenomics.plugin` entry point:

    [project.entry-points."tokenomics.plugin"]
    sso = "tokenomics_cloud.sso"
"""

from __future__ import annotations

from django.apps import AppConfig

CONTRACT_VERSION = "1.0"


class TokenomicsPluginConfig(AppConfig):
    tokenomics_name: str = ""
    tokenomics_version: str = "0.0.0"

    # A plugin declaring a newer core is refused at startup rather than failing
    # later somewhere unrelated.
    min_core_version: str | None = None

    # Mounted at /api/v1/x/<base_url>/ so a plugin can never shadow a core route.
    base_url: str | None = None
    urlconf: str | None = None

    # Flags this plugin implements. Core renders an upgrade affordance for any
    # declared-but-off flag, so the open build can advertise commercial features
    # instead of hiding them.
    provides_features: list[str] = []


def iter_plugin_configs():
    from django.apps import apps

    for config in apps.get_app_configs():
        if isinstance(config, TokenomicsPluginConfig):
            yield config


def discover_plugin_modules(exclude: set[str] | None = None) -> list[str]:
    """Module paths of installed plugin distributions. Runs before Django is set up."""
    from importlib import metadata

    exclude = exclude or set()
    modules: list[str] = []

    for entry_point in metadata.entry_points(group="tokenomics.plugin"):
        module = entry_point.value.split(":")[0]
        if module in exclude or module in modules:
            continue
        modules.append(module)

    return modules
