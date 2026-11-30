"""App config for the vendor-quota read surface. Core, not a plugin: the
attribution engine has to stay open and inspectable per CLAUDE.md's
open-core boundary, and this is a reading of the same measurement engine."""

from django.apps import AppConfig


class QuotaConfig(AppConfig):
    name = "quota"
