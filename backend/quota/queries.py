"""The one guarded way to read `quota_snapshot`.

Every read goes through `analytics.guard.TenantQuery`, same as every other
analytical query in this codebase -- it refuses SQL that does not bind
`{tenant_id:String}`, so a query that forgets tenant scoping fails in a unit
test, not in production. This module lives outside `backend/analytics`
because the read API for this feature is being kept separate from the
dashboard-facing query layer this wave (see the wave's own brief); it still
leans on the guard rather than reaching for `clickhouse_connect` directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from analytics.guard import TenantQuery
from quota.pace import compute_pace

TABLE = "quota_snapshot"

# `limit` is a reserved word in ClickHouse's SELECT grammar; the wire and the
# read API both call the field `limit`, but the column underneath is
# `limit_value` (see the 0029 migration) so no query here ever has to
# backtick-quote a keyword.
_LATEST_SQL = f"""
SELECT
    provider,
    window_kind,
    argMax(used, ingested_at) AS used,
    argMax(limit_value, ingested_at) AS limit_value,
    argMax(resets_at, ingested_at) AS resets_at,
    argMax(captured_at, ingested_at) AS captured_at,
    argMax(source, ingested_at) AS source
FROM {TABLE}
WHERE tenant_id = {{tenant_id:String}}
GROUP BY provider, window_kind
ORDER BY provider, window_kind
"""  # noqa: S608 -- tenant_id is the only bound value; TABLE is a module constant


@dataclass
class Metric:
    """The envelope every numeric field travels in (CLAUDE.md invariant 6).

    `attribution` is always empty here: a quota snapshot has no
    developer/repo/PR to attribute to by construction -- see the 0029
    migration's note on why this table carries no per-developer identity.
    `estimated` stays False: every row is a `source: "live"` read off the
    vendor's own usage endpoint, never a derived guess. `suppressed` stays
    False for the same reason -- there is nothing here small enough, or
    individual enough, for CLAUDE.md invariant 8's suppression to apply to.
    """

    value: float | None
    unit: str
    attribution: dict = field(default_factory=dict)
    estimated: bool = False
    suppressed: bool = False

    def as_dict(self) -> dict:
        return {
            "value": self.value,
            "unit": self.unit,
            "attribution": self.attribution,
            "estimated": self.estimated,
            "suppressed": self.suppressed,
        }


def _metric(value: float | None, unit: str) -> dict:
    return Metric(value=value, unit=unit).as_dict()


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def latest_snapshots(tenant_id: str, *, now: datetime | None = None) -> list[dict]:
    """One row per (provider, window_kind) this tenant has ever reported,
    each figure enveloped and carrying a pace projection when the guards in
    `quota.pace` allow one."""
    now = now or datetime.now(UTC)
    rows = TenantQuery(tenant_id).run(_LATEST_SQL)

    snapshots = []
    for row in rows:
        used = float(row["used"])
        limit_value = row["limit_value"]
        limit_value = float(limit_value) if limit_value is not None else None
        # clickhouse-connect hands back naive datetimes for DateTime64 (the
        # column carries no timezone of its own); every value this codebase
        # writes into one is UTC, so naive here always means UTC, never "no
        # timezone information at all".
        resets_at = _as_utc(row["resets_at"])
        captured_at = _as_utc(row["captured_at"])

        unit = "credits" if row["window_kind"] == "credits" else "percent"
        pace = compute_pace(
            used=used,
            limit_value=limit_value,
            window_kind=row["window_kind"],
            resets_at=resets_at,
            now=now,
        )

        snapshots.append(
            {
                "provider": row["provider"],
                "window_kind": row["window_kind"],
                "used": _metric(used, unit),
                "limit": _metric(limit_value, unit),
                "resets_at": resets_at.isoformat() if resets_at else None,
                "captured_at": captured_at.isoformat() if captured_at else None,
                "source": row["source"],
                "pace": pace.as_dict() if pace else None,
            }
        )
    return snapshots
