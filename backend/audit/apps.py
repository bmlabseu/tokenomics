"""App config for the audit trail. Core, not a plugin: the append-only
substrate belongs in the open build so it is auditable too -- the cloud
overlay adds export, retention and richer presentation on top of it."""

from django.apps import AppConfig


class AuditConfig(AppConfig):
    name = "audit"
