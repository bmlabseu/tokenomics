"""Fills the derived columns on a decoded event before it reaches ClickHouse.

Cost in particular cannot be computed by a materialised view, because prices
live in Postgres. If nothing fills it here, every cost panel reads zero.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from django.core.cache import cache

logger = logging.getLogger(__name__)

DEVELOPER_CACHE_TTL = 600

# Maps our token-type names onto the attributes Claude Code emits.
#
# `cache_creation_tokens` is the vendor's total across both cache-write
# durations -- see TokenType.CACHE_CREATION's docstring -- and stays that way
# on the wire and in ClickHouse even now that `cache_creation_1h_tokens` exists:
# it is not an additional count but a breakout of how much of that total was
# billed at the 1-hour rate. See `enrich_event`'s `pricing_tokens` split for
# where that distinction is applied; `token_counts` itself just reads both
# attributes at face value.
TOKEN_ATTRIBUTES = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_read": "cache_read_tokens",
    "cache_creation": "cache_creation_tokens",
    "cache_creation_1h": "cache_creation_1h_tokens",
}

# Only Codex, Gemini and OpenCode emit reasoning tokens; Claude Code does not.
REASONING_ATTRIBUTES = ("reasoning_tokens", "output_reasoning_tokens")

# "goose." routes the one event otlp.dialects.goose.GooseDialect ever
# produces (goose.api_request, from the stream_response_from_provider trace
# span -- see that module's docstring). Goose's own goose.*-prefixed log
# events and metrics (session_starts, session_tokens, ...) carry only
# session-wide counters with no model or provider, so they land here too
# (this map has no way to distinguish an event source once decoded) but
# never hit the `.api_request` suffix `enrich_event` prices on below, and are
# stored cost-free rather than dropped -- more visibility than a total
# rejection, not a pricing claim.
TOOL_BY_EVENT_PREFIX = {
    "claude_code.": "claude_code",
    "codex.": "codex",
    "opencode.": "opencode",
    "copilot_chat.": "copilot",
    "cursor.": "cursor",
    "gemini_cli.": "gemini_cli",
    "qwen-code.": "qwen_code",
    "dsh.": "dsh",
    "reasonix.": "reasonix",
    "kimi_cli.": "kimi_cli",
    "goose.": "goose",
}

# The fallback when an event carries no `provider` attribute of its own.
# OpenCode is genuinely multi-model -- it has no single default -- so it maps
# to "", which `normalise_provider`'s caller treats as "unpriced until the
# event says otherwise" rather than a guess.
#
# "goose" has no entry at all, deliberately -- not even OpenCode's explicit
# "". Every real Goose export captured so far (test_goose_container.py) puts
# `gen_ai.provider.name` on the span itself, and `GooseDialect.normalise`
# always copies it into the event's own `provider` attribute, so
# `derived_cost_micros`'s "event's own provider wins" branch is the only one
# that has ever had anything to read. A fallback here would only ever fire
# for a Goose export with no provider on the span at all, which has not been
# observed and is not worth guessing a default for.
PROVIDER_BY_TOOL = {
    "claude_code": "anthropic",
    "codex": "openai",
    "copilot": "github",
    "cursor": "cursor",
    "gemini_cli": "google",
    # Qwen Code defaults to Alibaba's own Qwen models via DashScope; like Codex
    # and Gemini CLI it is single-provider by default, not multi-provider the
    # way OpenCode is, so a real (if as-yet unpriced) name beats "".
    "qwen_code": "alibaba",
    "opencode": "",
    "dsh": "deepseek",
    "reasonix": "deepseek",
    # Kimi CLI defaults to Moonshot's own Kimi models; single-provider by
    # default like Qwen Code, not multi-provider like OpenCode, even though a
    # BYOK config.toml can point it at any of several provider types (the
    # sidecar resolves and normalises the real one per session -- see
    # agent/adapters/kimi-cli-tokenomics/bin/tokenomics-kimi-cli-sidecar.py).
    "kimi_cli": "moonshot",
}

# A vendor's own spelling for the same provider, as observed on the wire. New
# entries land here, not in the price book: the price book is keyed by our
# name, and a raw vendor string leaking into it would fragment one model's
# prices across as many rows as it has aliases.
PROVIDER_ALIASES = {
    "deepseek-official": "deepseek",
    "deepseek-flash": "deepseek",
    "deepseek-pro": "deepseek",
    "anthropic-official": "anthropic",
    # kimi-cli's own config.toml spells its native provider type "kimi"
    # (src/kimi_cli/llm.py's ProviderType) -- the sidecar already normalises
    # this before it ever reaches an event, but the alias is kept here too in
    # case a future adapter forwards the raw config value.
    "kimi": "moonshot",
}


def normalise_provider(value: str) -> str:
    """Collapses vendor-specific provider spellings onto our own vocabulary.

    Checked in order: an exact alias, then a substring match for the vendors
    who ship several differently-named tiers/models under one company (every
    DeepSeek spelling we have seen so far contains "deepseek"), then the value
    itself unchanged -- an unrecognised provider must still reach the price
    book as *something* rather than be coerced to empty, so a new one shows up
    as an unpriced-model gap instead of vanishing silently.
    """
    normalised = value.strip().lower()
    if not normalised:
        return ""
    if normalised in PROVIDER_ALIASES:
        return PROVIDER_ALIASES[normalised]
    if "deepseek" in normalised:
        return "deepseek"
    return normalised


def _speed(attributes: dict) -> str:
    """Claude Code reports "fast" or "normal"; only the premium one has a table.

    Normalised here so a vendor renaming "normal" to "standard" cannot silently
    select the fast rate table for ordinary traffic. Unknown non-empty values are
    logged (bounded) rather than ignored: the failure mode being guarded is a
    vendor vocab change that quietly prices ordinary traffic as standard.
    """
    value = (attributes.get("speed") or "").lower()
    if value == "fast":
        return "fast"
    if value and value not in ("normal", ""):
        _note_unexpected("speed", value)
    return ""


# Gemini's above-200k tier swaps the whole rate card once the prompt crosses
# this many tokens -- not a marginal rate applied only past the line. Same
# shape as codeburn's GROK_4_6_PROMPT_TOKEN_THRESHOLD, which swaps xAI's
# entire cost table rather than pricing only the excess tokens.
PROMPT_TIER_THRESHOLD = 200_000


def _prompt_variant(tokens: dict, speed_variant: str) -> str:
    """Selects Gemini's `gt_200k` rate table for a long prompt.

    `speed_variant` (Anthropic's fast mode) already claims the one variant
    slot `cost_micros` accepts when it is set. The two are different vendors'
    tables and should never both apply to the same model, but if a future one
    did, an explicit vendor-reported signal (speed) should win over one we
    inferred from a token count. `pricing.lookup.resolve_uncached` falls back
    to the standard table when no `gt_200k` row exists for a model, so passing
    this for a non-Gemini model is harmless, not a guess that sticks.
    """
    if speed_variant:
        return speed_variant
    if tokens.get("input", 0) + tokens.get("cache_read", 0) >= PROMPT_TIER_THRESHOLD:
        return "gt_200k"
    return speed_variant


def _coerce_map(value) -> dict:
    """A decoded attribute map, or an empty dict when the payload lied.

    The decoder always writes `attributes`/`resource` as dicts, but a hand-rolled
    or hostile OTLP body on the JSON path can carry a scalar or a list where a
    map belongs. `.get()` on those raises far from the record, or silently
    misbehaves; coercing here means one bad record degrades to "unknown" values
    in a labelled bucket instead of poisoning the insert.
    """
    if isinstance(value, dict):
        return value
    _note_unexpected("map_shape", type(value).__name__)
    return {}


# Bounded visibility for vendor vocabulary drift: the hot ingest path must never
# turn a fleet-wide change into a log flood, but the first occurrences of a new
# value are the ones an operator needs to see.
_MAX_NOTED = 200
_noted: set[tuple[str, str]] = set()
_noted_overflow = False


def _note_unexpected(field: str, value: str) -> None:
    global _noted_overflow
    if not value:
        return
    key = (field, value)
    if key in _noted:
        return
    if len(_noted) >= _MAX_NOTED:
        if not _noted_overflow:
            _noted_overflow = True
            logger.error("Unexpected vendor values exceed %d; further ones unlogged", _MAX_NOTED)
        return
    _noted.add(key)
    logger.warning("Unexpected %s value %r on the ingest path", field, value)


def tool_of(event_name: str) -> str:
    for prefix, tool in TOOL_BY_EVENT_PREFIX.items():
        if event_name.startswith(prefix):
            return tool
    return "unknown"


def _int(value) -> int:
    """Coerce a decoded attribute to an integer count.

    OTLP carries a number as either int_value or double_value and the decoder
    renders both as strings, so the same token count arrives as "1500" from one
    exporter and "1500.0" from another. int() rejects the second, and returning
    0 there zeroes the token counts and therefore the derived cost, with no
    error anywhere -- the row still lands, just worth nothing.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def token_counts(attributes: dict) -> dict[str, int]:
    counts = {name: _int(attributes.get(key)) for name, key in TOKEN_ATTRIBUTES.items()}
    counts["reasoning"] = next(
        (_int(attributes[k]) for k in REASONING_ATTRIBUTES if k in attributes), 0
    )
    return counts


def resolve_developer_id(tenant_id: str, attributes: dict) -> str:
    """Map a telemetry identity onto a canonical developer.

    Seam: this is the only place the writer touches identity. When the identity
    spine lands, swap the body and nothing else changes.
    """
    account_uuid = attributes.get("user.account_uuid") or ""
    email = (attributes.get("user.email") or "").lower()
    if not account_uuid and not email:
        return ""

    cache_key = f"devid:{tenant_id}:{(account_uuid or email).lower()}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached or ""

    developer_id = _lookup_developer(tenant_id, account_uuid, email)
    cache.set(cache_key, developer_id or "", DEVELOPER_CACHE_TTL)
    return developer_id


def billing_mode_for(tenant_id: str, developer_id: str) -> str:
    """How this developer's usage is paid for, at the moment it was spent.

    Stamped at ingestion rather than joined at query time, and deliberately so:
    a plan changes, and a row must record what was true when the money was (or
    was not) spent. Joining the current plan onto last quarter's facts would
    silently restate a closed period.

    Empty when unknown, which the rollups bin rather than guess at.
    """
    if not developer_id:
        return ""

    cache_key = f"devplan:{tenant_id}:{developer_id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    from tenants.models import Developer

    mode = (
        Developer.objects.filter(pk=developer_id, tenant_id=tenant_id)
        .values_list("billing_mode", flat=True)
        .first()
        or ""
    )
    # 'unknown' is the model default and carries no information; storing it as
    # empty keeps the fact column's cardinality honest.
    mode = "" if mode == "unknown" else mode
    cache.set(cache_key, mode, DEVELOPER_CACHE_TTL)
    return mode


def invalidate_plan(tenant_id: str, developer_id: str) -> None:
    """Drop a cached billing mode after the plan changed.

    Without this the writer keeps stamping the old mode for the whole TTL, so
    the rows written immediately after a plan is discovered are exactly the ones
    that stay wrong.
    """
    cache.delete(f"devplan:{tenant_id}:{developer_id}")


def invalidate_developer(tenant_id: str, *values: str) -> None:
    """Drop cached lookups for these identity values.

    Identity resolution must call this after linking, or a developer stays in
    the unassigned bucket for the whole TTL after they were resolved.
    """
    cache.delete_many([f"devid:{tenant_id}:{value.lower()}" for value in values if value])


def _lookup_developer(tenant_id: str, account_uuid: str, email: str) -> str:
    from tenants.models import DeveloperIdentity

    # An email is an email: the kind records where we first observed it, not a
    # separate namespace, so a git-sourced address must still resolve telemetry.
    candidates = []
    if account_uuid:
        candidates.append(([DeveloperIdentity.Kind.ANTHROPIC_ACCOUNT], account_uuid))
    if email:
        candidates.append(
            (
                [DeveloperIdentity.Kind.ANTHROPIC_EMAIL, DeveloperIdentity.Kind.GIT_EMAIL],
                email,
            )
        )

    for kinds, value in candidates:
        identity = (
            DeveloperIdentity.objects.filter(
                tenant_id=tenant_id, kind__in=kinds, value__iexact=value
            )
            .order_by("-confirmed")
            .values_list("developer_id", flat=True)
            .first()
        )
        if identity:
            return str(identity)

    # Unresolved telemetry still counts in org totals; it lands in the
    # unassigned bucket rather than being dropped.
    return ""


def derived_cost_micros(
    tool: str,
    model: str,
    tokens: dict[str, int],
    on: date,
    *,
    provider: str = "",
    variant: str = "",
    service_tier: str = "",
    inference_geo: str = "",
) -> tuple[int, bool]:
    """Returns (micros, complete). Incomplete means some token type was unpriced.

    The three modifiers are passed through rather than defaulted away: a rate
    variant (fast mode, a long-context tier) replaces the table, while US-pinned
    inference adds 10% and a batch request is half price. Dropping them silently
    prices a fast request at the standard rate, which understates the most
    expensive traffic a customer has.

    `provider`, when the event carries one, wins over the tool's default: a
    multi-model harness (dsh, OpenCode) can run more than one provider behind
    the same tool, so the tool alone is not enough to pick a price book.
    """
    if not model:
        return 0, False

    provider = normalise_provider(provider) or PROVIDER_BY_TOOL.get(tool, "")
    if not provider:
        return 0, False

    try:
        from pricing.lookup import cost_micros
    except ImportError:
        logger.warning("Pricing app unavailable; derived cost will be zero")
        return 0, False

    try:
        micros, missing = cost_micros(
            provider,
            model,
            tokens,
            on,
            variant=variant,
            service_tier=service_tier,
            inference_geo=inference_geo,
        )
    except Exception:
        # A pricing failure must not stall ingestion. The row lands with zero
        # cost and `estimated` false, which the coverage panel surfaces.
        logger.exception("Price lookup failed for %s/%s", provider, model)
        return 0, False

    return micros, not missing


# Claude Code reports token counts as a metric with a `type` label, using its
# own spelling. Mapping it here keeps the vendor's vocabulary out of the schema.
# Types whose price depends on something the source does not report. A cache
# write is 1.25x input for five minutes and 2x for an hour; the metric says
# only that it happened.
#
# `cache_creation` stays in this set even for a request that also carries a
# `cache_creation_1h` breakout: the remainder left after `enrich_event`
# subtracts the 1h portion is arithmetically known to be 5-minute, but this
# set is read by both the event and metric paths off the same `tokens` dict
# shape, and the metric path never has a breakout to subtract in the first
# place (Claude Code's `token.usage` metric is duration-blind full stop --
# see `TokenType.CACHE_CREATION`'s docstring). Keeping one rule for both
# paths, even though the event path could in principle claim `complete` once
# split, means "floor" never has to be second-guessed per caller.
DURATION_BLIND_TYPES = frozenset({"cache_creation"})

TOKEN_TYPE_BY_LABEL = {
    "input": "input",
    "output": "output",
    "cacheRead": "cache_read",
    "cache_read": "cache_read",
    "cacheCreation": "cache_creation",
    "cache_creation": "cache_creation",
}

# A mapping rather than two constants: ruff reads any name containing
# "token" bound to a string literal as a possible hardcoded credential.
USAGE_METRICS = {
    "tokens": "claude_code.token.usage",
    "cost": "claude_code.cost.usage",
}

# `cost_basis`'s closed vocabulary (clickhouse/migrations/0028). '' is not a
# member of it: it means "no confidence claim was ever recorded for this row"
# (a row from before this column existed, or a row this path never derives a
# cost for at all -- a tool_decision event, a cost.usage metric point), and no
# reader may treat '' as a synonym for COMPLETE.
COST_BASIS_UNPRICED = "unpriced"
COST_BASIS_FLOOR = "floor"
COST_BASIS_ESTIMATED = "estimated"
COST_BASIS_COMPLETE = "complete"


def cost_basis_of(tokens: dict, cost: int, complete: bool, attributes: dict) -> str:
    """The one place `cost_basis` is decided, shared by the event and metric
    paths so the two can never quietly drift apart on what "complete" means.

    Order matters:

    1. An estimated token count outranks everything else. Feature 5's local
       readers (Cursor/Copilot) set `tokenomics.tokens_estimated` when a count is a
       char-count guess rather than a vendor-reported number; a price looked
       up correctly against a guessed input is still a guess, not a fact.
    2. Nothing priced at all (the model or every token type it used is
       unknown) is `unpriced`, not a covert `complete` zero -- a $0 line item
       and an unpriced one must never look identical.
    3. Anything else that priced successfully is `floor` if a duration-blind
       token type contributed a non-zero count (`DURATION_BLIND_TYPES`;
       Claude Code's cache-write count carries no 5-minute/1-hour split, so
       the price used is a lower bound, not the vendor's actual charge -- see
       `TokenType.CACHE_CREATION`'s docstring) or if some *other* token type
       on the same request never priced (a partial miss understates the
       total without zeroing it). Otherwise it is `complete`.
    """
    if attributes.get("tokenomics.tokens_estimated") == "true":
        return COST_BASIS_ESTIMATED
    if not complete:
        return COST_BASIS_UNPRICED if cost == 0 else COST_BASIS_FLOOR
    if any(tokens.get(token_type, 0) > 0 for token_type in DURATION_BLIND_TYPES):
        return COST_BASIS_FLOOR
    return COST_BASIS_COMPLETE


def enrich_metric(row: dict) -> dict:
    """Adds the derived columns to a decoded metric row, in place.

    This exists because Claude Code does not emit the `api_request` event its
    documentation describes -- observed on 2.1.234, which sends token and cost
    figures only as metrics. Everything downstream reads facts, so without this
    path a real install produces an empty dashboard while the receiver returns
    200 to every export.

    A token.usage point carries one token type, so its derived cost is that
    type's price alone. Summed across the types of a request it reproduces what
    the event path would have computed for the whole request.
    """
    attributes = _coerce_map(row.get("attributes"))
    resource = _coerce_map(row.get("resource"))
    name = row.get("metric_name", "")

    model = attributes.get("model", "")
    token_type = TOKEN_TYPE_BY_LABEL.get(attributes.get("type", ""), "")
    tokens = _int(row.get("value")) if name == USAGE_METRICS["tokens"] else 0

    row["tool"] = tool_of(name)
    row["model"] = model
    row["token_type"] = token_type
    row["tokens"] = tokens
    row["developer_id"] = resolve_developer_id(row["tenant_id"], attributes)
    row["billing_mode"] = billing_mode_for(row["tenant_id"], row["developer_id"])
    row["query_source"] = attributes.get("query_source", "")
    row["tool_version"] = attributes.get("app.version") or resource.get("service.version") or ""

    cost, complete = 0, True
    cost_basis = ""
    if name == USAGE_METRICS["tokens"] and token_type and tokens:
        counts = dict.fromkeys(TOKEN_ATTRIBUTES, 0) | {"reasoning": 0, token_type: tokens}
        cost, complete = derived_cost_micros(
            row["tool"],
            model,
            counts,
            _metric_date(row),
            provider=attributes.get("provider", ""),
            # No `_prompt_variant` here, deliberately: a `token.usage` point
            # carries one token type's count in isolation (`counts` above is
            # every other type zeroed), so there is no request-level prompt
            # size to compare against PROMPT_TIER_THRESHOLD -- an `input`
            # point cannot see the sibling `cache_read` point's count, or vice
            # versa. Guessing gt_200k from a single type's count would misprice
            # in both directions depending on which point happened to be
            # priced first; standard-rate is the honest floor here, not a loss
            # of precision worth faking.
            variant=_speed(attributes),
            service_tier=attributes.get("service_tier", ""),
            inference_geo=attributes.get("inference_geo", ""),
        )
        cost_basis = cost_basis_of(counts, cost, complete, attributes)
    row["cost_usd_derived_micros"] = cost
    row["cost_basis"] = cost_basis

    # The vendor's own figure, kept for reconciliation and never displayed.
    # A float of dollars becomes integer micros here so nothing downstream ever
    # sees floating-point money.
    row["cost_usd_vendor_micros"] = (
        round((row.get("value") or 0) * 1_000_000) if name == USAGE_METRICS["cost"] else 0
    )
    return row


def _metric_date(row: dict) -> date:
    return datetime.fromtimestamp(row["ts_nano"] / 1e9, tz=UTC).date()


def enrich_event(row: dict) -> dict:
    """Adds the derived columns to a decoded event row, in place."""
    attributes = _coerce_map(row.get("attributes"))
    resource = _coerce_map(row.get("resource"))

    tool = tool_of(row.get("event_name", ""))
    tokens = token_counts(attributes)
    ts = datetime.fromtimestamp(row["ts_nano"] / 1e9, tz=UTC)

    cost, complete = 0, True
    cost_basis = ""
    # Only the billed-request event carries token counts worth pricing.
    if row.get("event_name", "").endswith(".api_request"):
        pricing_tokens = tokens
        if attributes.get("reasoning_billed_in_output") == "true":
            # DeepSeek's completion_tokens already counts reasoning tokens as
            # output; the deepseek price sheet has no separate reasoning row.
            # Passing "reasoning" through would mark an otherwise fully priced
            # row incomplete for a token type that was never billed on its
            # own. `tokens_reasoning` below still records the true count.
            pricing_tokens = {k: v for k, v in tokens.items() if k != "reasoning"}
        if pricing_tokens.get("cache_creation_1h"):
            # `cache_creation_tokens` is the vendor's total across both
            # cache-write durations, and `cache_creation_1h_tokens` a breakout
            # of how much of that total was 1-hour rather than 5-minute --
            # not a second, additive count (see TOKEN_ATTRIBUTES). Subtracting
            # the breakout from the total here, for pricing only, is the sum
            # `cache_creation = cache_creation_1h + cache_creation_5m` run in
            # reverse: the stored `cache_creation_tokens` attribute -- and so
            # ClickHouse's derived column of the same name -- is left
            # untouched at the full sum, so no new column or migration is
            # needed. Only the cost derivation sees the split.
            pricing_tokens = dict(pricing_tokens)
            pricing_tokens["cache_creation"] = max(
                0, pricing_tokens["cache_creation"] - pricing_tokens["cache_creation_1h"]
            )
        cost, complete = derived_cost_micros(
            tool,
            attributes.get("model", ""),
            pricing_tokens,
            ts.date(),
            provider=attributes.get("provider", ""),
            variant=_prompt_variant(pricing_tokens, _speed(attributes)),
            service_tier=attributes.get("service_tier", ""),
            inference_geo=attributes.get("inference_geo", ""),
        )
        cost_basis = cost_basis_of(pricing_tokens, cost, complete, attributes)

    row["tool"] = tool
    row["tool_version"] = attributes.get("app.version") or resource.get("service.version") or ""
    row["developer_id"] = resolve_developer_id(row["tenant_id"], attributes)
    row["tokens_reasoning"] = tokens["reasoning"]
    # Copilot bills premium requests, not tokens; micros so a 0.25x request fits
    # without a float.
    row["billing_unit"] = "tokens"
    row["billing_qty_micros"] = 0
    # The hook supplies git context separately; this records how it arrived.
    row["context_source"] = attributes.get("tokenomics.context_source") or ""
    row["billing_mode"] = billing_mode_for(row["tenant_id"], row["developer_id"])
    row["cost_usd_derived_micros"] = cost
    row["cost_basis"] = cost_basis
    return row
