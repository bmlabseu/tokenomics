"""Load dated model prices from a JSON fixture."""

from __future__ import annotations

import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from pricing.lookup import invalidate, resolve_uncached
from pricing.models import ModelPrice, SeatPrice, TokenType, UnpricedModel
from pricing.reconcile import audit

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures"


def _fixtures() -> list[Path]:
    """Every shipped price sheet, one per provider.

    A directory rather than a single default: a new provider is a file, not a
    code change, and seeding only Anthropic left every other provider's models
    resolving to unpriced -- which reads on a dashboard as free.
    """
    return sorted(FIXTURE_DIR.glob("*_prices.json"))


class Command(BaseCommand):
    help = "Seed or update the dated model pricing table from a JSON fixture."

    def add_arguments(self, parser) -> None:
        # Omitted loads every shipped sheet.
        parser.add_argument("--file", default=None)
        # Negotiated enterprise rates load the same way, scoped to one tenant.
        parser.add_argument("--namespace", default=None)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options) -> None:
        if options["file"]:
            paths = [Path(options["file"])]
            if not paths[0].exists():
                raise CommandError(f"No such fixture: {paths[0]}")
        else:
            paths = _fixtures()
            if not paths:
                raise CommandError(f"No price sheets in {FIXTURE_DIR}")

        for path in paths:
            self._load(path, options)
        if not options["file"] and not options["dry_run"]:
            self._load_seats(options)

    def _load_seats(self, options: dict) -> None:
        """Published seat prices. Plans Anthropic does not publish are absent,
        not zero: a missing seat cost would inflate every saving figure."""
        path = FIXTURE_DIR / "anthropic_seats.json"
        if not path.exists():
            return
        document = json.loads(path.read_text())
        created = 0
        for entry in document["seats"]:
            _, was_created = SeatPrice.objects.update_or_create(
                tenant=None,
                provider=document["provider"],
                plan=entry["plan"],
                valid_from=date.fromisoformat(entry["valid_from"]),
                defaults={
                    "usd_micros_per_month": int(
                        (Decimal(str(entry["usd_per_month"])) * 1_000_000).to_integral_value(
                            ROUND_HALF_UP
                        )
                    ),
                    "source": entry.get("source", document["source"]),
                },
            )
            created += was_created
        self.stdout.write(f"{created} seat prices created, {len(document['seats'])} total")

    def _load(self, path: Path, options: dict) -> None:
        document = json.loads(path.read_text())
        provider = document["provider"]
        default_source = document["source"]
        namespace = options.get("namespace")

        rows = list(_rows(document, provider, default_source))
        if options["dry_run"]:
            for row in rows:
                self.stdout.write(
                    f"{row['model']:<34} {row['variant'] or 'standard':<9} "
                    f"{row['token_type']:<15} "
                    f"{row['usd_micros_per_million_tokens']:>12} from {row['valid_from']}"
                )
            self.stdout.write(self.style.WARNING(f"dry run: {len(rows)} rows not written"))
            return

        created = updated = 0
        with transaction.atomic():
            for row in rows:
                _, was_created = ModelPrice.objects.update_or_create(
                    provider=row["provider"],
                    namespace=namespace,
                    model=row["model"],
                    token_type=row["token_type"],
                    variant=row["variant"],
                    valid_from=row["valid_from"],
                    defaults={
                        "usd_micros_per_million_tokens": row["usd_micros_per_million_tokens"],
                        "valid_to": row["valid_to"],
                        "source": row["source"],
                        # One hand-verified quote, not an agreement. Recorded in
                        # the same shape so provenance is uniform across rows.
                        "source_prices": audit(
                            {"fixture": row["usd_micros_per_million_tokens"]},
                            ["fixture"],
                            row["usd_micros_per_million_tokens"],
                        ),
                    },
                )
                created += was_created
                updated += not was_created

        invalidate()
        resolved = _resolve_known(provider, namespace)

        self.stdout.write(
            self.style.SUCCESS(
                f"{created} created, {updated} updated, {resolved} unpriced models resolved"
            )
        )


def _rows(document: dict, provider: str, default_source: str):
    valid_types = set(TokenType.values)
    for entry in document["prices"]:
        source = entry.get("source", default_source)
        valid_from = date.fromisoformat(entry["valid_from"])
        valid_to = date.fromisoformat(entry["valid_to"]) if entry.get("valid_to") else None

        for token_type, usd in entry["usd_per_million_tokens"].items():
            if token_type not in valid_types:
                raise CommandError(f"Unknown token_type {token_type!r} for {entry['model']}")
            yield {
                "provider": provider,
                "model": entry["model"],
                "token_type": token_type,
                # Empty is the standard rate; "fast" is its own table, not a
                # multiplier, so it must key the row rather than adjust it.
                "variant": entry.get("variant", ""),
                # Decimal, not float: 0.30 * 1_000_000 is 299999.99999999994.
                "usd_micros_per_million_tokens": int(
                    (Decimal(str(usd)) * 1_000_000).to_integral_value(ROUND_HALF_UP)
                ),
                "valid_from": valid_from,
                "valid_to": valid_to,
                "source": source,
            }


def _resolve_known(provider: str, namespace: str | None = None) -> int:
    """Clear the unpriced flag for anything the new rows now cover.

    Uncached on purpose: the cache still holds the miss sentinel that put these
    rows here in the first place.
    """
    now = timezone.now()
    today = now.date()
    resolved = 0
    for row in UnpricedModel.objects.filter(provider=provider, resolved_at__isnull=True):
        if resolve_uncached(provider, row.model, TokenType.INPUT, today, namespace) is not None:
            row.resolved_at = now
            row.save(update_fields=["resolved_at"])
            resolved += 1
    return resolved
