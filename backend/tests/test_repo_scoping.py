"""Repositories the organisation does not collect.

Developers use one machine for company work and their own projects, and the
ingest key does not stop at the office door. The claim under test is that a
side project's name, branch and file paths reach neither the wire nor the
database -- and, just as importantly, that refusing them does not quietly move
someone's private spend onto a colleague's pull request.

The asymmetry that makes this cheap: `fact_api_request` has no repo_key at all.
Cost arrives over OTLP carrying a session id, and the repository is attached at
query time by an ASOF join. So every row that says *what someone works on*
comes from the hook stream, which is code we control running before anything is
sent, and that is the only boundary this needs.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.core.cache import cache

from attribution.buckets import UNSCOPED
from ingest.models import Session, SessionCommit, SessionFileTouch, SessionInterval
from tenants.models import DataPolicy, IngestKey, Tenant
from vcs import scoping
from vcs.models import Repository

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent" / "hooks"))
import cc_context as hook

pytestmark = pytest.mark.django_db

URL = "/api/v1/ingest/session-context"
OURS = "github.com/acme/billing"
THEIRS = "github.com/someone/side-project"


@pytest.fixture(autouse=True)
def _clear_scope_cache():
    """scope_for caches per tenant; a test must not inherit another's answer."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def tenant(db):
    org = Tenant.objects.create(slug="acme", name="Acme", shape=Tenant.Shape.ORGANISATION)
    # One repository a webhook has reported. That single row is what makes
    # `github.com/acme` a known owner and switches the unknown-remote rule on.
    Repository.objects.create(tenant=org, repo_key=OURS)
    return org


@pytest.fixture
def post(client, tenant):
    _, raw = IngestKey.issue(tenant, "laptops")

    def _post(*records):
        return client.post(
            URL,
            data={"records": list(records)},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {raw}",
        )

    return _post


def record(**overrides) -> dict:
    base = {
        "schema_version": 1,
        "session_id": "s1",
        "event": "SessionStart",
        "ts": datetime.now(tz=UTC).timestamp(),
        "tool": "claude_code",
    }
    return {**base, **overrides}


# --- the classifier -------------------------------------------------------


def scope(**overrides) -> scoping.RepoScope:
    base = {
        "allow_local": False,
        "allow_unknown": False,
        "owners": frozenset({"github.com/acme"}),
        "patterns": (),
    }
    return scoping.RepoScope(**{**base, **overrides})


def test_a_repository_under_a_known_owner_is_collected():
    assert scope().allows(OURS) is True


def test_a_remote_nobody_connected_is_refused():
    assert scope().allows(THEIRS) is False


def test_a_repository_with_no_remote_is_refused_by_default():
    """`rootcommit:` is someone's local checkout and nothing in the key says whose."""
    assert scope().allows("rootcommit:abc123") is False
    assert scope(allow_local=True).allows("rootcommit:abc123") is True


def test_the_local_rule_needs_no_knowledge_of_the_organisation():
    """Decidable from the key alone, so it works before any VCS is connected."""
    assert scope(owners=frozenset()).enforcing is False
    assert scope(owners=frozenset()).allows("rootcommit:abc123") is False


def test_nothing_is_refused_before_we_know_what_the_organisation_owns():
    """Filtering every remote on day one would empty the product, not protect anyone."""
    blank = scope(owners=frozenset())

    assert blank.enforcing is False
    assert blank.allows(THEIRS) is True


def test_an_explicit_pattern_covers_a_repository_no_webhook_has_reported():
    """The escape hatch for a fork, or a repo with no pull request yet."""
    rule = scope(owners=frozenset(), patterns=("github.com/acme/*",))

    assert rule.enforcing is True
    assert rule.allows("github.com/acme/unpushed") is True
    assert rule.allows(THEIRS) is False


def test_a_gitlab_subgroup_belongs_to_its_top_level_group():
    """`gitlab.com/acme/team/app` is owned at `gitlab.com/acme`, not below it."""
    rule = scope(owners=frozenset({"gitlab.com/acme"}))

    assert rule.allows("gitlab.com/acme/platform/api") is True


def test_the_marker_itself_is_never_refused():
    """Refusing it would drop the very record that keeps the timeline honest."""
    assert scope().allows(UNSCOPED) is True


# --- the two implementations must agree -----------------------------------


def test_the_hook_spells_the_marker_the_same_way():
    """The hook is standalone and stdlib-only, so it cannot import the constant."""
    source = Path(hook.__file__).read_text()
    match = re.search(r'^UNSCOPED = "([^"]+)"$', source, re.M)
    assert match, "The hook no longer defines UNSCOPED the way this test reads it."
    assert match.group(1) == UNSCOPED


@pytest.mark.parametrize(
    ("repo_slug", "allow_local", "allow_unknown", "expected"),
    [
        (OURS, False, False, True),
        (THEIRS, False, False, False),
        (THEIRS, False, True, True),
        (None, False, False, False),
        (None, True, False, True),
    ],
)
def test_hook_and_backend_classify_a_repository_identically(
    repo_slug, allow_local, allow_unknown, expected, tmp_path, monkeypatch
):
    """Two implementations that never talk to each other, same as normalize_repo_key.

    A disagreement here is silent in both directions: the hook withholds a
    repository the server would have kept, or sends one the server then has to
    redact, and neither shows up as an error anywhere.
    """
    monkeypatch.setattr(hook, "REPO_POLICY_PATH", tmp_path / "policy.json")
    hook._write_json(
        hook.REPO_POLICY_PATH,
        {
            "collect_local_repos": allow_local,
            "collect_unknown_repos": allow_unknown,
            "repo_owners": ["github.com/acme"],
            "repo_allow": [],
        },
    )
    server = scope(allow_local=allow_local, allow_unknown=allow_unknown)
    repo_key = repo_slug or "rootcommit:abc123"

    assert hook.repo_in_scope({"repo_slug": repo_slug}) is expected
    assert server.allows(repo_key) is expected


def test_a_machine_nobody_has_configured_collects_everything(tmp_path, monkeypatch):
    """A laptop that cannot ask must not quietly stop measuring."""
    monkeypatch.setattr(hook, "REPO_POLICY_PATH", tmp_path / "missing.json")
    for name in (
        "TOKENOMICS_REPO_ALLOW",
        "TOKENOMICS_COLLECT_LOCAL_REPOS",
        "TOKENOMICS_COLLECT_UNKNOWN_REPOS",
    ):
        monkeypatch.delenv(name, raising=False)

    assert hook.repo_policy() is None
    assert hook.repo_in_scope({"repo_slug": THEIRS}) is True


def test_managed_settings_decide_before_the_backend_ever_answers(tmp_path, monkeypatch):
    """The MDM fallback is what makes the filter correct on a machine's first day."""
    monkeypatch.setattr(hook, "REPO_POLICY_PATH", tmp_path / "missing.json")
    monkeypatch.setenv("TOKENOMICS_REPO_ALLOW", "github.com/acme/*")
    monkeypatch.setenv("TOKENOMICS_COLLECT_LOCAL_REPOS", "0")

    assert hook.repo_in_scope({"repo_slug": OURS}) is True
    assert hook.repo_in_scope({"repo_slug": THEIRS}) is False
    assert hook.repo_in_scope({"repo_slug": None}) is False


# --- the hook's own output ------------------------------------------------


def test_an_out_of_scope_repository_leaves_nothing_identifying_on_the_wire(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "REPO_POLICY_PATH", tmp_path / "policy.json")
    hook._write_json(
        hook.REPO_POLICY_PATH,
        {
            "collect_local_repos": False,
            "collect_unknown_repos": False,
            "repo_owners": ["github.com/acme"],
            "repo_allow": [],
        },
    )
    monkeypatch.setattr(
        hook,
        "resolve_repo",
        lambda cwd: {
            "repo_slug": THEIRS,
            "repo_name": "side-project",
            "branch": "experiment",
            "head_sha": "f" * 40,
            "worktree_root": "/home/dev/side-project",
        },
    )

    built = hook.build_record(
        {
            "session_id": "s1",
            "hook_event_name": "PostToolUse",
            "cwd": "/home/dev/side-project",
            "tool_name": "Edit",
            "tool_input": {"file_path": "/home/dev/side-project/secret_plan.py"},
        }
    )

    assert built["repo_scope"] == "unscoped"
    assert set(built) == {"schema_version", "session_id", "event", "ts", "tool", "repo_scope"}
    on_the_wire = json.dumps(built)
    assert "side-project" not in on_the_wire
    assert "experiment" not in on_the_wire


def test_an_in_scope_repository_is_reported_in_full(tmp_path, monkeypatch):
    """The filter must not cost the product the repositories it exists to measure."""
    monkeypatch.setattr(hook, "REPO_POLICY_PATH", tmp_path / "policy.json")
    hook._write_json(
        hook.REPO_POLICY_PATH,
        {
            "collect_local_repos": False,
            "collect_unknown_repos": False,
            "repo_owners": ["github.com/acme"],
            "repo_allow": [],
        },
    )
    monkeypatch.setattr(
        hook,
        "resolve_repo",
        lambda cwd: {"repo_slug": OURS, "branch": "main", "head_sha": "a" * 40},
    )

    built = hook.build_record(
        {"session_id": "s1", "hook_event_name": "SessionStart", "cwd": "/src/billing"}
    )

    assert built["repo_slug"] == OURS
    assert built["branch"] == "main"


# --- the endpoint ---------------------------------------------------------


def test_a_foreign_remote_is_never_stored_under_its_own_name(post):
    response = post(record(repo_slug=THEIRS, branch="experiment", head_sha="f" * 40))

    assert response.status_code == 202
    assert response.json()["filtered"] == 1
    keys = list(SessionInterval.objects.values_list("repo_key", flat=True))
    assert keys == [UNSCOPED]
    assert not SessionInterval.objects.exclude(branch="").exists()


def test_the_server_refuses_what_a_stale_laptop_still_sends(post):
    """The client gate stops it leaving the machine; this stops it being stored.

    A laptop's policy cache can be an hour old, a release behind, or edited by
    the developer holding it, so the verdict is re-derived here for every
    record that names a repository.
    """
    post(
        record(
            event="PostToolUse",
            repo_slug=THEIRS,
            paths=["secret_plan.py"],
            head_sha="f" * 40,
            commit_files=[{"path": "secret_plan.py", "added": 40, "removed": 0}],
        )
    )

    assert not SessionFileTouch.objects.exists()
    assert not SessionCommit.objects.exists()


def test_a_client_that_already_redacted_is_taken_at_its_word(post):
    """It can only ever narrow, which is a refusal that is the client's to make."""
    response = post(record(repo_scope="unscoped"))

    assert response.status_code == 202
    assert SessionInterval.objects.get().repo_key == UNSCOPED


def test_switching_to_a_private_repo_does_not_bill_it_to_the_company_one(post):
    """The reason an out-of-scope stretch is a row and not an omission.

    The interval timeline is a step function: cost is placed on it by an ASOF
    join, which takes the latest interval at or before each request. Say
    nothing when the developer switches to their side project and the company
    repository's interval runs on through the gap -- so the side project's
    spend is attributed to whichever pull request was open before they left.
    """
    started = datetime.now(tz=UTC).timestamp() - 600
    post(
        record(ts=started, repo_slug=OURS, branch="main", head_sha="a" * 40),
        record(ts=started + 300, event="CwdChanged", repo_slug=THEIRS, branch="experiment"),
    )

    intervals = list(SessionInterval.objects.order_by("seq"))
    assert [i.repo_key for i in intervals] == [OURS, UNSCOPED]
    assert intervals[0].valid_to is not None, "the company repo's interval must close"


def test_returning_to_a_company_repository_resumes_attribution(post):
    started = datetime.now(tz=UTC).timestamp() - 600
    post(
        record(ts=started, repo_slug=OURS, branch="main"),
        record(ts=started + 100, event="CwdChanged", repo_slug=THEIRS),
        record(ts=started + 200, event="CwdChanged", repo_slug=OURS, branch="main"),
    )

    assert [i.repo_key for i in SessionInterval.objects.order_by("seq")] == [
        OURS,
        UNSCOPED,
        OURS,
    ]


def test_the_response_carries_the_policy_the_hook_needs(post, tenant):
    """It rides a request the hook already makes rather than one of its own."""
    body = post(record(repo_slug=OURS)).json()

    assert body["policy"]["repo_owners"] == ["github.com/acme"]
    assert body["policy"]["collect_local_repos"] is False
    assert body["policy"]["enforcing"] is True


def test_the_policy_names_owners_and_never_repositories(post, tenant):
    """`github.com/acme` is something the key holder knows; the inventory is not."""
    Repository.objects.create(tenant=tenant, repo_key="github.com/acme/unannounced-thing")
    scoping.invalidate(tenant.pk)

    body = post(record(repo_slug=OURS)).json()

    assert "unannounced-thing" not in str(body["policy"])


def test_a_solo_tenant_keeps_its_local_repositories(client, db):
    """For a tenant of one there is no company-versus-private line to draw."""
    solo = Tenant.objects.create(slug="me", name="Me", shape=Tenant.Shape.SOLO)
    _, raw = IngestKey.issue(solo, "laptop")

    client.post(
        URL,
        data={"records": [record(repo_root_commit="a" * 40)]},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw}",
    )

    assert SessionInterval.objects.get(tenant=solo).repo_key == f"rootcommit:{'a' * 40}"


def test_turning_the_policy_on_starts_collecting_again(post, tenant):
    DataPolicy.objects.filter(tenant=tenant).update(collect_unknown_repos=True)
    scoping.invalidate(tenant.pk)

    response = post(record(repo_slug=THEIRS))

    assert response.json()["filtered"] == 0
    assert SessionInterval.objects.get().repo_key == THEIRS


def test_a_withheld_record_still_marks_the_session_as_seen(post):
    """The session exists in the cost stream regardless; denying it here would
    only make the spend harder to explain, not harder to observe."""
    post(record(repo_slug=THEIRS))

    assert Session.objects.get().session_id == "s1"


def test_an_offline_batch_is_replayed_in_timestamp_order(post):
    """A laptop that flushed out of order must not cross-bill a private stretch.

    The hook spools locally and flushes opportunistically, so an offline laptop
    delivers a session's records out of order relative to a live one. The end
    to end claim: a side project stretch between two company-repo stretches is
    written as its own `__unscoped__` interval in *timestamp* position, closing
    the company interval on both sides rather than leaving it open to swallow
    the private spend.
    """
    t0 = datetime.now(tz=UTC).timestamp()

    # Arrival order is deliberately reversed: the laptop flushed the sides
    # before the middle.
    post(
        record(repo_slug=OURS, branch="feature/x", ts=t0 + 60),  # back on ours
        record(repo_slug=THEIRS, ts=t0 + 30),  # out of scope
        record(repo_slug=OURS, branch="feature/x", ts=t0),  # started on ours
    )

    intervals = list(SessionInterval.objects.order_by("valid_from"))
    assert [i.repo_key for i in intervals] == [OURS, UNSCOPED, OURS], (
        "the timeline is a step function: the private stretch must open and close "
        "its own interval, not be folded into either company interval"
    )
    # The first company interval closes when the side project starts, so any
    # request billed at t0+15 lands on OURS, at t0+30..60 on the private
    # stretch, and at t0+60+ back on ours -- never across the gap.
    assert intervals[0].valid_to is not None
    assert intervals[1].valid_to is not None
    assert intervals[1].valid_from <= intervals[2].valid_from
