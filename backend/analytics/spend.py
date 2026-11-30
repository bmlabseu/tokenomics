"""What the organisation actually paid, and what the seats saved.

Two different kinds of money, and the product's headline has to hold both:

  metered      billed per token, so it scales with use
  subscription billed per seat per month, so it does not

Adding derived per-token cost to a seat bill would double-count, because the
seat already paid for those tokens. So the total is `metered + seats`, and the
per-token figure for seat-covered work becomes the comparison: what the same
work would have cost on the API, which is the saving.

The saving is reported in both directions. A seat that goes barely used is a
loss, not a saving, and a page that can only show gains would hide exactly the
seats worth reclaiming.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.db.models import F, Q


def months_touched(start: date, end: date) -> int:
    """Calendar months a window overlaps, counted whole.

    Seats are not prorated. The money for a month is gone the moment the month
    starts, so looking at three days of August does not make the seat cost
    three days' worth -- it cost what it cost, and a tenth of it is a number
    that appears on no statement. Charging the whole month is what the customer
    actually paid.

    (A mid-month plan change is the one case that genuinely splits a month, and
    it needs a history of plan changes we do not yet keep. Until then a switch
    is billed at the plan in force now.)
    """
    return (end.year - start.year) * 12 + (end.month - start.month) + 1


@dataclass(frozen=True, slots=True)
class SeatCost:
    micros: int
    seats: int
    unpriced_plans: tuple[str, ...]

    @property
    def complete(self) -> bool:
        """False when a plan in use has no published or configured price."""
        return not self.unpriced_plans


def seat_rates(tenant_id: str, plans: list[str], start: date, end: date) -> dict[str, int]:
    """Monthly price per plan, for this tenant, over this window.

    A tenant's own rate beats the published default: a negotiated seat price is
    a fact about what they pay, not a less precise guess at it.

    The tenant filter is load-bearing. `SeatPrice.tenant` is NULL for the
    published default and set for a negotiated rate, so an unfiltered query
    applies one customer's contract to every other customer on that plan --
    wrong money, and a leak, because the rate is recoverable by arithmetic.

    Ordering picks the winner outright rather than overwriting as it goes:
    tenant-specific before default, newest before oldest, first one wins. An
    earlier version overwrote on every row, so the *last* row processed won,
    which was the oldest -- a repriced plan billed forever at its launch rate.
    """
    from pricing.models import SeatPrice

    if not plans:
        return {}

    rates: dict[str, int] = {}
    candidates = SeatPrice.objects.filter(
        Q(tenant_id=None) | Q(tenant_id=tenant_id),
        plan__in=plans,
        valid_from__lte=end,
    ).order_by(F("tenant_id").desc(nulls_last=True), "-valid_from")
    for row in candidates:
        if row.valid_to and row.valid_to <= start:
            continue
        rates.setdefault(row.plan, row.usd_micros_per_month)
    return rates


def seat_cost(tenant_id: str, start: date, end: date) -> SeatCost:
    """What the subscription seats cost over the months the window covers.

    Read from the plan history, not from the developer's current plan. Somebody
    who moved from Pro to Max on the 20th paid Pro for the months before it, and
    billing those months at today's plan would restate every earlier total the
    moment they upgraded.

    Bounded below by when we first observed a seat: a rolling thirty-day window
    straddles two calendar months, and charging for a month we never measured
    invents spend rather than reporting it.
    """
    from identity.plan_history import months_in_force
    from tenants.models import Developer

    developer_ids = list(Developer.objects.filter(tenant_id=tenant_id).values_list("pk", flat=True))
    if not developer_ids:
        return SeatCost(0, 0, ())

    months_by_plan: dict[str, int] = {}
    seats = 0
    for developer_id in developer_ids:
        counts = months_in_force(str(developer_id), start, end)
        if counts:
            seats += 1
        for plan, months in counts.items():
            months_by_plan[plan] = months_by_plan.get(plan, 0) + months

    if not months_by_plan:
        return SeatCost(0, 0, ())

    rates = seat_rates(tenant_id, list(months_by_plan), start, end)

    total = 0
    unpriced: list[str] = []
    for plan, months in sorted(months_by_plan.items()):
        rate = rates.get(plan)
        if rate is None:
            unpriced.append(plan)
            continue
        total += rate * months

    return SeatCost(total, seats, tuple(unpriced))


def actual_spend(
    tenant_id: str, start: date, end: date, *, metered_micros: int, seat_covered_micros: int
) -> dict:
    """The headline figure, and what the seats were worth.

    `metered_micros` is money billed per token. `seat_covered_micros` is the
    per-token value of work a seat already paid for -- never money, and never
    added to the total.
    """
    seats = seat_cost(tenant_id, start, end)
    return {
        "total_micros": metered_micros + seats.micros,
        "metered_micros": metered_micros,
        "subscription_micros": seats.micros,
        "seats": seats.seats,
        # Positive is a saving; negative means the seats cost more than the work
        # would have on the API. Not clamped: an underused seat is the one worth
        # reclaiming, and a figure that can only show gains would hide it.
        "saved_micros": seat_covered_micros - seats.micros,
        "at_api_rates_micros": seat_covered_micros,
        # False when a plan in use has no price, so the UI marks the total as a
        # floor instead of presenting an understated figure as exact.
        "complete": seats.complete,
        "unpriced_plans": list(seats.unpriced_plans),
    }


# ---------------------------------------------------------------------------
# The seat ledger
# ---------------------------------------------------------------------------
#
# `actual_spend` answers "did the seats pay for themselves" for the whole
# organisation. It cannot answer "which ones", and that is the question anybody
# holding the number actually has -- this module's own docstring says an
# underused seat is the one worth reclaiming, and until now nothing could point
# at one.
#
# The comparison per seat is the same one the org-level figure makes: what the
# seat cost against what that person's agent work would have cost metered. The
# difference is `__idle__` in the OpenCost sense the buckets module defines --
# paid for, not consumed -- and it is a row rather than a subtraction so that
# sum of parts still equals the invoice.


@dataclass(frozen=True, slots=True)
class Seat:
    developer_id: str
    display_name: str
    plans: tuple[str, ...]
    months: int
    seat_micros: int
    # What this person's seat-covered work would have cost on the API. Never
    # money -- the seat already paid for it -- and never added to a total.
    at_api_rates_micros: int
    priced: bool

    @property
    def idle_micros(self) -> int:
        """Seat money the work did not consume.

        Floored at zero on purpose, unlike the organisation's `saved_micros`.
        A seat that returned more value than it cost is not negatively idle, it
        is simply not idle, and letting one heavy user's surplus cancel a
        colleague's unused seat is the arithmetic that hides the seat worth
        reclaiming.
        """
        return max(0, self.seat_micros - self.at_api_rates_micros)

    @property
    def verdict(self) -> str:
        if not self.priced:
            # No published or negotiated rate for the plan. Saying "idle" would
            # report a seat as wasted when what we lack is its price.
            return "unpriced"
        return "idle" if self.idle_micros else "earning"


@dataclass(frozen=True, slots=True)
class SeatLedger:
    #: One row per seat anybody may be shown. Most idle first.
    seats: tuple[Seat, ...]
    #: Seat money nobody consumed, over *every* seat including withheld ones,
    #: and summed per seat rather than netted across them.
    idle_micros: int
    #: Seats counted in the total above but absent from `seats`, because the
    #: developer objected to individual reporting. Named as a count so the rows
    #: failing to sum to the total is explained rather than looking like a bug.
    withheld_seats: int
    unpriced_plans: tuple[str, ...]


def seat_ledger(tenant_id: str, start: date, end: date, at_api_rates: dict) -> SeatLedger:
    """One row per subscription seat, most idle first.

    `at_api_rates` maps developer id to the per-token value of that person's
    seat-covered work, which the caller reads from ClickHouse -- the same shape
    `actual_spend` takes, and for the same reason: this module never queries the
    fact store, so it stays testable without one.

    Developers with no subscription month in the window are absent rather than
    zero. A metered-only developer has no seat, and a zero-cost row would invite
    the reader to count them as one.

    A developer who has exercised an objection right keeps their seat in the
    total and loses their row. `excluded_from_reporting` says their facts are
    retained in aggregate but never surfaced individually, and money that
    vanished from the total instead would make the organisation's own invoice
    stop reconciling as a side effect of one person's exercise of a right.
    """
    from identity.plan_history import months_in_force
    from tenants.models import Developer

    people = Developer.objects.filter(tenant_id=tenant_id).values_list(
        "pk", "display_name", "excluded_from_reporting"
    )

    counted: list[tuple] = []
    plans_seen: set[str] = set()
    for developer_id, display_name, excluded in people:
        months_by_plan = months_in_force(str(developer_id), start, end)
        if not months_by_plan:
            continue
        plans_seen.update(months_by_plan)
        counted.append((developer_id, display_name or "", excluded, months_by_plan))

    rates = seat_rates(tenant_id, sorted(plans_seen), start, end)

    shown: list[Seat] = []
    idle_total, withheld = 0, 0
    unpriced: set[str] = set()

    for developer_id, display_name, excluded, months_by_plan in counted:
        cost, priced = 0, True
        for plan, months in months_by_plan.items():
            rate = rates.get(plan)
            if rate is None:
                unpriced.add(plan)
                priced = False
                continue
            cost += rate * months

        seat = Seat(
            developer_id=str(developer_id),
            display_name=display_name,
            plans=tuple(sorted(months_by_plan)),
            months=sum(months_by_plan.values()),
            seat_micros=cost,
            at_api_rates_micros=int(at_api_rates.get(str(developer_id), 0)),
            priced=priced,
        )
        idle_total += seat.idle_micros
        if excluded:
            withheld += 1
        else:
            shown.append(seat)

    # Most idle first: the list exists to be acted on from the top.
    shown.sort(key=lambda seat: (-seat.idle_micros, seat.display_name))
    return SeatLedger(
        seats=tuple(shown),
        idle_micros=idle_total,
        withheld_seats=withheld,
        unpriced_plans=tuple(sorted(unpriced)),
    )
