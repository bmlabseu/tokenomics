"""The write side of ClickHouse.

Reads go through `analytics.guard.TenantQuery`, which is read-only by
construction and refuses SQL without a tenant filter -- exactly right for the
API and exactly wrong for DDL, mirrors and rollups.
"""

from __future__ import annotations

import clickhouse_connect
from django.conf import settings


def write_client(database: str | None = None):
    return clickhouse_connect.get_client(
        host=settings.CLICKHOUSE_HOST,
        port=settings.CLICKHOUSE_PORT,
        username=settings.CLICKHOUSE_USER,
        password=settings.CLICKHOUSE_PASSWORD,
        database=database or settings.CLICKHOUSE_DATABASE,
    )
