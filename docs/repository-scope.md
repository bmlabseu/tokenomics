# Repositories we do not collect

Developers use one machine for company work and their own projects, and the
ingest key does not stop at the office door. This is how a repository outside
the organisation's own stays out of the pipeline — and, just as importantly,
how refusing it avoids moving someone's private spend onto a colleague's pull
request.

## Why this is cheap, and where the boundary goes

The two ingest streams disclose very different things.

| Stream | Carries | Says what someone works on? |
|---|---|---|
| OTLP — `/v1/metrics`, `/v1/logs` | session id, developer, model, tokens, cost | **No** |
| Hook — `/api/v1/ingest/session-context` | repo key, branch, head SHA, file paths, line ranges, commit SHAs | **Yes — all of it** |

`fact_api_request` has no `repo_key` column. Cost arrives carrying a session id
and nothing else; the repository is attached at *query* time by the ASOF join
to `session_interval`. So the cost firehose cannot name a repository and does
not need filtering, and every row that does name one comes from
`agent/hooks/cc_context.py` — code we control, running on the developer's
machine before anything is sent.

That is the whole boundary, and it is why this needs no local collector daemon,
no quarantine table, and no second request per laptop.

## The three categories

| Category | Key | Default |
|---|---|---|
| Organisation | a remote the tenant demonstrably owns | collected |
| Local | no remote at all, `rootcommit:<sha>` | refused |
| Unknown | a remote nobody connected, `github.com/someone/thing` | refused |

A `rootcommit:` key could as easily be a side project as a company repository
not pushed yet, and nothing in the key tells them apart. An unconnected remote
names a repository outright, which is the worse of the two.

"The tenant demonstrably owns it" resolves, in `vcs/scoping.py`, to:

1. `host/owner` matches a repository a webhook has already reported, or
2. the key matches a glob in `DataPolicy.repo_allow`.

Owners are derived from `Repository` rows, so connecting a VCS app is all it
takes; `repo_allow` is the manual escape hatch for a repository with no pull
request yet, and for a fork whose owner is a person rather than the org.

**The unknown-remote rule stays off until one of those two exists.** Before
anything has said which remotes are the organisation's, every remote in the
world is equally unknown, and filtering on that would empty the product on the
customer's first day rather than protect anyone. `repo_filter_enforcing` on the
policy endpoint reports which state a tenant is in. The local rule needs no such
guard — `rootcommit:` is decidable from the key alone.

## Two gates, and only one of them is the control

**On the laptop.** `repo_in_scope()` classifies the repository before a record
is spooled. A side project's name, branch and paths never leave the machine,
which is a better answer to "what do you collect about me" than any amount of
server-side deletion — and the honest one to give a works council.

**On the server.** `SessionContextView._apply` re-derives the same verdict for
every record that names a repository. A laptop's policy cache can be an hour
stale, a release behind, or edited by the developer holding it.

The trust runs one way: **a client may narrow, never widen.** A record marked
`repo_scope: "unscoped"` is taken at its word, because declining to say where
you are is a refusal that is the client's to make. A record naming a repository
is always re-checked.

## Why an out-of-scope stretch is a row, not an omission

This is the part that is easy to get wrong, and wrong silently.

Cost is placed on the session timeline by an ASOF join, which takes the latest
interval at or before each request. If the hook simply said nothing when a
developer switched to their side project, the company repository's interval
would still be the latest one at or before every request that followed — so the
side project's spend would be attributed to whatever they had open before they
left, and to its pull request.

So an out-of-scope stretch writes a `session_interval` row keyed
`__unscoped__`, with no branch, no head SHA and no paths. Downstream:

- it never appears in a list of repositories, for any role, and
  `Scope.repo_visible` refuses it at the detail endpoints;
- its cost bins as `__unallocated__` and reports as **unattributed** in the
  coverage panel, so the totals still add up. An organisation that turns this
  on is told what it can no longer see, rather than watching a total quietly
  shrink.

`backend/tests/test_repo_scoping_clickhouse.py` is the proof, including the
worst case — a commit-SHA link, whose window spans the whole session.

## Distributing the policy without a request

The policy rides the 202 from the ingest endpoint the hook already POSTs to:

```json
{"accepted": 12, "rejected": 0, "filtered": 3,
 "policy": {"collect_local_repos": false, "collect_unknown_repos": false,
            "repo_owners": ["github.com/acme"], "repo_allow": [], "enforcing": true}}
```

The hook caches it to `~/.claude/tokenomics/repo-policy.json`. A fetch endpoint of its
own would be one more request per machine per hour to learn something that
changes twice a year, and one more thing to fail when the network is bad.

**Owners, never repository names.** `github.com/acme` is something the
developer holding the key already knows. What the organisation has under it is
not, and the hook does not need it to classify.

Before a machine has ever reached the backend, `TOKENOMICS_REPO_ALLOW`,
`TOKENOMICS_COLLECT_LOCAL_REPOS` and `TOKENOMICS_COLLECT_UNKNOWN_REPOS` from managed
settings decide. The onboarding snippet renders these from the tenant's real
repository owners, so the file a customer copies is already correct for them.
With neither a cached policy nor an env rule, the hook collects everything and
lets the server decide: a laptop that cannot ask must not quietly stop
measuring.

## Who can change it

**Data policy** in the sidebar, or `PATCH /api/v1/orgs/{slug}/settings/policy`.

The page is readable by every member, deliberately: someone whose own numbers
are suppressed should be able to read the rule that suppressed them without
asking an admin. A control they cannot move is shown locked with the reason,
because a disabled switch that says nothing reads as a broken product rather
than as a missing role. Those reasons are the strings `CanChangePolicy` itself
answers with — `web/src/lib/policyPermissions.ts` mirrors the rule, and is a
rendering hint rather than a control: every switch is checked again on arrival,
so a stale page that offers one it should not gets a 403 rather than a quiet
success.

| Change | Who |
|---|---|
| `collect_local_repos` / `collect_unknown_repos` → `false` | owner or **admin** |
| the same → `true` | owner only |
| `repo_allow` | owner only |

Every other field on `DataPolicy` is owner-only in both directions, for the
reason `Membership.can_change_policy` gives: administering the product and
widening what it reports about people are deliberately different powers.

The repository filter is the one field where that rule needs a direction rather
than a gate. Turning collection *off* is the urgent direction — an admin who
finds the pipeline recording their colleagues' side projects should be able to
stop it in the next thirty seconds, not when whoever holds the owner seat is
back from leave. Turning it back on widens what the product records about
people, which is exactly what the owner gate is for. `repo_allow` is owner-only
in both directions, since adding a pattern only ever includes more.

## Upgrading an existing tenant

Migration `tenants/0009` switches the filter **on** (collect everything) for
every tenant that already exists, and leaves the safer default for new ones. A
customer running today is collecting every repository their developers open,
and a deploy that silently narrows that would change every repository panel
they look at tomorrow — fewer rows, lower totals, no explanation anywhere.

A solo tenant gets both switched on at creation: for a tenant of one there is
no company-versus-private line to draw, and their local checkouts are the
product.

## What this does not do

It does not reduce OTLP request volume. Claude Code's exporter is configured by
environment at process start, and the only way to stop those bytes leaving the
machine is a local collector — a daemon on every laptop that silently loses
telemetry when it dies, which is the failure mode invariant 13 exists to
prevent. The export interval (`OTEL_METRIC_EXPORT_INTERVAL`) is a far bigger
lever on request rate than repository filtering could ever be. Treat this as a
privacy control and the interval as the scaling control.

It does reduce the hook stream substantially: `should_emit` suppresses records
carrying no new information, and a stripped record's state never changes, so a
session spent entirely out of scope sends roughly three records instead of one
per tool call.

## Edge cases worth knowing

- **Forks.** `github.com/dev/acme-billing` is real work and fails an owner
  match. Add a `repo_allow` pattern, or accept it as unscoped.
- **A new company repository not yet pushed.** Indistinguishable from a side
  project, so it is refused, and joins retroactively once it has a remote.
- **No git repository at all.** Unchanged: no repo key, no interval, and the
  spend was already unattributed.
- **Reclassification is one-way.** What was refused was never stored, so
  turning the filter off does not backfill.
