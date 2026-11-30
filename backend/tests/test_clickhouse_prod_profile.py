"""The production ClickHouse profile: a least-privilege read user is optional
to configure, and the server enforces `readonly` independently of whatever
client-side settings `analytics.guard.TenantQuery` happens to send.
"""

from __future__ import annotations

import contextlib

import clickhouse_connect
import pytest
from django.conf import settings

from analytics import guard
from tests import test_analytics_clickhouse as harness

ch_conn = harness.ch_conn
ch_server = harness.ch_server


def test_falls_back_to_the_writer_credential_when_no_read_user_is_configured(monkeypatch):
    monkeypatch.setattr(settings, "CLICKHOUSE_READ_USER", "")
    monkeypatch.setattr(settings, "CLICKHOUSE_READ_PASSWORD", "")
    monkeypatch.setattr(settings, "CLICKHOUSE_USER", "tokenomics")
    monkeypatch.setattr(settings, "CLICKHOUSE_PASSWORD", "writer-secret")

    assert guard._read_credentials() == ("tokenomics", "writer-secret")


def test_prefers_the_configured_read_user(monkeypatch):
    monkeypatch.setattr(settings, "CLICKHOUSE_READ_USER", "tokenomics_ro")
    monkeypatch.setattr(settings, "CLICKHOUSE_READ_PASSWORD", "reader-secret")
    monkeypatch.setattr(settings, "CLICKHOUSE_USER", "tokenomics")
    monkeypatch.setattr(settings, "CLICKHOUSE_PASSWORD", "writer-secret")

    assert guard._read_credentials() == ("tokenomics_ro", "reader-secret")


@pytest.mark.clickhouse
def test_a_readonly_user_cannot_write_against_the_real_server(ch_conn, ch_server):
    """Client-side settings (TenantQuery pins readonly=2 on every connection
    it opens) are a request the caller makes of itself; this proves the
    ceiling holds even for a client that never went near TenantQuery at all
    -- the independent enforcement deploy/clickhouse/prod-users.xml's
    `tokenomics_read` profile exists to provide in production.

    Settings are inlined on `CREATE USER` (`SETTINGS readonly = 2 READONLY`)
    rather than referencing the `tokenomics_read` profile from prod-users.xml: that
    profile is only mounted into the production compose file's container, and
    this test runs against whatever server `ch_conn` resolves to (dev compose
    included), so it must not depend on prod-only config being present.
    """
    username, password, scratch_db = (
        "tokenomics_ro_test",
        "test-only-not-a-real-secret",
        "tokenomics_ro_test_scratch",
    )
    try:
        ch_server.command(
            f"CREATE USER IF NOT EXISTS {username} IDENTIFIED BY '{password}' "
            "SETTINGS readonly = 2 READONLY"
        )
        # Granted full access to a scratch database specifically so the
        # write attempt below fails on `readonly`, not merely on the
        # "fresh user with no GRANTs" privilege check every new user would
        # fail regardless of the setting under test.
        ch_server.command(f"CREATE DATABASE IF NOT EXISTS {scratch_db}")
        ch_server.command(f"GRANT ALL ON {scratch_db}.* TO {username}")
    except Exception as exc:
        with contextlib.suppress(Exception):
            ch_server.command(f"DROP DATABASE IF EXISTS {scratch_db}")
        with contextlib.suppress(Exception):
            ch_server.command(f"DROP USER IF EXISTS {username}")
        pytest.skip(f"Server refuses user DDL: {exc}")

    try:
        ro_client = clickhouse_connect.get_client(
            host=ch_conn["host"],
            port=ch_conn["port"],
            username=username,
            password=password,
            database=scratch_db,
        )
        with pytest.raises(Exception, match=r"(?i)readonly|read.only|read only"):
            ro_client.command(f"CREATE TABLE {scratch_db}.t (x UInt8) ENGINE = Memory")
    finally:
        # A server that allowed CREATE USER but not DROP USER (CI's grant set)
        # must not turn a passed assertion into a cleanup failure.
        with contextlib.suppress(Exception):
            ch_server.command(f"DROP DATABASE IF EXISTS {scratch_db}")
        with contextlib.suppress(Exception):
            ch_server.command(f"DROP USER IF EXISTS {username}")
