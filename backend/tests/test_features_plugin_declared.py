"""`features.plugin_declared()` and its wiring into `/api/v1/me`.

The claim: a plugin's `provides_features` -- read by nothing before this --
now tells the SPA "this deployment has a plugin that could grant flag X",
independent of whether any tenant is actually entitled to it.
"""

from __future__ import annotations

import features
import pytest

from accounts.models import Role

pytestmark = pytest.mark.django_db


class _FakePluginConfig:
    """A stand-in for `TokenomicsPluginConfig` -- carries the two attributes
    `config/urls.py` also reads when it (re-)imports at request time, so a
    fake with only `provides_features` set does not crash URL resolution."""

    def __init__(self, provides):
        self.provides_features = provides
        self.urlconf = None
        self.base_url = None


def test_plugin_declared_collects_every_installed_plugins_flags(monkeypatch):
    monkeypatch.setattr(
        "plugins.iter_plugin_configs",
        lambda: [
            _FakePluginConfig(["organizations:sso"]),
            _FakePluginConfig(["organizations:scim"]),
        ],
    )
    assert features.plugin_declared() == ["organizations:scim", "organizations:sso"]


def test_plugin_declared_is_empty_with_no_plugins_installed(monkeypatch):
    monkeypatch.setattr("plugins.iter_plugin_configs", lambda: [])
    assert features.plugin_declared() == []


def test_plugin_declared_dedupes_across_plugins(monkeypatch):
    monkeypatch.setattr(
        "plugins.iter_plugin_configs",
        lambda: [
            _FakePluginConfig(["organizations:sso"]),
            _FakePluginConfig(["organizations:sso"]),
        ],
    )
    assert features.plugin_declared() == ["organizations:sso"]


def test_plugin_declared_tolerates_a_config_with_no_provides_features(monkeypatch):
    class _Bare:
        pass

    monkeypatch.setattr("plugins.iter_plugin_configs", lambda: [_Bare()])
    assert features.plugin_declared() == []


def test_me_exposes_plugin_features(client, make_user, make_member, tenant_a, monkeypatch):
    monkeypatch.setattr(
        "plugins.iter_plugin_configs", lambda: [_FakePluginConfig(["organizations:sso"])]
    )
    user = make_user("owner@acme.example")
    make_member(user, tenant_a, Role.OWNER)
    client.force_login(user)

    body = client.get("/api/v1/me").json()
    assert body["plugin_features"] == ["organizations:sso"]
    # A flag no tenant is entitled to still reads False in `features` --
    # `plugin_features` is a separate axis, never a backdoor grant.
    assert body["features"]["organizations:sso"] is False
