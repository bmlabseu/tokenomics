"""Provider registry. One module per provider, all three stages in it.

Every module answers the same names -- `PROVIDER`, the `ENDPOINT_*` constants,
`collect_*`, `extract_*`, `convert_*`, `client_for` and
`pull_request_number` -- so `vcs.tasks` never branches on which provider it is
holding. Where a surface genuinely has no counterpart (GitHub's SAML external
identities), the module simply does not define it and callers ask rather than
assume.
"""

from __future__ import annotations

from vcs.providers import bitbucket, github, gitlab

PROVIDERS = {
    github.PROVIDER: github,
    gitlab.PROVIDER: gitlab,
    bitbucket.PROVIDER: bitbucket,
}

# The order a replay has to run stages in, for any provider: commit payloads
# before pull requests, because the pairing they carry is what gives a pull
# request its author. These are concept names, not one vendor's spelling.
REPLAY_ORDER = (
    github.ENDPOINT_SAML_IDENTITIES,
    github.ENDPOINT_PULL_COMMITS,
    github.ENDPOINT_PULL_REQUEST,
)


def get(provider: str):
    try:
        return PROVIDERS[provider]
    except KeyError:
        raise ValueError(f"unknown VCS provider: {provider}") from None


__all__ = ["PROVIDERS", "REPLAY_ORDER", "bitbucket", "get", "github", "gitlab"]
