"""OpenCost's reserved allocation vocabulary.

These are row keys, never nulls: modelling them as rows makes
"sum of parts == invoice" a testable invariant instead of an aspiration.
"""

from __future__ import annotations

# Measured, but no attributing link was found.
UNALLOCATED = "__unallocated__"
# Deliberately spread across subjects by a share coefficient.
SHARED = "__shared__"
# Paid for and not consumed -- seats, subscriptions, committed spend.
IDLE = "__idle__"
# The share of a pool belonging to subjects a filter excluded. Computed so the
# kept subjects' numbers do not move, then dropped.
FILTERED = "__filtered__"
# A subject exists but resolves to no owner -- an unmatched developer, a team
# with no enrollment. Distinct from UNALLOCATED, where the spend itself has no
# link. Mirrors identity.models.UNASSIGNED, which is the same idea one layer up.
UNASSIGNED = "__unassigned__"
# Measured, and deliberately not attributed: the session was in a repository
# outside what this organisation collects. Distinct from UNALLOCATED, where we
# tried to find a link and failed -- here we declined to look. Keeping it as a
# row is what stops the previous repository's interval running on through the
# gap and billing a side project to a colleague's pull request.
UNSCOPED = "__unscoped__"
# Measured, attributed, and deliberately not named: the developer exercised an
# objection right, so `Developer.excluded_from_reporting` is set. Their spend
# stays in every total it was already in -- "retained in aggregate, never
# surfaced individually" -- and their identity is replaced by this key wherever
# a total is derived from the same rows the names come from.
WITHHELD = "__withheld__"

RESERVED = (UNALLOCATED, SHARED, IDLE, FILTERED, UNASSIGNED, UNSCOPED, WITHHELD)


def is_reserved(key: str) -> bool:
    return key in RESERVED
