"""Shapes shared by the per-agent descriptors.

A descriptor is data, not behaviour: adding a CLI is a new module in this
package, never a change to the setup endpoint.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# What the managed-settings template uses where a real key goes. Also what the
# setup endpoint returns when it cannot hand the caller a usable key.
KEY_PLACEHOLDER = "REPLACE_WITH_TENANT_INGEST_KEY"


@dataclass(frozen=True)
class SetupContext:
    """Everything a descriptor may substitute into a snippet."""

    tenant_slug: str
    tenant_name: str
    endpoint: str
    ingest_key: str = KEY_PLACEHOLDER
    ingest_key_available: bool = False
    team_external_id: str = ""
    cost_center: str = ""

    # The organisation's live repository scope, so the snippet a customer
    # copies is already correct for them rather than a placeholder they have to
    # remember to fill in. The backend enforces the same policy either way;
    # these are what make the *laptop* enforce it before it has ever reached us.
    repo_allow: tuple[str, ...] = ()
    collect_local_repos: bool = False
    collect_unknown_repos: bool = False

    @property
    def verify_url(self) -> str:
        return f"/api/v1/orgs/{self.tenant_slug}/onboarding/verify"


@dataclass(frozen=True)
class Snippet:
    id: str
    label: str
    language: str
    content: str

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "language": self.language,
            "content": self.content,
        }


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    detail: str = ""
    snippet_id: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "detail": self.detail,
            "snippet_id": self.snippet_id,
        }


@dataclass(frozen=True)
class Install:
    label: str = ""
    docs_url: str = ""
    command: str = ""

    def as_dict(self) -> dict:
        return {"label": self.label, "docs_url": self.docs_url, "command": self.command}


@dataclass(frozen=True)
class Verify:
    command: str = ""
    endpoint: str = ""

    def as_dict(self) -> dict:
        return {"command": self.command, "endpoint": self.endpoint}


@dataclass(frozen=True)
class AgentDescriptor:
    key: str
    label: str
    supported: bool
    install: Install = field(default_factory=Install)
    steps: list[Step] = field(default_factory=list)
    snippets: list[Snippet] = field(default_factory=list)
    verify: Verify = field(default_factory=Verify)
    notes: list[str] = field(default_factory=list)
    # Why we cannot offer a local setup. Shown instead of hiding the agent: a
    # missing tab reads as "we forgot", which is a worse claim than "not yet".
    reason: str = ""
    # What we can do instead, when there is no client-side telemetry to enable.
    alternative: dict | None = None

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "supported": self.supported,
            "install": self.install.as_dict(),
            "steps": [step.as_dict() for step in self.steps],
            "snippets": [snippet.as_dict() for snippet in self.snippets],
            "verify": self.verify.as_dict(),
            "notes": list(self.notes),
            "reason": self.reason,
            "alternative": self.alternative,
        }
