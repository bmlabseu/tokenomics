"""App config for the FOCUS export. Core, not a plugin: the dataset is part of
the open product, so it is a plain AppConfig rather than a TokenomicsPluginConfig."""

from django.apps import AppConfig


class FocusConfig(AppConfig):
    name = "focus"
