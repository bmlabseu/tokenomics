"""Populate a demo tenant with plausible telemetry.

A fresh install has no facts, so every dashboard renders zero and reads as
broken. This writes one tenant's worth of Postgres control-plane rows and
ClickHouse facts, with a deliberate spread of attribution grades so the
confidence markers and the coverage banner have something honest to show.

Nothing here is a fixture the product depends on. It is disposable data.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import UTC, date, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import Membership, Role
from analytics.ch import write_client
from analytics.tasks import rebuild
from attribution.defaults import ensure_default_ruleset
from identity import teams as identity_teams
from identity.models import Method
from identity.models import User as IdentityUser
from identity.resolution import ensure_account, link
from ingest.models import Session, SessionFileTouch, SessionInterval
from pricing.lookup import cost_micros
from pricing.models import ModelPrice
from tenants.models import DataPolicy, Developer, IngestKey, Team, Tenant
from vcs.models import PullRequest, Repository, SessionPRLink

SLUG = "demo"
ORG_NAME = "Acme"
OWNER_EMAIL = "owner@acme.dev"
OWNER_PASSWORD = "tokenomics-demo"  # noqa: S105 -- printed on stdout; the point is that it is known

# Fixed seed: two runs on the same day produce the same numbers, so a
# screenshot in the docs keeps matching what a reader sees.
SEED = 20_260_817

DAYS = 30

# What a mixed shop actually runs, as a stack per vendor.
#
# Every developer gets Claude Code, the in-house Bedrock agents and a Mistral
# agent, plus one rotating fourth vendor. Drawing one agent for the whole
# organisation would leave most individuals showing a single vendor, which is
# exactly the view that makes a multi-agent product look like a single-vendor
# one -- and it is per person that a reader checks.
#
# (tool, provider, model, namespace, weight). A non-empty namespace means the
# rate is this tenant's own rather than a public price book -- see _custom_prices.
# Weighted by sessions, but read as cost. A Mistral session costs roughly a
# fifth of an Opus one, so a vendor needs a lot of sessions before its spend is
# a visible share -- which is the shape of a shop that routes cheap work to
# cheap models.
#
# (tool, provider, model, namespace, weight). A non-empty namespace means the
# rate is this tenant's own rather than a public price book -- see _custom_prices.
CLAUDE_STACK = [
    ("claude_code", "anthropic", "claude-opus-5-20260401", None, 18),
    ("claude_code", "anthropic", "claude-sonnet-4-6-20260115", None, 24),
    ("claude_code", "anthropic", "claude-haiku-4-5-20251001", None, 8),
]

# In-house agents on Bedrock. The model strings are Bedrock's; the rates are
# Acme's own, because an internal agent has no public price and the only
# correct source for one is the customer's contract.
BEDROCK_STACK = [
    ("acme_review_bot", "bedrock", "anthropic.claude-sonnet-4-6-v1:0", SLUG, 18),
    ("acme_migrator", "bedrock", "mistral.mistral-large-2512-v1:0", SLUG, 10),
]

MISTRAL_STACK = [
    ("opencode", "mistral", "mistral-large-2512", None, 22),
    ("opencode", "mistral", "codestral-2508", None, 8),
]

GEMINI_STACK = [
    ("gemini_cli", "google", "gemini-3.1-pro", None, 28),
]

# The second agent is a property of the codebase, not of the person.
#
# Giving every developer every vendor made all four repositories report the
# same mix, which is both duller and less true than what actually happens:
# somebody wires an agent into one repository's workflow -- a review bot on the
# payments API, a migration agent on the warehouse -- and it stays there.
# Claude Code is everywhere because that is the one people bring with them.
REPO_STACKS = {
    "github.com/acme/checkout-api": BEDROCK_STACK,
    "github.com/acme/billing-service": MISTRAL_STACK,
    "github.com/acme/data-pipeline": MISTRAL_STACK,
    "github.com/acme/mobile-app": GEMINI_STACK,
}


def _pool(repo_key: str, *, adopted: bool) -> list[tuple]:
    stacks = CLAUDE_STACK + (REPO_STACKS.get(repo_key, []) if adopted else [])
    return [agent for agent in stacks for _ in range(agent[4])]


# Acme's negotiated Bedrock rates, in micros per million tokens. Namespaced to
# the tenant so they beat the public book outright, and so nothing here leaks
# into another tenant's numbers.
CUSTOM_PRICES = {
    "anthropic.claude-sonnet-4-6-v1:0": {
        "input": 3_000_000,
        "output": 15_000_000,
        "cache_read": 300_000,
        "cache_creation": 3_750_000,
    },
    "mistral.mistral-large-2512-v1:0": {
        "input": 2_000_000,
        "output": 6_000_000,
        "cache_read": 200_000,
        "cache_creation": 2_500_000,
    },
}

# Scales requests per session, and with it the whole bill. Tuned so a 24-person
# org lands near $17k a month -- the shape of a real mid-size rollout. A demo
# that shows six figures reads as a warning rather than a value proposition.
INTENSITY = 1.97

# Every ClickHouse table the seed writes to, cleared before a re-run. Reinserting
# without this would double the totals -- event_raw is append-only and the
# aggregates behind it are AggregatingMergeTree.
CH_TABLES = [
    "event_raw",
    "fact_api_request",
    "fact_tool_decision",
    "agg_developer_daily",
    "agg_team_daily",
    "agg_tool_daily",
    "agg_pr_daily",
    "agg_repo_daily",
    "agg_coverage_daily",
    "session_interval",
    "session_pr_link",
    "identity_account",
    "team_enrollment",
]

EVENT_COLUMNS = [
    "tenant_id",
    "ts",
    "event_name",
    "session_id",
    "user_email",
    "team_id",
    "developer_id",
    "tool",
    "tool_version",
    "cost_usd_derived_micros",
    # The writer stamps event_uid from stable fields (migration 0020) and the
    # ReplacingMergeTree fact table dedups on it (0025). A seed that left it
    # zero made every demo row share one uid, so distinct requests in the same
    # session and minute collapsed under FINAL and re-seeding stopped being
    # idempotent.
    "event_uid",
    "attributes",
    "resource",
    # Subscription routes a row's cost to the seat-covered column instead of the
    # metered one. Without it every developer looks metered and the saving the
    # product exists to show is structurally zero.
    "billing_mode",
]

TEAMS = [
    ("platform", "Platform", "CC-1001"),
    ("payments", "Payments", "CC-1002"),
    ("mobile", "Mobile", "CC-1003"),
    ("data", "Data", "CC-1004"),
]

# Portraits are generated faces, assigned by position: person N gets
# dev-NN.webp. Nobody in this list is real, and the faces are not real either.
#
# Every fourth person is on a subscription seat rather than metered billing.
# Both answers have to be visible: a seat has already paid for its tokens, so
# pricing them yields what the same work would have cost at API rates -- the
# saving -- and never an invoice line. A demo where everyone is metered cannot
# show that column at all.
PEOPLE = [
    ("ada@acme.dev", "Ada Okonkwo", "platform"),
    ("bram@acme.dev", "Bram de Vries", "platform"),
    ("chen@acme.dev", "Chen Liu", "platform"),
    ("dara@acme.dev", "Dara Nolan", "platform"),
    ("eli@acme.dev", "Eli Fischer", "platform"),
    ("farrah@acme.dev", "Farrah Sultana", "platform"),
    ("gabe@acme.dev", "Gabe Moreno", "payments"),
    ("hana@acme.dev", "Hana Kimura", "payments"),
    ("ivan@acme.dev", "Ivan Petrov", "payments"),
    ("jules@acme.dev", "Jules Bernard", "payments"),
    ("kira@acme.dev", "Kira Andersen", "payments"),
    ("liam@acme.dev", "Liam O'Connell", "payments"),
    ("maya@acme.dev", "Maya Rodrigues", "mobile"),
    ("noor@acme.dev", "Noor Haddad", "mobile"),
    ("omar@acme.dev", "Omar Farouk", "mobile"),
    ("petra@acme.dev", "Petra Novak", "mobile"),
    ("quinn@acme.dev", "Quinn Baxter", "mobile"),
    ("rosa@acme.dev", "Rosa Iglesias", "mobile"),
    ("sami@acme.dev", "Sami Virtanen", "data"),
    ("tessa@acme.dev", "Tessa Brandt", "data"),
    ("uma@acme.dev", "Uma Raghavan", "data"),
    ("viktor@acme.dev", "Viktor Halvorsen", "data"),
    ("wren@acme.dev", "Wren Callahan", "data"),
    ("yusuf@acme.dev", "Yusuf Demir", "data"),
]

SEAT_EVERY = 4

# Plausible paths per repository. The agent-touched-files figure is a distinct
# count of these, so inventing "file_1.py" would produce a number that is
# technically correct and visibly fake on the one card that claims to describe
# a real diff.
REPO_FILES = {
    "github.com/acme/checkout-api": [
        "src/checkout/refunds.py",
        "src/checkout/webhooks.py",
        "src/checkout/tender.py",
        "src/checkout/idempotency.py",
        "src/checkout/currency.py",
        "src/api/routes/payments.py",
        "tests/test_refunds.py",
        "tests/test_webhooks.py",
        "migrations/0042_refund_idempotency.sql",
    ],
    "github.com/acme/billing-service": [
        "internal/billing/proration.go",
        "internal/billing/tiers.go",
        "internal/billing/invoice.go",
        "internal/ledger/entries.go",
        "cmd/billing/main.go",
        "internal/billing/proration_test.go",
        "docs/pricing-tiers.md",
    ],
    "github.com/acme/mobile-app": [
        "lib/cart/offline_store.dart",
        "lib/auth/token_refresh.dart",
        "lib/checkout/apple_pay.dart",
        "lib/widgets/cart_sheet.dart",
        "test/cart/offline_store_test.dart",
        "ios/Runner/AppDelegate.swift",
    ],
    "github.com/acme/data-pipeline": [
        "dags/backfill_partitions.py",
        "dags/late_events.py",
        "jobs/compaction.py",
        "jobs/dedupe.py",
        "warehouse/models/sessions.sql",
        "warehouse/models/spend_daily.sql",
        "tests/test_compaction.py",
    ],
}

# Deliberately few. The question this page answers is "where is the spend
# going", and four repositories with two dozen people on them shows that far
# better than two dozen repositories with one person each.
#
# (repo, owning team, [(lending team, how many)]). Rosters differ in size on
# purpose: when every repository draws on every team they all end up with the
# same headcount, every row of faces reads "+9", and the column stops carrying
# any information at all. A team owns a repository outright and lends a few
# people to others, which is both the shape real rosters have and the one that
# makes the counts differ.
#
# Every team owns something, so every person is on at least one repository --
# a person on none would generate no sessions and quietly shrink the org.
# (repo, owning team, [(lending team, how many)], what share of the roster
# actually adopted the second agent).
#
# That last number is the difference between a demo and a spreadsheet. An agent
# wired into a repository is not thereby used by everyone on it: some people
# picked it up, some never opened it. Without the share every contributor drew
# from the same pool and every row of the contributor table read "Claude,
# Bedrock" -- twenty-four people, one answer, which tells a reader nothing about
# who adopted what.
REPOS = [
    ("github.com/acme/checkout-api", "platform", [("payments", 5)], 0.45),
    ("github.com/acme/billing-service", "payments", [], 0.5),
    ("github.com/acme/mobile-app", "mobile", [("platform", 2)], 0.62),
    ("github.com/acme/data-pipeline", "data", [("platform", 1)], 0.42),
]

PULL_REQUESTS = [
    (1041, "github.com/acme/checkout-api", "feat/idempotent-refunds", "merged"),
    (1042, "github.com/acme/checkout-api", "fix/webhook-replay", "merged"),
    (1043, "github.com/acme/checkout-api", "chore/upgrade-psycopg", "open"),
    (1044, "github.com/acme/checkout-api", "feat/split-tender", "open"),
    (1045, "github.com/acme/checkout-api", "fix/currency-rounding", "merged"),
    (880, "github.com/acme/billing-service", "feat/usage-based-tiers", "merged"),
    (881, "github.com/acme/billing-service", "fix/proration-off-by-one", "merged"),
    (882, "github.com/acme/billing-service", "chore/retire-legacy-invoices", "open"),
    (207, "github.com/acme/mobile-app", "feat/offline-cart", "merged"),
    (208, "github.com/acme/mobile-app", "fix/token-refresh-loop", "open"),
    (209, "github.com/acme/mobile-app", "feat/apple-pay-sheet", "merged"),
    (512, "github.com/acme/data-pipeline", "feat/backfill-partitions", "merged"),
    (513, "github.com/acme/data-pipeline", "fix/late-arriving-events", "open"),
    (514, "github.com/acme/data-pipeline", "perf/parallel-compaction", "merged"),
]

# The grades a session's cost can land in, and how often. Weighted so exact
# dominates without the unattributed slice vanishing -- a demo that shows 100%
# coverage teaches the reader to trust a number no real rollout produces.
GRADES = [
    ("commit_sha", 40),  # -> commit_exact
    ("branch", 24),  # -> branch_inferred
    ("file_overlap", 8),  # -> file_weak
    ("repo_only", 12),  # interval, no link -> repo_only
    (None, 16),  # no interval, no link -> unattributed
]

TOOLS = ["Edit", "Write", "Bash", "MultiEdit"]


@dataclass
class Person:
    developer: Developer
    identity: IdentityUser
    email: str
    name: str
    team: Team
    billing_mode: str


class Command(BaseCommand):
    help = "Seed a demo tenant with telemetry so the dashboards show real numbers"

    def add_arguments(self, parser):
        parser.add_argument("--slug", default=SLUG, help="Tenant slug to create or refresh")
        parser.add_argument("--days", type=int, default=DAYS, help="Days of history to generate")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Allow the seed to run with DEBUG off",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG and not options["force"]:
            raise CommandError(
                "DEBUG is off. seed_demo writes fabricated facts into the fact store; "
                "pass --force if that is really what you want."
            )

        rng = random.Random(SEED)  # noqa: S311 -- fabricated demo data, not a secret
        slug = options["slug"]
        days = options["days"]

        tenant, key = self._control_plane(slug)
        people, repositories, pull_requests = self._org(tenant, rng)
        sessions = self._sessions(tenant, people, repositories, pull_requests, days, rng)
        totals, metered = self._facts(tenant, sessions, days)

        self.stdout.write(
            self.style.SUCCESS(
                f"\nSeeded '{tenant.slug}' -- {len(people)} developers, "
                f"{len(pull_requests)} pull requests, {len(sessions)} sessions, "
                f"${totals / 1_000_000:,.2f} derived over {days} days "
                f"(${metered / 1_000_000:,.2f} metered, the figure the overview leads with)."
            )
        )
        self.stdout.write(f"  sign in: {OWNER_EMAIL} / {OWNER_PASSWORD}")
        self.stdout.write(f"  overview: /api/v1/orgs/{tenant.slug}/overview")
        if key:
            self.stdout.write(f"  ingest key: {key}")

    # -- Postgres: the control plane ----------------------------------------

    @transaction.atomic
    def _control_plane(self, slug: str) -> tuple[Tenant, str | None]:
        tenant, _ = Tenant.objects.get_or_create(slug=slug, defaults={"name": ORG_NAME})
        if tenant.name != ORG_NAME:
            tenant.name = ORG_NAME
            tenant.save(update_fields=["name"])

        # INDIVIDUAL with min_group_size 1, or the per-developer view returns a
        # suppressed envelope and the demo looks like it is hiding something.
        DataPolicy.objects.update_or_create(
            tenant=tenant,
            defaults={
                "reporting_granularity": DataPolicy.Granularity.INDIVIDUAL,
                "min_group_size": 1,
                "lawful_basis_note": "Demo data. Nobody in it is real.",
            },
        )
        ensure_default_ruleset(tenant)

        user_model = get_user_model()
        owner = user_model.objects.filter(email=OWNER_EMAIL).first()
        if owner is None:
            owner = user_model.objects.create_user(
                email=OWNER_EMAIL, password=OWNER_PASSWORD, display_name="Acme Owner"
            )
        else:
            owner.set_password(OWNER_PASSWORD)
            owner.save(update_fields=["password"])
        Membership.objects.update_or_create(
            user=owner, tenant=tenant, defaults={"role": Role.OWNER}
        )

        key = None
        if not tenant.ingest_keys.filter(label="demo").exists():
            _, key = IngestKey.issue(tenant, "demo")
        return tenant, key

    @transaction.atomic
    def _org(self, tenant: Tenant, rng: random.Random):
        # The roster is rebuilt rather than merged. A re-run after somebody's
        # address changed would otherwise try to hang a second identity off a
        # developer that already has one, and that OneToOne refuses -- which is
        # correct, and means the seed has to be explicit about starting over.
        # Every foreign key into Developer is SET_NULL or CASCADE, so this
        # detaches the old rows instead of orphaning them.
        IdentityUser.objects.filter(tenant=tenant).delete()
        Developer.objects.filter(tenant=tenant).delete()

        teams = {}
        for external_id, name, cost_center in TEAMS:
            teams[external_id], _ = Team.objects.get_or_create(
                tenant=tenant,
                external_id=external_id,
                defaults={"name": name, "cost_center": cost_center},
            )

        joined = timezone.now() - timedelta(days=365)
        people = []
        for index, (email, name, team_key) in enumerate(PEOPLE, start=1):
            avatar = f"/static/demo-avatars/dev-{index:02d}.webp"
            billing_mode = "subscription" if index % SEAT_EVERY == 0 else "metered"
            developer, _ = Developer.objects.get_or_create(
                tenant=tenant,
                display_name=name,
                defaults={
                    "team": teams[team_key],
                    "avatar_url": avatar,
                    "billing_mode": billing_mode,
                },
            )
            # A re-run after the roster changed must not leave the previous
            # face on a person, so this is set rather than defaulted.
            if developer.avatar_url != avatar or developer.billing_mode != billing_mode:
                developer.avatar_url = avatar
                developer.billing_mode = billing_mode
                developer.save(update_fields=["avatar_url", "billing_mode"])
            identity, _ = IdentityUser.objects.get_or_create(
                tenant=tenant,
                primary_email=email,
                defaults={"name": name, "developer": developer},
            )
            account = ensure_account(
                tenant, kind="email", value=email, full_name=name, is_bot=False
            )
            link(account, identity, Method.MANUAL, confirmed=True)
            identity_teams.enroll(identity, teams[team_key], valid_from=joined)
            people.append(
                Person(
                    developer=developer,
                    identity=identity,
                    email=email,
                    name=name,
                    team=teams[team_key],
                    billing_mode=billing_mode,
                )
            )

        by_team: dict[str, list[Person]] = {}
        for person in people:
            by_team.setdefault(person.team.external_id, []).append(person)

        repositories = {}
        for repo_key, owner, lenders, _adoption in REPOS:
            roster = list(by_team.get(owner, []))
            for team_key, count in lenders:
                roster.extend(by_team.get(team_key, [])[:count])
            repositories[repo_key] = (
                Repository.objects.get_or_create(
                    tenant=tenant, repo_key=repo_key, defaults={"default_branch": "main"}
                )[0],
                roster,
            )

        # Anchored to midnight, like the sessions below: PR open/merge times
        # define attribution-window edges, and anchoring them to the wall clock
        # made two seeds minutes apart disagree about whichever session sat
        # within that drift of an edge -- an idempotency flake that only fired
        # when the time of day happened to line the two up.
        now = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        pull_requests = []
        for number, repo_key, branch, state in PULL_REQUESTS:
            repository = repositories[repo_key][0]
            candidates = repositories[repo_key][1]
            opened = now - timedelta(days=rng.randint(4, 26), hours=rng.randint(0, 23))
            pull_request, _ = PullRequest.objects.update_or_create(
                repository=repository,
                number=number,
                defaults={
                    "tenant": tenant,
                    # Demo rows stand in for provider-ingested ones, so they
                    # carry provenance; without it they would be filtered out
                    # as unverified and the demo dashboard would be empty.
                    "external_id": f"PR_demo_{number}",
                    "title": branch.split("/", 1)[-1].replace("-", " ").capitalize(),
                    "author": rng.choice(candidates).developer,
                    "head_branch": branch,
                    "base_branch": "main",
                    "state": state,
                    "opened_at": opened,
                    "merged_at": opened + timedelta(days=2) if state == "merged" else None,
                    "additions": rng.randint(20, 900),
                    "deletions": rng.randint(5, 400),
                    "changed_files": rng.randint(1, 24),
                    "has_ai_marker": True,
                    "review_count": rng.randint(0, 4),
                },
            )
            pull_requests.append(pull_request)

        return people, repositories, pull_requests

    # -- Postgres: the session timeline -------------------------------------

    @transaction.atomic
    def _sessions(self, tenant, people, repositories, pull_requests, days: int, rng):
        # Rebuilt from scratch: a re-run with a different --days would otherwise
        # leave orphaned intervals pointing at facts that no longer exist.
        Session.objects.filter(tenant=tenant).delete()

        # Which repositories each person is on, and which agents they reach for
        # there. Adoption is by position in the roster rather than a coin flip,
        # so the same people adopt on every run and a screenshot keeps matching.
        adoption = {repo_key: share for repo_key, _, _, share in REPOS}
        rosters: dict[str, list[str]] = {}
        pools: dict[tuple[str, str], list[tuple]] = {}
        for repo_key, (_, roster) in repositories.items():
            cutoff = round(len(roster) * adoption.get(repo_key, 0.0))
            for index, person in enumerate(roster):
                rosters.setdefault(person.email, []).append(repo_key)
                pools[(repo_key, person.email)] = _pool(repo_key, adopted=index < cutoff)

        grades = [grade for grade, weight in GRADES for _ in range(weight)]
        by_repo: dict[str, list[PullRequest]] = {}
        for pull_request in pull_requests:
            by_repo.setdefault(pull_request.repository.repo_key, []).append(pull_request)

        midnight = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        sessions = []
        # Twice the window: the dashboard compares against the preceding stretch
        # of equal length, and with only `days` of history every KPI reports an
        # em dash where the change belongs. The earlier half runs lighter, so
        # the comparison reads as a rollout growing rather than as noise.
        for day_offset in range(days * 2, 0, -1):
            day = midnight - timedelta(days=day_offset)
            if day.weekday() >= 5 and rng.random() < 0.75:
                continue
            baseline = day_offset > days
            for person in people:
                # Real usage is bursty: a quiet day, then three sessions between
                # meetings. Exactly one session per person per day makes the
                # sessions column read like an attendance register instead of a
                # measure of how the tool is actually used.
                weights = (30, 36, 24, 10) if baseline else (18, 34, 32, 16)
                for seq in range(rng.choices((0, 1, 2, 3), weights=weights)[0]):
                    started = day + timedelta(hours=rng.randint(8, 16), minutes=rng.randint(0, 59))
                    ended = started + timedelta(minutes=rng.randint(25, 180))
                    who = person.email.split("@")[0]
                    session = Session.objects.create(
                        tenant=tenant,
                        # The sequence number, not just the random suffix: a
                        # person can have three sessions in a day and four
                        # digits of randomness collide across a run often enough
                        # to fail the unique constraint about once per seed. The
                        # random part stays so the id does not read as ordered,
                        # and so the draw count -- and therefore every figure
                        # this seed produces -- is unchanged.
                        session_id=f"demo-{who}-{day.date()}-{rng.randint(1000, 9999)}-{seq}",
                        developer=person.developer,
                        started_at=started,
                        last_seen_at=ended,
                        ended_at=ended,
                        permission_mode="default",
                    )

                    # Chosen per session, not per person: a developer who only
                    # ever touches one repository makes the per-repository view
                    # look like a per-person view wearing a hat.
                    repo_key = rng.choice(rosters[person.email])
                    grade = rng.choice(grades)
                    pull_request = rng.choice(by_repo[repo_key]) if grade else None

                    if grade is not None:
                        SessionInterval.objects.create(
                            tenant=tenant,
                            session=session,
                            seq=0,
                            repo_key=repo_key,
                            branch=pull_request.head_branch if grade != "repo_only" else "main",
                            head_sha=f"{rng.getrandbits(160):040x}",
                            valid_from=started,
                            valid_to=ended,
                        )
                    if grade not in (None, "repo_only"):
                        SessionPRLink.objects.create(
                            tenant=tenant,
                            session=session,
                            pull_request=pull_request,
                            method=grade,
                            confidence=SessionPRLink.CONFIDENCE[grade],
                            window_start=started,
                            window_end=ended,
                        )
                    self._file_touches(tenant, session, repo_key, ended, rng)
                    sessions.append(
                        (
                            session,
                            person,
                            started,
                            ended,
                            rng.choice(pools[(repo_key, person.email)]),
                            baseline,
                        )
                    )

        return sessions

    def _file_touches(self, tenant, session, repo_key: str, ended, rng) -> None:
        """Which files the agent had a hand in, for the agent-touched figure.

        Per (session, path) and not per edit: thirty rewrites of one file carry
        no more information than a count, which is what the model already says.
        """
        paths = REPO_FILES.get(repo_key)
        if not paths:
            return
        for path in rng.sample(paths, min(len(paths), rng.randint(2, 6))):
            SessionFileTouch.objects.create(
                tenant=tenant,
                session=session,
                repo_key=repo_key,
                path=path,
                edit_count=rng.randint(1, 9),
                last_touched_at=ended,
            )

    # -- ClickHouse: the facts ----------------------------------------------

    def _facts(self, tenant, sessions, days: int) -> int:
        from identity import tasks as identity_tasks
        from ingest import tasks as ingest_tasks
        from vcs import tasks as vcs_tasks

        # A demo whose cost came from a hardcoded rate would contradict the one
        # claim the product makes about its own numbers.
        call_command("seed_prices", verbosity=0)
        self._custom_prices(tenant)

        ch = write_client()
        database = settings.CLICKHOUSE_DATABASE
        tenant_id = str(tenant.pk)
        # Append-only tables plus AggregatingMergeTree rollups: without this a
        # second run doubles every total instead of replacing it.
        for table in CH_TABLES:
            # mutations_sync=2: a lightweight DELETE is a mutation, and an
            # unwaited one is still running when the inserts below land -- it
            # then deletes a slice of the rows just written, because they match
            # its predicate too. That silently drops a fifth of the seed and
            # makes the total differ run to run, which is the one thing this
            # command promises not to do.
            ch.command(
                f"DELETE FROM {database}.{table} "  # noqa: S608 -- both names are ours
                "WHERE tenant_id = {tenant_id:String} "
                # Rewriting an AggregatingMergeTree part deserialises every
                # aggregate state in it, which on a laptop-sized ClickHouse is
                # enough to trip the server-wide memory cap and take the
                # process down with it. One thread and a hard per-query ceiling
                # make it slower and survivable; without them a seed of this
                # size OOM-kills the container it is talking to.
                "SETTINGS mutations_sync = 2, max_threads = 1, "
                "max_memory_usage = 200000000, max_bytes_before_external_group_by = 50000000",
                parameters={"tenant_id": tenant_id},
            )

        rng = random.Random(SEED + 1)  # noqa: S311 -- fabricated demo data, not a secret
        self._event_seq = 0
        rows, total, metered = [], 0, 0
        for session, person, started, ended, agent, baseline in sessions:
            tool, provider, model, namespace, _ = agent
            span = max(int((ended - started).total_seconds()), 60)
            # The growth the comparison reports comes from the session-count
            # weights above and nothing else. Thinning requests as well made the
            # demo claim the rollout had tripled in a month, which reads as
            # fabricated rather than impressive.
            for _ in range(max(1, int(rng.randint(8, 40) * INTENSITY))):
                ts = started + timedelta(seconds=rng.randint(0, span))
                # Cache reads dominate the token count and barely move the bill;
                # output is a rounding error in volume and most of the price.
                # Getting that ratio wrong is what makes fabricated telemetry
                # obvious to anyone who has read a real invoice.
                # Sized like real agent traffic on a large-context model:
                # cache reads dominate the count and barely move the bill, cache
                # writes are the expensive part, and output is a rounding error
                # in volume while being most of the price.
                tokens = {
                    "input": rng.randint(5_000, 40_000),
                    "output": rng.randint(400, 6_000),
                    "cache_read": rng.randint(40_000, 420_000),
                    "cache_creation": rng.randint(25_000, 230_000),
                }
                derived, _ = cost_micros(provider, model, tokens, ts.date(), namespace)
                # Only the reported window counts towards the headline; the
                # earlier half exists to give it something to be compared with.
                if not baseline:
                    total += derived
                    # What the overview leads with: a seat has already paid for
                    # its tokens, so pricing them yields a saving and not a bill.
                    if person.billing_mode != "subscription":
                        metered += derived
                rows.append(
                    self._event(
                        tenant_id,
                        ts,
                        f"{tool}.api_request",
                        session,
                        person,
                        derived,
                        tool,
                        {
                            "model": model,
                            "input_tokens": str(tokens["input"]),
                            "output_tokens": str(tokens["output"]),
                            "cache_read_tokens": str(tokens["cache_read"]),
                            "cache_creation_tokens": str(tokens["cache_creation"]),
                            "duration_ms": str(rng.randint(700, 32_000)),
                            "query_source": rng.choice(["user", "user", "agent"]),
                            # The CLI's own estimate. Kept for reconciliation and
                            # never displayed, so it is deliberately not `derived`.
                            "cost_usd_micros": str(int(derived * rng.uniform(0.88, 1.14))),
                            "app.entrypoint": "cli",
                            "terminal.type": "iTerm.app",
                        },
                        person.billing_mode,
                    )
                )

            for _ in range(rng.randint(4, 18)):
                ts = started + timedelta(seconds=rng.randint(0, span))
                rows.append(
                    self._event(
                        tenant_id,
                        ts,
                        f"{tool}.tool_decision",
                        session,
                        person,
                        0,
                        tool,
                        {
                            "tool_name": rng.choice(TOOLS),
                            "decision": "accept" if rng.random() < 0.82 else "reject",
                            "source": "user_permanent",
                        },
                        person.billing_mode,
                    )
                )

        for start in range(0, len(rows), 10_000):
            ch.insert(
                "event_raw",
                rows[start : start + 10_000],
                column_names=EVENT_COLUMNS,
                database=database,
            )

        # Two days of slack: the mirror's cutoff is measured from now, and the
        # oldest session starts in the morning of the oldest day. Miss it and
        # its requests join to no interval and report as unattributed.
        window = (days * 2 + 2) * 24 * 60
        ingest_tasks.mirror_session_intervals(minutes=window, ch=ch, database=database)
        vcs_tasks.mirror_pr_links(minutes=window, ch=ch, database=database)
        identity_tasks.mirror_accounts(ch=ch, database=database)
        identity_tasks.mirror_enrollments(ch=ch, database=database)

        # The PR, repo and coverage grains only exist after attribution, so they
        # are flattened here rather than by a materialised view.
        end = timezone.now().date()
        # Rebuilt in chunks. The ASOF join that places every request on the
        # session timeline holds a window's requests and intervals in memory at
        # once, and two months of them does not fit in a laptop-sized
        # ClickHouse -- it does not degrade, it takes the server down. The
        # rollups are delete-then-insert per day range, so a sequence of chunks
        # lands exactly what one pass would.
        step = timedelta(days=15)
        cursor = end - timedelta(days=days * 2 + 1)
        while cursor <= end:
            stop = min(cursor + step - timedelta(days=1), end)
            rebuild(ch, tenant_id, cursor, stop, database=database)
            cursor = stop + timedelta(days=1)
        return total, metered

    def _custom_prices(self, tenant) -> None:
        """Acme's own Bedrock rates, scoped to Acme.

        An in-house agent has no published price, so a global row would be us
        inventing one on a vendor's behalf. A namespaced row is the honest
        shape and the one the product already supports: this is what this
        customer pays, and it beats the public book for them and nobody else.
        """
        for model, rates in CUSTOM_PRICES.items():
            for token_type, micros in rates.items():
                ModelPrice.objects.update_or_create(
                    provider="bedrock",
                    namespace=tenant.slug,
                    model=model,
                    token_type=token_type,
                    variant="",
                    valid_from=date(2024, 1, 1),
                    defaults={"usd_micros_per_million_tokens": micros, "valid_to": None},
                )

    def _event(
        self, tenant_id, ts, name, session, person, derived, tool, attributes, billing_mode
    ) -> list:
        # Deterministic per seed run: same inputs, same uid, so a re-seed
        # replaces rows instead of racing them, exactly like a replayed batch.
        self._event_seq = getattr(self, "_event_seq", 0) + 1
        event_uid = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"tokenomics-demo|{tenant_id}|{session.session_id}|{ts.isoformat()}|{name}|{self._event_seq}",
        )
        return [
            tenant_id,
            ts.astimezone(UTC).replace(tzinfo=None),
            name,
            session.session_id,
            person.email,
            person.team.external_id,
            str(person.identity.pk),
            tool,
            "2.1.0",
            derived,
            event_uid,
            attributes,
            {"department": person.team.name, "cost_center": person.team.cost_center},
            billing_mode,
        ]
