"""Teaches drf-spectacular about our custom authentication classes.

Without these it cannot describe the two API-key schemes and emits a warning per
view that uses one, which drowns the warnings that actually matter.
"""

from __future__ import annotations

from drf_spectacular.extensions import OpenApiAuthenticationExtension


class ReadApiKeyScheme(OpenApiAuthenticationExtension):
    target_class = "accounts.authentication.ReadApiKeyAuthentication"
    name = "readApiKey"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "description": (
                "Read-only key, prefix `al_read_`. Separate namespace from ingest "
                "keys so a leaked dashboard credential cannot forge telemetry."
            ),
        }


class IngestKeyScheme(OpenApiAuthenticationExtension):
    target_class = "ingest.views.IngestKeyAuthentication"
    name = "ingestKey"

    def get_security_definition(self, auto_schema):
        return {
            "type": "http",
            "scheme": "bearer",
            "description": (
                "Append-only key, prefix `al_ingest_`. Lives on every developer "
                "machine in the organisation, so it grants no read access."
            ),
        }
