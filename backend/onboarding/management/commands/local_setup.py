"""Mint the local tenant and ingest key, and emit the Claude Code settings.

Backs `make claude`. Prints a settings fragment on stdout so the shell script
can merge it without this command ever touching the developer's real
~/.claude/settings.json -- writing to a live config is the caller's decision,
not a side effect of asking for a key.
"""

from __future__ import annotations

import hashlib
import json

from django.core.management.base import BaseCommand
from django.utils import timezone
from django.utils.text import slugify

from tenants.models import DataPolicy, IngestKey, Tenant

LABEL = "local-dev"


class Command(BaseCommand):
    help = "Create a local tenant and ingest key, and print Claude Code settings"

    def add_arguments(self, parser):
        parser.add_argument("--slug", default="local")
        parser.add_argument("--endpoint", default="http://localhost:8000")
        parser.add_argument(
            "--hook",
            default="",
            help="Absolute path to cc_context.py. Omitted means hooks are left out.",
        )
        parser.add_argument(
            "--existing-token",
            default="",
            help="Token already installed locally. Reused if it is still valid.",
        )
        parser.add_argument(
            "--rotate",
            action="store_true",
            help="Revoke the local key and issue a new one even if one works.",
        )

    def handle(self, *args, **options):
        slug = slugify(options["slug"])
        tenant, created = Tenant.objects.get_or_create(
            slug=slug, defaults={"name": slug.title(), "shape": Tenant.Shape.SOLO}
        )
        # update_or_create, not get_or_create: a post_save signal now guarantees
        # every tenant has a policy, so `defaults` would never be applied and a
        # local tenant would silently keep the team-only posture below.
        DataPolicy.objects.update_or_create(
            tenant=tenant,
            defaults={
                # A one-person local tenant would suppress every row under the
                # default k-anonymity floor, so the dashboard would look broken.
                "reporting_granularity": DataPolicy.Granularity.INDIVIDUAL,
                "min_group_size": 1,
            },
        )

        raw = "" if options["rotate"] else self._reuse(tenant, options["existing_token"])
        if raw:
            self.stderr.write("Reusing the ingest key already installed on this machine.")
        else:
            # Only the hash is stored, so a key that is not already on disk can
            # never be recovered -- replacing it is the only option.
            IngestKey.objects.filter(tenant=tenant, label=LABEL, revoked_at__isnull=True).update(
                revoked_at=timezone.now()
            )
            _, raw = IngestKey.issue(tenant, LABEL)
            self.stderr.write("Issued a new ingest key; any previous local key is revoked.")

        self.stdout.write(
            json.dumps(
                {
                    "tenant": tenant.slug,
                    "created": created,
                    "key": raw,
                    "settings": self._settings(
                        options["endpoint"],
                        raw,
                        options["hook"],
                        line_attribution=tenant.policy.collect_line_attribution,
                    ),
                },
                indent=2,
            )
        )

    @staticmethod
    def _reuse(tenant: Tenant, token: str) -> str:
        """Return the token if it is still an active key for this tenant."""
        if not token:
            return ""
        digest = hashlib.sha256(token.encode()).hexdigest()
        active = IngestKey.objects.filter(
            tenant=tenant, key_hash=digest, revoked_at__isnull=True
        ).exists()
        return token if active else ""

    @staticmethod
    def _settings(
        endpoint: str, key: str | None, hook: str, line_attribution: bool = False
    ) -> dict:
        env = {
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
            "OTEL_METRICS_EXPORTER": "otlp",
            "OTEL_LOGS_EXPORTER": "otlp",
            # Django cannot serve gRPC, and this is the transport the receiver
            # exposes at /v1/logs and /v1/metrics.
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
            # Short intervals locally: you want to see your own session appear
            # within seconds, not on the production 20s cadence.
            "OTEL_METRIC_EXPORT_INTERVAL": "5000",
            "OTEL_LOGS_EXPORT_INTERVAL": "3000",
            "OTEL_METRICS_INCLUDE_SESSION_ID": "true",
            "OTEL_METRICS_INCLUDE_VERSION": "true",
            "OTEL_METRICS_INCLUDE_ENTRYPOINT": "true",
            "TOKENOMICS_ENDPOINT": endpoint,
            "TOKENOMICS_HASH_PATHS": "0",
        }
        if key:
            env["OTEL_EXPORTER_OTLP_HEADERS"] = f"Authorization=Bearer {key}"
            env["TOKENOMICS_TOKEN"] = key

        # Only when the organisation's policy says so. The agent reports line
        # numbers, never content, and the server checks the policy again on
        # arrival -- this flag is what stops the work being done at all.
        if line_attribution:
            env["TOKENOMICS_LINE_ATTRIBUTION"] = "1"

        settings: dict = {"env": env}

        if hook:

            def entry(*extra: str) -> dict:
                return {
                    "type": "command",
                    "command": "python3",
                    "args": [hook, "--agent", "claude_code", *extra],
                    "timeout": 10,
                    "async": True,
                }

            # The matcher is the same on both halves on purpose. Bash is in it
            # because an agent that edits with `sed` or a heredoc changes the
            # worktree exactly like Edit does; leaving it out of the snapshot
            # half would let the next settle attribute a shell edit to whoever
            # happened to have uncommitted work.
            writes = "Edit|Write|NotebookEdit|Bash"
            settings["hooks"] = {
                # The snapshot phase records which lines already differ from
                # HEAD, so the settle phase can isolate the agent's own edit.
                # Inert unless TOKENOMICS_LINE_ATTRIBUTION is set.
                "PreToolUse": [{"matcher": writes, "hooks": [entry("--phase", "snapshot")]}],
                "SessionStart": [{"hooks": [entry()]}],
                "SessionEnd": [{"hooks": [entry()]}],
                "CwdChanged": [{"hooks": [entry()]}],
                "PostToolUse": [{"matcher": writes, "hooks": [entry("--phase", "settle")]}],
            }
        return settings
