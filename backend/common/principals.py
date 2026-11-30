"""Non-human request principals."""

from __future__ import annotations

from django.contrib.auth.models import AnonymousUser


class MachinePrincipal(AnonymousUser):
    """Credential-authenticated caller that is not a person.

    Subclasses AnonymousUser because DRF, permissions and templates all assume
    request.user implements that interface; a bare None fails far from its cause.
    """

    kind = "machine"

    def __init__(self, tenant_id: int, credential_id: int | None = None) -> None:
        super().__init__()
        self.tenant_id = tenant_id
        self.credential_id = credential_id

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def is_anonymous(self) -> bool:
        return False

    def __str__(self) -> str:
        return f"{self.kind}:{self.tenant_id}"


class IngestPrincipal(MachinePrincipal):
    """Append-only. Holds no read authority."""

    kind = "ingest-key"
