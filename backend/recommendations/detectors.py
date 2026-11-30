"""Recommendation detectors: read-only signals over a tenant's own rollups.

Grain discipline is a correctness property, not a style choice. Every detector
here reports at org, team, repo, model or seat grain and never resolves a
`developer_id`. CLAUDE.md invariant 8 says suppression happens in SQL; the SQL
below has nothing to suppress, because it never identifies a person. That is
what lets this app skip `DataPolicy`/`Scope` entirely -- see `models.py`'s
module docstring.

`BASIS` is the one place the honesty vocabulary lives, so it cannot drift
between detectors:

- `basis`: `measured` (an observed fact -- a model has no price, a day's
  spend crossed its own trailing mean) or `estimated` (a modelled saving
  nobody has banked yet, built on a documented, named coefficient).
- `default_status`: `open` (actionable -- shown for an admin to acknowledge
  or dismiss) or `informational` (nothing to click; shown for awareness only,
  and never reachable through the status-change API). `engine.evaluate`
  enforces this for every fresh candidate, so a detector cannot accidentally
  make an unactionable finding look actionable.

Every detector that returns `estimated` savings also has a `REMEASURE` entry:
a function the realized-savings loop (`measure.py`) calls with the *same*
subject over a *later* window, to see whether the modelled saving actually
happened. It is the same computation the detector itself used to size the
recommendation -- CLAUDE.md's "never cross signals" for this feature means
literally that: a cache_bloat recommendation is only ever re-measured by
recomputing cache_bloat's own formula, never by looking at a different
detector's numbers for the same subject.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from analytics import spend as analytics_spend
from analytics.guard import TenantQuery
from analytics.queries import Metric, Window, seat_covered_by_developer
from pricing import lookup as pricing_lookup
from pricing.models import UnpricedModel
from recommendations.models import Recommendation

SubjectKind = Recommendation.SubjectKind


@dataclass(frozen=True)
class Basis:
    basis: str
    default_status: str
    rationale: str


BASIS: dict[str, Basis] = {
    "unpriced_models": Basis(
        Recommendation.Basis.MEASURED,
        Recommendation.Status.INFORMATIONAL,
        "A model with no price row is a measured fact, not a modelled saving. "
        "There is nothing to act on beyond pricing the model, so this stays "
        "informational rather than something an admin can dismiss as noise.",
    ),
    "cache_bloat": Basis(
        Recommendation.Basis.ESTIMATED,
        Recommendation.Status.OPEN,
        "The saving assumes switching to a stable cache key roughly halves "
        "creation writes -- a documented 0.5 coefficient (CACHE_BLOAT_COEFFICIENT "
        "below), not a measurement of this tenant's own workload.",
    ),
    "cost_outlier": Basis(
        Recommendation.Basis.MEASURED,
        Recommendation.Status.INFORMATIONAL,
        "A day's spend crossing 2x its own trailing mean is measured directly "
        "from the rollup. There is no saving to size until a human decides the "
        "spike was unwanted, which is what the BudgetRule deep-link is for.",
    ),
    "model_mix": Basis(
        Recommendation.Basis.ESTIMATED,
        Recommendation.Status.OPEN,
        "The saving assumes a cheaper model would have produced an equivalent "
        "result for a trivial, tool-free turn -- an assumption about output "
        "quality this detector cannot verify, only the rate ratio.",
    ),
    "context_heavy": Basis(
        Recommendation.Basis.ESTIMATED,
        Recommendation.Status.INFORMATIONAL,
        "A sustained high input:output ratio has no computable saving -- there "
        "is no cheaper-model or cache substitution to price it against -- so "
        "this is auto-downgraded to informational the moment it is created.",
    ),
    "idle_seats": Basis(
        Recommendation.Basis.MEASURED,
        Recommendation.Status.OPEN,
        "Idle seat money is `analytics.spend.seat_ledger`'s own measured "
        "figure, called here rather than re-derived -- CLAUDE.md is explicit "
        "that idle-seat SQL has exactly one owner.",
    ),
}

# Switching a hot path to a stable cache key does not eliminate creation
# writes -- prompts still change -- so a detector that assumed 100% recovery
# would be a fantasy. Ported from codeburn's own cache-bloat heuristic
# (see NOTICE/LICENSING.md) with the same conservative half-credit.
CACHE_BLOAT_COEFFICIENT = 0.5

# A repo-day's cost has to clear its own trailing mean by this multiple, and
# that mean has to be positive, before a single measured spike is worth a row.
COST_OUTLIER_MULTIPLIER = 2.0
COST_OUTLIER_LOOKBACK_DAYS = 60

# A team/model's input:output ratio has to exceed 25:1 on at least this many
# distinct days in the window before it is "sustained" rather than one busy
# afternoon of pasting a large file in.
CONTEXT_HEAVY_RATIO = 25.0
CONTEXT_HEAVY_MIN_DAYS = 7

# A trivial, tool-free turn: little enough output that a cheaper model
# plausibly would have done the same job, ported from codeburn's "worth
# reviewing" heuristic for model choice on simple turns.
MODEL_MIX_MAX_OUTPUT_TOKENS = 500


@dataclass(frozen=True)
class Candidate:
    """One detector's finding, before it becomes a `Recommendation` row.

    `status` is `None` unless the detector has an opinion different from its
    own `BASIS` default -- in practice no detector below overrides it, since
    `engine.evaluate` enforces the informational/open split from `BASIS`
    itself.
    """

    kind: str
    subject_kind: str
    subject_key: str
    window_start: date
    window_end: date
    estimated_savings_micros: int
    evidence: dict
    status: str | None = None


def _provider_of(model: str) -> str:
    """Best-effort provider from the model string alone.

    `fact_api_request` carries no provider column outside the per-session
    rollup (see `analytics.sessions`'s comment on the same gap), so a detector
    that needs a rate for an arbitrary observed model has to guess from its
    name -- the same three-way split Feature 5's local readers use, and for
    the same reason. This only ever feeds a savings *estimate*; a real
    invoiced cost never goes through it.
    """
    lowered = model.lower()
    if lowered.startswith("claude"):
        return "anthropic"
    if lowered.startswith(("gpt-", "o1", "o3", "o4", "gpt4", "gpt5")):
        return "openai"
    if lowered.startswith("gemini"):
        return "google"
    return "anthropic"


def _quantize(value: int) -> int:
    """Round an estimate to ~2 significant figures.

    `fingerprint` hashes this rather than the raw estimate so a detector
    re-run that finds the same underlying condition, with a slightly
    different number because a day rolled off the window, updates the
    existing row instead of minting a new one every single day.
    """
    if value <= 0:
        return 0
    digits = len(str(value))
    magnitude = 10 ** max(0, digits - 2)
    return (value // magnitude) * magnitude


def fingerprint(
    kind: str, subject_kind: str, subject_key: str, estimated_savings_micros: int
) -> str:
    raw = f"{kind}:{subject_kind}:{subject_key}:{_quantize(estimated_savings_micros)}"
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------------------------------------------------------------------------
# 1. unpriced_models -- measured, informational
# ---------------------------------------------------------------------------

_OBSERVED_MODELS_SQL = """
SELECT DISTINCT model
FROM agg_team_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND model != ''
"""


def _observed_models(tenant_id: str, start: date, end: date) -> set[str]:
    rows = TenantQuery(tenant_id).run(_OBSERVED_MODELS_SQL, {"start": start, "end": end})
    return {row["model"] for row in rows}


def detect_unpriced_models(tenant_id: str, window: Window) -> list[Candidate]:
    observed = _observed_models(tenant_id, window.start, window.end)
    if not observed:
        return []

    candidates = []
    for row in UnpricedModel.objects.filter(model__in=observed, resolved_at__isnull=True):
        candidates.append(
            Candidate(
                kind="unpriced_models",
                subject_kind=SubjectKind.MODEL,
                subject_key=row.model,
                window_start=window.start,
                window_end=window.end,
                estimated_savings_micros=0,
                evidence={
                    "provider": row.provider,
                    "lookup_count": Metric(row.lookup_count, "count").as_dict(),
                    "first_seen_at": row.first_seen_at.isoformat(),
                },
            )
        )
    return candidates


# ---------------------------------------------------------------------------
# 2. cache_bloat -- estimated, open
# ---------------------------------------------------------------------------

_CACHE_BLOAT_SQL = """
SELECT
    team_id,
    model,
    sumMerge(cache_read_tokens)       AS cache_read_tokens,
    sumMerge(cache_creation_tokens)   AS cache_creation_tokens,
    sumMerge(cost_usd_derived_micros) AS cost_usd_derived_micros
FROM agg_team_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND team_id != ''
GROUP BY team_id, model
"""


def _cache_bloat_by_team(tenant_id: str, start: date, end: date) -> dict[str, dict]:
    rows = TenantQuery(tenant_id).run(_CACHE_BLOAT_SQL, {"start": start, "end": end})
    by_team: dict[str, dict] = {}
    for row in rows:
        team = by_team.setdefault(
            row["team_id"],
            {"cache_read": 0, "cache_creation": 0, "team_cost": 0, "creation_cost": 0},
        )
        creation_tokens = int(row["cache_creation_tokens"])
        team["cache_read"] += int(row["cache_read_tokens"])
        team["cache_creation"] += creation_tokens
        team["team_cost"] += int(row["cost_usd_derived_micros"])
        if creation_tokens:
            rate = pricing_lookup.price_for(
                _provider_of(row["model"]), row["model"], "cache_creation", end
            )
            if rate is not None:
                team["creation_cost"] += (creation_tokens * rate) // 1_000_000
    return by_team


def _cache_bloat_savings(team: dict) -> int:
    if team["team_cost"] <= 0 or team["creation_cost"] <= 0:
        return 0
    if team["cache_read"] >= 2 * team["cache_creation"]:
        return 0
    if team["creation_cost"] <= team["team_cost"] * 0.10:
        return 0
    return round(team["creation_cost"] * CACHE_BLOAT_COEFFICIENT)


def detect_cache_bloat(tenant_id: str, window: Window) -> list[Candidate]:
    by_team = _cache_bloat_by_team(tenant_id, window.start, window.end)
    candidates = []
    for team_id, team in by_team.items():
        savings = _cache_bloat_savings(team)
        if savings <= 0:
            continue
        candidates.append(
            Candidate(
                kind="cache_bloat",
                subject_kind=SubjectKind.TEAM,
                subject_key=team_id,
                window_start=window.start,
                window_end=window.end,
                estimated_savings_micros=savings,
                evidence={
                    "cache_read_tokens": Metric(team["cache_read"], "tokens").as_dict(),
                    "cache_creation_tokens": Metric(team["cache_creation"], "tokens").as_dict(),
                    "creation_cost_micros": Metric(
                        team["creation_cost"], "usd_micros", estimated=True
                    ).as_dict(),
                    "team_cost_micros": Metric(
                        team["team_cost"], "usd_micros", estimated=True
                    ).as_dict(),
                    "coefficient": CACHE_BLOAT_COEFFICIENT,
                },
            )
        )
    return candidates


def _remeasure_cache_bloat(tenant_id: str, subject_key: str, start: date, end: date) -> int | None:
    by_team = _cache_bloat_by_team(tenant_id, start, end)
    team = by_team.get(subject_key)
    if team is None or team["team_cost"] <= 0:
        # The team is no longer observed at all in the measured window --
        # distinct from "still there and the bloat resolved to zero".
        return None
    return _cache_bloat_savings(team)


# ---------------------------------------------------------------------------
# 3. cost_outlier -- measured, informational
# ---------------------------------------------------------------------------

# One SQL window over the tenant's full repo/day history in the lookback
# range, never re-run per repo: invariant 12's spirit applied to a trailing
# mean -- computing it repo-by-repo in Python would risk a different repo's
# window boundary drifting from this one's.
_COST_OUTLIER_SQL = """
SELECT repo_key, day, cost, trailing_mean
FROM (
    SELECT
        repo_key,
        day,
        cost,
        avg(cost) OVER (
            PARTITION BY repo_key ORDER BY day
            ROWS BETWEEN 30 PRECEDING AND 1 PRECEDING
        ) AS trailing_mean
    FROM (
        SELECT repo_key, day, sumMerge(cost_usd_derived_micros) AS cost
        FROM agg_repo_developer_daily
        WHERE tenant_id = {tenant_id:String}
          AND day BETWEEN {lookback_start:Date} AND {end:Date}
          AND repo_key != ''
        GROUP BY repo_key, day
    )
)
WHERE day BETWEEN {start:Date} AND {end:Date}
  AND trailing_mean > 0
  AND cost > trailing_mean * {multiplier:Float64}
ORDER BY repo_key, day
"""


def detect_cost_outlier(tenant_id: str, window: Window) -> list[Candidate]:
    lookback_start = window.start - timedelta(days=COST_OUTLIER_LOOKBACK_DAYS)
    rows = TenantQuery(tenant_id).run(
        _COST_OUTLIER_SQL,
        {
            "lookback_start": lookback_start,
            "start": window.start,
            "end": window.end,
            "multiplier": COST_OUTLIER_MULTIPLIER,
        },
    )
    # Rows arrive ordered by (repo_key, day); the last row per repo is its
    # most recent flagged day, which is what a fresh evaluation should surface.
    latest_by_repo: dict[str, dict] = {row["repo_key"]: row for row in rows}

    candidates = []
    for repo_key, row in latest_by_repo.items():
        candidates.append(
            Candidate(
                kind="cost_outlier",
                subject_kind=SubjectKind.REPO,
                subject_key=repo_key,
                window_start=row["day"],
                window_end=row["day"],
                estimated_savings_micros=0,
                evidence={
                    "day_cost_micros": Metric(
                        int(row["cost"]), "usd_micros", estimated=True
                    ).as_dict(),
                    "trailing_mean_micros": Metric(
                        round(row["trailing_mean"]), "usd_micros", estimated=True
                    ).as_dict(),
                    "hint": "Consider a BudgetRule for this repository.",
                },
            )
        )
    return candidates


# ---------------------------------------------------------------------------
# 4. model_mix -- estimated, open (org grain)
# ---------------------------------------------------------------------------

_MODEL_MIX_SESSIONS_SQL = """
SELECT
    sess.session_id               AS session_id,
    sess.model                    AS model,
    sess.output_tokens            AS output_tokens,
    sess.cost_usd_derived_micros  AS cost_usd_derived_micros
FROM (
    SELECT
        session_id,
        any(model)                      AS model,
        sum(output_tokens)               AS output_tokens,
        sum(cost_usd_derived_micros)     AS cost_usd_derived_micros
    FROM v_fact_billable(tenant_id = {tenant_id:String})
    WHERE tenant_id = {tenant_id:String}
      AND toDate(ts) BETWEEN {start:Date} AND {end:Date}
      AND subject_type = 'person'
    GROUP BY session_id
) AS sess
LEFT JOIN (
    SELECT session_id, count() AS tool_calls
    FROM (
        SELECT DISTINCT session_id, tool, call_id
        FROM agg_session_tool_call
        WHERE tenant_id = {tenant_id:String}
    )
    GROUP BY session_id
) AS tc ON tc.session_id = sess.session_id
WHERE sess.output_tokens > 0
  AND sess.output_tokens < {max_output:UInt32}
  AND coalesce(tc.tool_calls, 0) = 0
"""


def _model_mix_result(tenant_id: str, start: date, end: date) -> dict | None:
    trivial_rows = TenantQuery(tenant_id).run(
        _MODEL_MIX_SESSIONS_SQL,
        {"start": start, "end": end, "max_output": MODEL_MIX_MAX_OUTPUT_TOKENS},
    )
    if not trivial_rows:
        return None

    cost_by_model: dict[str, int] = {}
    sessions_by_model: dict[str, int] = {}
    for row in trivial_rows:
        model = row["model"]
        cost_by_model[model] = cost_by_model.get(model, 0) + int(row["cost_usd_derived_micros"])
        sessions_by_model[model] = sessions_by_model.get(model, 0) + 1

    observed = _observed_models(tenant_id, start, end) | set(cost_by_model)
    rates: dict[str, int] = {}
    for model in observed:
        rate = pricing_lookup.price_for(_provider_of(model), model, "output", end)
        if rate is not None:
            rates[model] = rate
    if not rates:
        return None

    priced_trivial_models = [m for m in cost_by_model if m in rates]
    if not priced_trivial_models:
        return None
    top_model = max(priced_trivial_models, key=lambda m: rates[m])
    top_rate = rates[top_model]

    cheaper = {m: r for m, r in rates.items() if m != top_model and r < top_rate}
    if not cheaper:
        return None
    alt_model = min(cheaper, key=cheaper.get)
    alt_rate = cheaper[alt_model]

    top_cost = cost_by_model.get(top_model, 0)
    savings = max(0, round(top_cost * (1 - alt_rate / top_rate)))
    return {
        "top_model": top_model,
        "alt_model": alt_model,
        "top_cost": top_cost,
        "sessions": sessions_by_model.get(top_model, 0),
        "savings": savings,
    }


def detect_model_mix(tenant_id: str, window: Window) -> list[Candidate]:
    result = _model_mix_result(tenant_id, window.start, window.end)
    if not result or result["savings"] <= 0:
        return []
    return [
        Candidate(
            kind="model_mix",
            subject_kind=SubjectKind.ORG,
            subject_key="",
            window_start=window.start,
            window_end=window.end,
            estimated_savings_micros=result["savings"],
            evidence={
                "top_model": result["top_model"],
                "alternative_model": result["alt_model"],
                "sessions": Metric(result["sessions"], "count").as_dict(),
                "top_model_cost_micros": Metric(
                    result["top_cost"], "usd_micros", estimated=True
                ).as_dict(),
            },
        )
    ]


def _remeasure_model_mix(tenant_id: str, subject_key: str, start: date, end: date) -> int | None:
    result = _model_mix_result(tenant_id, start, end)
    if result is None:
        # No trivial, tool-free sessions at all in the measured window -- not
        # the same as "the mix improved", so this is not measurable rather
        # than a claimed 100% saving.
        return None
    return result["savings"]


# ---------------------------------------------------------------------------
# 5. context_heavy -- estimated, auto-informational (team grain)
# ---------------------------------------------------------------------------

_CONTEXT_HEAVY_SQL = """
SELECT
    team_id,
    model,
    day,
    sumMerge(input_tokens)  AS input_tokens,
    sumMerge(output_tokens) AS output_tokens
FROM agg_team_daily
WHERE tenant_id = {tenant_id:String}
  AND day BETWEEN {start:Date} AND {end:Date}
  AND team_id != ''
GROUP BY team_id, model, day
"""


def detect_context_heavy(tenant_id: str, window: Window) -> list[Candidate]:
    rows = TenantQuery(tenant_id).run(
        _CONTEXT_HEAVY_SQL, {"start": window.start, "end": window.end}
    )

    heavy_days: dict[tuple[str, str], int] = {}
    for row in rows:
        output = int(row["output_tokens"])
        input_tokens = int(row["input_tokens"])
        if output > 0 and input_tokens / output > CONTEXT_HEAVY_RATIO:
            key = (row["team_id"], row["model"])
            heavy_days[key] = heavy_days.get(key, 0) + 1

    # One recommendation per team: the model with the most heavy days stands
    # in as the evidence, rather than one row per (team, model) pair, which
    # would let a team accumulate a recommendation per model it ever tried.
    best_per_team: dict[str, tuple[str, int]] = {}
    for (team_id, model), days in heavy_days.items():
        if days < CONTEXT_HEAVY_MIN_DAYS:
            continue
        current = best_per_team.get(team_id)
        if current is None or days > current[1]:
            best_per_team[team_id] = (model, days)

    return [
        Candidate(
            kind="context_heavy",
            subject_kind=SubjectKind.TEAM,
            subject_key=team_id,
            window_start=window.start,
            window_end=window.end,
            estimated_savings_micros=0,
            evidence={
                "model": model,
                "heavy_days": Metric(days, "count").as_dict(),
                "ratio_threshold": CONTEXT_HEAVY_RATIO,
                "hint": (
                    "Sustained high input:output ratio; no cheaper-model or "
                    "cache substitution to price against it."
                ),
            },
        )
        for team_id, (model, days) in best_per_team.items()
    ]


# ---------------------------------------------------------------------------
# 6. idle_seats -- measured, open (one org-grain row)
# ---------------------------------------------------------------------------


def _idle_seats_micros(tenant_id: str, start: date, end: date) -> int:
    """Reuses `analytics.spend`'s own idle-seat machinery rather than
    re-deriving it -- see this module's docstring and `BASIS["idle_seats"]`.
    """
    window = Window(tenant_id=tenant_id, start=start, end=end)
    at_api_rates = seat_covered_by_developer(window)
    ledger = analytics_spend.seat_ledger(tenant_id, start, end, at_api_rates)
    return ledger.idle_micros, ledger


def detect_idle_seats(tenant_id: str, window: Window) -> list[Candidate]:
    idle_micros, ledger = _idle_seats_micros(tenant_id, window.start, window.end)
    if idle_micros <= 0:
        return []
    return [
        Candidate(
            kind="idle_seats",
            subject_kind=SubjectKind.SEAT,
            subject_key="",
            window_start=window.start,
            window_end=window.end,
            estimated_savings_micros=idle_micros,
            evidence={
                "idle_micros": Metric(idle_micros, "usd_micros").as_dict(),
                "seat_count": Metric(len(ledger.seats) + ledger.withheld_seats, "count").as_dict(),
                "withheld_seats": Metric(ledger.withheld_seats, "count").as_dict(),
                "hint": "See /seats for the per-seat breakdown.",
            },
        )
    ]


def _remeasure_idle_seats(tenant_id: str, subject_key: str, start: date, end: date) -> int | None:
    # `idle_seats` is `measured`, not modelled: an org with no seats at all in
    # the measured window has a real, measured idle total of zero, which is
    # different from "not measurable" -- so this never returns None.
    idle_micros, _ledger = _idle_seats_micros(tenant_id, start, end)
    return idle_micros


# ---------------------------------------------------------------------------
# Registries read by engine.py and measure.py
# ---------------------------------------------------------------------------

DETECTORS: dict[str, Callable[[str, Window], list[Candidate]]] = {
    "unpriced_models": detect_unpriced_models,
    "cache_bloat": detect_cache_bloat,
    "cost_outlier": detect_cost_outlier,
    "model_mix": detect_model_mix,
    "context_heavy": detect_context_heavy,
    "idle_seats": detect_idle_seats,
}

# Only the `open`-status, `estimated`-or-measured-but-actionable kinds are
# ever re-measured -- the `informational` kinds (unpriced_models,
# cost_outlier, context_heavy) never reach `measure.measure`'s query in the
# first place, since that query filters on status open/acknowledged.
REMEASURE: dict[str, Callable[[str, str, date, date], int | None]] = {
    "cache_bloat": _remeasure_cache_bloat,
    "model_mix": _remeasure_model_mix,
    "idle_seats": _remeasure_idle_seats,
}
