"""One repository key, two implementations, one fixture file.

`normalize_repo_key` in backend/vcs and `normalize_remote` in the standalone
hook must agree byte for byte. They never talk to each other: the hook runs on a
laptop and posts a key, the webhook computes one server-side, and the join
matches them as strings. A disagreement over a trailing slash or a capital
letter means the session silently fails to join its repository -- no exception,
no log line, just a product that looks broken and numbers that quietly land in
`__unallocated__`.

CLAUDE.md has always described this file. It did not exist, and neither
function had a single test.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from vcs.matching import normalize_repo_key

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agent" / "hooks"))
from cc_context import normalize_remote  # noqa: E402

FIXTURE = json.loads((ROOT / "fixtures" / "repo_keys.json").read_text())
CASES = FIXTURE["cases"]
IDS = [case["why"] for case in CASES]


def test_the_fixture_is_actually_loaded():
    """Guards the guard: an empty fixture would make every test below vacuous."""
    assert len(CASES) >= 20


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_backend_matches_the_fixture(case):
    assert normalize_repo_key(case["url"]) == case["key"]


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_hook_matches_the_fixture(case):
    assert normalize_remote(case["url"]) == case["key"]


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_two_implementations_agree(case):
    """The claim CLAUDE.md makes, asserted rather than assumed.

    Both could drift from the fixture together and this would still catch a
    one-sided change, which is the realistic failure: someone edits one regex.
    """
    assert normalize_repo_key(case["url"]) == normalize_remote(case["url"])


def test_a_clone_and_a_webhook_produce_the_same_key():
    """The bug this fixture was written for.

    `gh repo clone acme/billing` writes the remote as typed; the webhook reports
    GitHub's canonical `Acme/Billing`. Folding only the host left those as two
    keys for one repository.
    """
    from_clone = normalize_remote("git@github.com:acme/billing.git")
    from_webhook = normalize_repo_key("https://github.com/Acme/Billing")

    assert from_clone == from_webhook == "github.com/acme/billing"
