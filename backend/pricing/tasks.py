"""Keep the price table current without anyone editing a file.

Prices are the input to every displayed figure, so a stale table is a wrong
number rather than a missing one. Three public price books are reconciled
against each other and nothing is written unless at least two agree -- one
source being wrong is expected, two being wrong the same way is not.

The shipped fixtures stay as the offline fallback and as the hand-verified
baseline a reconciliation is checked against; they are not a third vote.
"""

from __future__ import annotations

import logging

from celery import shared_task
from django.core.management import call_command

logger = logging.getLogger(__name__)


@shared_task(name="pricing.tasks.reconcile_prices")
def reconcile_prices() -> str:
    """Refresh every provider's prices from the public books.

    Deliberately not per-tenant and deliberately not fanned out: the global
    price book is one small table, the sources are three HTTP requests, and
    running it once serially keeps the rate a public JSON endpoint sees to
    three requests a day rather than three per provider.
    """
    call_command("reconcile_prices")
    return "ok"
