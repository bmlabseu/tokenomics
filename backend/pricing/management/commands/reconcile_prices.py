"""Rebuild the price table from three independent public price books.

Nothing is written unless at least two of them agree. The shipped fixture is
not a vote: it is the offline fallback, applied by `seed_prices` when no network
source answers.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import date

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from pricing import reconcile as rec
from pricing import sources
from pricing.lookup import invalidate, resolve_uncached
from pricing.models import TokenType, UnpricedModel

_DATED = re.compile(r"-\d{8}$")

# Every vendor we ship a price sheet for. Kept beside the sheets rather than
# derived from them: a provider with no sheet and no live agreement should be
# an explicit decision, not a silent omission.
PROVIDERS = ("anthropic", "openai", "google", "mistral", "deepseek", "moonshot")


class Command(BaseCommand):
    help = "Reconcile model prices across LiteLLM, models.dev and OpenRouter."

    def add_arguments(self, parser) -> None:
        # Repeatable; omitted reconciles every provider we ship a sheet for.
        # Defaulting to anthropic alone left every other vendor's prices frozen
        # at whatever the fixture said, which is the opposite of the point.
        parser.add_argument("--provider", action="append", dest="providers", default=None)
        parser.add_argument("--namespace", default=None, help="Tenant scope; omit for global")
        parser.add_argument("--valid-from", default=None, help="YYYY-MM-DD, defaults to today")
        parser.add_argument("--tolerance", type=float, default=rec.TOLERANCE)
        parser.add_argument("--min-sources", type=int, default=rec.MIN_SOURCES)
        parser.add_argument("--offline", action="store_true", help="Use the fixture only")
        parser.add_argument("--no-patterns", action="store_true")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options) -> None:
        providers = options["providers"] or PROVIDERS
        for provider in providers:
            self._reconcile(provider, options)

    def _reconcile(self, provider: str, options: dict) -> None:
        namespace = options["namespace"]
        on_date = (
            date.fromisoformat(options["valid_from"])
            if options["valid_from"]
            else timezone.now().date()
        )

        books, failures = ([], {}) if options["offline"] else sources.fetch_all()
        for name, error in failures.items():
            self.stderr.write(self.style.WARNING(f"{name}: {error}"))

        if not books:
            self.stdout.write(
                self.style.WARNING(
                    "No live price source reachable -- falling back to the shipped fixture, "
                    "which is hand-verified rather than reconciled."
                )
            )
            if not options["dry_run"]:
                call_command("seed_prices", namespace=namespace, stdout=self.stdout)
            return

        quotes = _collect(books, provider)
        input_prices = _input_prices(books, provider)

        outcomes = {
            key: rec.reconcile(
                prices,
                tolerance=options["tolerance"],
                min_sources=options["min_sources"],
            )
            for key, prices in quotes.items()
        }

        if not options["no_patterns"]:
            outcomes.update(_patterns(outcomes, input_prices, options["tolerance"]))

        source_label = "reconciled from " + ", ".join(sorted(book.source for book in books))
        counts: Counter[str] = Counter()

        for (model, token_type), outcome in sorted(outcomes.items()):
            if not outcome.accepted:
                counts[outcome.reason] += 1
                continue
            if options["dry_run"]:
                counts["would_write"] += 1
                continue
            counts[
                rec.record(
                    provider=provider,
                    model=model,
                    token_type=token_type,
                    outcome=outcome,
                    on_date=on_date,
                    namespace=namespace,
                    source=source_label,
                    # Live sources have never quoted a variant SKU (see
                    # `_patterns`'s "variant" comment); the standard table is
                    # what a source's plain model id means. Explicit rather
                    # than relying on `record`'s own default, so the intent
                    # ("this run only ever reconciles the standard rate")
                    # survives a future default change in `record`.
                    variant="",
                )
            ] += 1

        if not options["dry_run"]:
            invalidate()
            counts["resolved"] = _resolve_known(provider, namespace)

        self._report(books, outcomes, counts)
        self._nag_stale_fixture(provider, outcomes)

    def _report(self, books, outcomes, counts) -> None:
        for book in books:
            self.stdout.write(f"  {book.source:<12} {len(book):>6} quotes")
        skipped = [key for key, outcome in outcomes.items() if not outcome.accepted]
        for model, token_type in sorted(skipped)[:20]:
            outcome = outcomes[(model, token_type)]
            self.stdout.write(
                f"  skip {model:<34} {token_type:<18} {outcome.reason} {outcome.quoted}"
            )
        if len(skipped) > 20:
            self.stdout.write(f"  ... and {len(skipped) - 20} more skipped")
        self.stdout.write(
            self.style.SUCCESS(
                " ".join(f"{name}={value}" for name, value in sorted(counts.items()))
            )
        )

    def _nag_stale_fixture(self, provider: str, outcomes: dict) -> None:
        """The idea, not the code, is ported from codeburn's own reconciliation
        nag (MIT; credited in the repository's third-party notices).

        The shipped fixture is the offline fallback, applied only when no live
        source answers -- never a fourth vote (`sources.py`'s module
        docstring). Once live sources agree on a rate the fixture already
        hand-verified, the fixture row is not wrong, it is just no longer
        doing anything: `record()` above already overwrote it with the live
        agreement. This never deletes it automatically -- the fixture's
        provenance trail is worth keeping deliberately, not by inertia -- it
        only tells an operator which rows are now safe to prune by hand.
        """
        candidates = _stale_fixture_rows(provider, outcomes)
        if not candidates:
            return
        shown = ", ".join(candidates[:10])
        more = f" (+{len(candidates) - 10} more)" if len(candidates) > 10 else ""
        self.stdout.write(
            self.style.WARNING(
                f"{provider}: fixture rows now reconciled live, candidate to prune: {shown}{more}"
            )
        )


def _stale_fixture_rows(provider: str, outcomes: dict) -> list[str]:
    """`model/token_type` fixture entries a live agreement now also covers.

    Variant rows (fast mode, a long-context tier) are excluded: live
    reconciliation only ever reconciles the standard table (see `record`'s
    `variant=""` above), so a fixture's "fast" row never has a live
    counterpart to make it redundant, agreement or not.
    """
    path = sources.FIXTURE.parent / f"{provider}_prices.json"
    if not path.exists():
        return []
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError):
        return []

    candidates = []
    for entry in document.get("prices", []):
        if entry.get("variant"):
            continue
        model = entry.get("model", "")
        for token_type in entry.get("usd_per_million_tokens", {}):
            outcome = outcomes.get((model, token_type))
            if outcome is not None and outcome.accepted:
                candidates.append(f"{model}/{token_type}")
    return sorted(candidates)


def _collect(books, provider: str) -> dict[tuple[str, str], list[rec.SourcePrice]]:
    quotes: dict[tuple[str, str], list[rec.SourcePrice]] = defaultdict(list)
    for book in books:
        for (book_provider, model, token_type), micros in book.prices.items():
            if book_provider != provider:
                continue
            quotes[(model, token_type)].append(rec.SourcePrice(book.source, micros, book.url))
    return quotes


def _input_prices(books, provider: str) -> dict[str, int]:
    """Cheapest input quote per model, used only to spot variant SKUs."""
    out: dict[str, int] = {}
    for book in books:
        for (book_provider, model, token_type), micros in book.prices.items():
            if book_provider == provider and token_type == TokenType.INPUT:
                out[model] = min(out.get(model, micros), micros)
    return out


def _patterns(outcomes, input_prices: dict[str, int], tolerance: float) -> dict:
    """Emit `claude-opus-4-5*` beside `claude-opus-4-5`.

    Without it a dated snapshot is unpriced on the day it ships. Suppressed when
    a longer model id sharing the prefix costs materially more -- `-fast` is
    twice the standard rate, and a pattern would quietly price it as standard.
    """
    derived = {}
    for (model, token_type), outcome in outcomes.items():
        # A dated snapshot is already the leaf; patterning it adds nothing.
        if not outcome.accepted or model.endswith("*") or _DATED.search(model):
            continue
        base = input_prices.get(model)
        variants = [
            price
            for other, price in input_prices.items()
            if other != model and other.startswith(f"{model}-")
        ]
        if base and any(abs(price - base) > tolerance * base for price in variants):
            continue
        derived[(f"{model}*", token_type)] = outcome
    return derived


def _resolve_known(provider: str, namespace: str | None) -> int:
    """Clear the unpriced flag for anything the new rows now cover.

    Both INPUT and OUTPUT must resolve, not INPUT alone: a source can quote
    one direction of a model without the other (a partial listing, a field
    the parser could not read), and a cost derived from an input-only price
    silently uses 0 for every output token -- indistinguishable, on a
    dashboard, from a genuinely free response. Clearing the flag on an
    input-only match would make that gap invisible again the moment
    `_resolve_known` next ran.
    """
    now = timezone.now()
    today = now.date()
    resolved = 0
    for row in UnpricedModel.objects.filter(provider=provider, resolved_at__isnull=True):
        has_input = resolve_uncached(provider, row.model, TokenType.INPUT, today, namespace)
        has_output = resolve_uncached(provider, row.model, TokenType.OUTPUT, today, namespace)
        if has_input is not None and has_output is not None:
            row.resolved_at = now
            row.save(update_fields=["resolved_at"])
            resolved += 1
    return resolved
