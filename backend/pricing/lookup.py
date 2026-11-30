"""Price resolution: tenant namespace before global, exact before longest prefix.

A miss is recorded as an UnpricedModel and returns None. It must never return
zero -- a zero price is indistinguishable from a free model on a dashboard.

A raw id that misses every rung above is not necessarily unpriced: it may be a
pinned (`@rev`), dated (`-YYYYMMDD`), or gateway-namespaced (`vendor/model`)
spelling of a model we do have a row for. `_normalization_candidates` peels
those wrappers off, one at a time, most-specific first, and the raw id is
always tried in full before any of them -- see `resolve_uncached`.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date

from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from pricing.models import ModelPrice, TokenType, UnpricedModel

logger = logging.getLogger(__name__)

CACHE_TTL = 300
# Cached misses need a value the cache can distinguish from "absent"; prices are
# always positive, so a negative sentinel is unambiguous.
_MISS = -1

_lock = threading.Lock()
_memo: dict[str, tuple[float, int]] = {}


_GENERATION_KEY = "price:generation"

# Modifiers that scale every rate uniformly, as exact rationals.
#
# Rationals, not floats: 1.1 is not representable in binary, and a month of
# rows multiplied by it drifts visibly on a page someone budgets from. They are
# applied as one combined fraction so two modifiers round once, not twice.
#
# Source: https://platform.claude.com/docs/en/about-claude/pricing
SERVICE_TIER_MULTIPLIER = {
    # The Batch API is half price on both input and output.
    "batch": (1, 2),
}
INFERENCE_GEO_MULTIPLIER = {
    # US-only inference on 4.6 and later. "global" is the default and standard.
    "us": (11, 10),
}


def _modifier(service_tier: str, inference_geo: str) -> tuple[int, int]:
    """Combine the applicable modifiers into one fraction."""
    num, den = 1, 1
    for table, key in (
        (SERVICE_TIER_MULTIPLIER, service_tier),
        (INFERENCE_GEO_MULTIPLIER, inference_geo),
    ):
        factor = table.get((key or "").lower())
        if factor:
            num *= factor[0]
            den *= factor[1]
    return num, den


def price_for(
    provider: str,
    model: str,
    token_type: str,
    on_date: date,
    namespace: str | None = None,
    *,
    variant: str = "",
) -> int | None:
    """USD micros per million tokens, or None if nothing matched."""
    # Generation-versioned: a price edit bumps it, orphaning every old entry
    # instead of leaving each process to serve a stale price until CACHE_TTL.
    # `variant` is part of the key: without it the first standard lookup would
    # poison every fast lookup for the whole TTL, at half the real output rate.
    key = (
        f"price:{generation()}:{namespace or ''}:"
        f"{provider}:{model}:{token_type}:{variant}:{on_date.isoformat()}"
    )

    cached = _memo_get(key)
    if cached is None:
        cached = cache.get(key)
        if cached is not None:
            _memo_set(key, cached)

    if cached is not None:
        return None if cached == _MISS else cached

    row = resolve_uncached(provider, model, token_type, on_date, namespace, variant=variant)
    value = row.usd_micros_per_million_tokens if row else _MISS
    if row is None:
        record_unpriced(provider, model)

    cache.set(key, value, CACHE_TTL)
    _memo_set(key, value)
    return None if value == _MISS else value


def cost_micros(
    provider: str,
    model: str,
    tokens: dict[str, int],
    on_date: date,
    namespace: str | None = None,
    *,
    variant: str = "",
    service_tier: str = "",
    inference_geo: str = "",
) -> tuple[int, list[str]]:
    """Derived cost for one model's token counts. Returns (micros, unpriced types).

    A non-empty second element means the figure is incomplete; callers must mark
    it rather than present it as a total.

    `variant` selects a different published rate table (Anthropic fast mode,
    Gemini's above-200k tier); `service_tier` and `inference_geo` scale
    whichever table was chosen. The
    order matters and matches the vendor: caching multipliers are already baked
    into the per-type rates, and batch and data residency stack on top.
    """
    num, den = _modifier(service_tier, inference_geo)

    total = 0
    missing: list[str] = []
    for token_type, count in tokens.items():
        if not count:
            continue
        rate = price_for(provider, model, token_type, on_date, namespace, variant=variant)
        if rate is None:
            missing.append(token_type)
            continue
        # Integer round-half-up; truncation would bias every row low. The
        # modifier is folded in before rounding so a batched, US-pinned request
        # rounds once rather than three times.
        total += (count * rate * num + (den * 500_000)) // (den * 1_000_000)
    return total, missing


# Vendor ids arrive in shapes our price book never anticipated: pinned
# (`gpt-5.2@pin`), dated (`claude-opus-4-5-20260115`), and gateway-namespaced
# (`x-ai/grok-4.6`, `openrouter/anthropic/claude-opus-4.5`). Anchored to the
# end of the string, not a segment, so it strips correctly even when a
# namespace prefix is still attached (`openrouter/.../claude-opus-4-5-20260115`
# ends with the date regardless of what precedes it).
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")

# A gateway's own routing pseudo-model, not a real SKU. Peeling
# `openrouter/auto` down to `auto` and pricing it against whatever row happens
# to match `auto*` would be a guess dressed up as a price -- the whole point
# of the never-zero rule is that a miss stays a miss. Checked case-
# insensitively against the bare (fully namespace-peeled) segment only: a real
# model that merely contains "auto" as a substring (there are none today, but
# nothing rules one out) must not be caught by this.
_PSEUDO_MODEL_NAMES = frozenset({"auto", "default"})


def _normalization_candidates(model: str):
    """Progressively normalised forms of a vendor model id, most-specific first.

    Each candidate is offered to the caller in turn; the caller re-runs the
    full resolution (tenant, global, variant fallback) against each one, so an
    exact price row for a less-normalised form always wins over a peeled
    guess -- this generator only runs after the raw id has already missed.
    """
    seen = {model}

    candidate = model.split("@", 1)[0]
    if candidate not in seen:
        seen.add(candidate)
        yield candidate

    candidate = _DATE_SUFFIX_RE.sub("", candidate)
    if candidate not in seen:
        seen.add(candidate)
        yield candidate

    # Peel one leading `namespace/` segment at a time -- `openrouter/anthropic/
    # claude-opus-4.5` needs two peels to reach the bare model. Stops the
    # instant a peel produces a router pseudo-model rather than yielding it.
    while "/" in candidate:
        candidate = candidate.split("/", 1)[1]
        if not candidate:
            return
        if candidate.lower() in _PSEUDO_MODEL_NAMES:
            return
        if candidate in seen:
            continue
        seen.add(candidate)
        yield candidate


def resolve_uncached(
    provider: str,
    model: str,
    token_type: str,
    on_date: date,
    namespace: str | None = None,
    *,
    variant: str = "",
) -> ModelPrice | None:
    row = _resolve_full(provider, model, token_type, on_date, namespace, variant)
    if row:
        return row
    # The raw id always tries first, above: an exact price row must always
    # win over a normalised guess. Only once that -- and its own variant and
    # namespace fallbacks -- have all missed do we try treating the id as a
    # pinned/dated/gateway-wrapped spelling of a model we do price.
    for candidate in _normalization_candidates(model):
        row = _resolve_full(provider, candidate, token_type, on_date, namespace, variant)
        if row:
            return row
    return None


def _resolve_full(
    provider: str,
    model: str,
    token_type: str,
    on_date: date,
    namespace: str | None,
    variant: str,
) -> ModelPrice | None:
    """One full resolution attempt for one model spelling: tenant namespace
    before global, and the variant-to-standard fallback. Shared between the
    raw id and every rung of the normalisation ladder so a peeled id is
    resolved exactly as thoroughly as the original.
    """
    # A tenant's negotiated rate wins outright, including over a more specific
    # global row: an enterprise agreement is a fact about what they pay, not a
    # less precise guess at it.
    if namespace:
        row = _resolve_in(provider, model, token_type, on_date, namespace, variant)
        if row:
            return row
    row = _resolve_in(provider, model, token_type, on_date, None, variant)
    if row or not variant:
        return row
    # A model with no fast rate is not free, and it is not a miss either: fast
    # mode simply may not apply to it. Falling back to the standard rate keeps
    # the figure honest and low rather than dropping the tokens entirely.
    return _resolve_in(provider, model, token_type, on_date, None, "")


def _resolve_in(
    provider: str,
    model: str,
    token_type: str,
    on_date: date,
    namespace: str | None,
    variant: str = "",
) -> ModelPrice | None:
    active = ModelPrice.objects.filter(
        provider=provider,
        namespace=namespace,
        token_type=token_type,
        variant=variant or "",
        valid_from__lte=on_date,
    ).filter(Q(valid_to__isnull=True) | Q(valid_to__gt=on_date))

    exact = active.filter(model=model).order_by("-valid_from").first()
    if exact:
        return exact

    best: ModelPrice | None = None
    best_len = -1
    for row in active.filter(model__endswith="*"):
        prefix = row.model[:-1]
        if not model.startswith(prefix):
            continue
        # Longest prefix wins, so `claude-opus-4-5*` beats `claude-*`.
        if len(prefix) > best_len or (
            len(prefix) == best_len and best and row.valid_from > best.valid_from
        ):
            best, best_len = row, len(prefix)
    return best


def record_unpriced(provider: str, model: str) -> None:
    """Surface a model we cannot price. Never fatal to the caller."""
    try:
        with transaction.atomic():
            UnpricedModel.objects.get_or_create(provider=provider, model=model)
            UnpricedModel.objects.filter(provider=provider, model=model).update(
                last_seen_at=timezone.now(),
                lookup_count=F("lookup_count") + 1,
                resolved_at=None,
            )
    except Exception:
        logger.warning("Could not record unpriced model %s/%s", provider, model, exc_info=True)


def unpriced_models(provider: str | None = None):
    qs = UnpricedModel.objects.filter(resolved_at__isnull=True)
    return qs.filter(provider=provider) if provider else qs


def generation() -> int:
    """Cache generation. Bumped on every price write so old keys are orphaned.

    Redis entries are not enumerable through the Django cache API, so a price
    edit could not previously be published -- every process served a stale price
    for the rest of CACHE_TTL. Versioning the key sidesteps that: the old entries
    are simply never read again and expire on their own.
    """
    value = cache.get(_GENERATION_KEY)
    if value is None:
        value = 1
        cache.add(_GENERATION_KEY, value, None)
    return int(value)


def invalidate() -> None:
    """Publish a price change to every process. Call after any ModelPrice write."""
    with _lock:
        _memo.clear()
    try:
        cache.incr(_GENERATION_KEY)
    except ValueError:
        # No generation yet; seeding it is equivalent to bumping from nothing.
        cache.set(_GENERATION_KEY, 1, None)


def _memo_get(key: str) -> int | None:
    with _lock:
        entry = _memo.get(key)
    if entry and entry[0] > time.monotonic():
        return entry[1]
    return None


def _memo_set(key: str, value: int) -> None:
    with _lock:
        if len(_memo) > 10_000:
            _memo.clear()
        _memo[key] = (time.monotonic() + CACHE_TTL, value)


__all__ = [
    "TokenType",
    "cost_micros",
    "invalidate",
    "price_for",
    "record_unpriced",
    "resolve_uncached",
    "unpriced_models",
]
