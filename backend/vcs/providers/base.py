"""Shapes shared by every provider's collect -> extract -> convert chain.

A collector may touch the network and must write nothing but raw. An extractor
reads a stored body and returns dataclasses. A convertor writes domain rows.
Keeping the three apart is what makes a replay possible.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class CommitAuthorPair:
    """A git author email and the login the provider resolved it to.

    The provider matched these using verified emails we cannot see, which makes
    this the highest-yield rung of the ladder and the cheapest to collect.
    """

    email: str
    login: str
    full_name: str = ""
    api_type: str = ""
    sha: str = ""


@dataclass(frozen=True)
class ExternalIdentity:
    """One SAML external identity: the IdP subject and the provider login."""

    name_id: str
    login: str
    full_name: str = ""


@dataclass(frozen=True)
class PullRequestRecord:
    #: The provider's own id. Proof the pull request exists outside our
    #: database, and the gate for attributing money to it.
    external_id: str
    number: int
    title: str
    state: str
    head_branch: str
    base_branch: str
    opened_at: datetime
    merged_at: datetime | None = None
    closed_at: datetime | None = None
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    author_login: str = ""
    author_email: str = ""
    has_ai_marker: bool = False
    commit_shas: tuple[str, ...] = ()
