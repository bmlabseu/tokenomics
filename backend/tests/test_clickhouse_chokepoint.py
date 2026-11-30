"""The ClickHouse chokepoint is enforced by a test, not by review.

CLAUDE.md invariant 2: every analytical query goes through `TenantQuery`, which
refuses SQL that does not bind `{tenant_id:String}`. That guarantee is worth
nothing if a new module can `import clickhouse_connect` and query around the
door. So the direct import is allowed only in the three places that genuinely
need it: the read chokepoint (`analytics.guard`), the write-side client factory
(`analytics.ch`), and the OTLP writer (a write side that does no analytical
reads). Anything else must fail here.

Note this is about source, not tests: the tests that spin up a throwaway
ClickHouse for fixtures are excluded because asserting *with* a real server is
the whole point of those files.
"""

from __future__ import annotations

from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

# Direct imports are the gate for reads; the write side legitimately owns a
# client and is listed explicitly so a rename surfaces here rather than
# silently opening a second door.
ALLOWED = {
    "analytics/guard.py",
    "analytics/ch.py",
    "otlp/management/commands/otlp_writer.py",
}


def _direct_importers() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for path in BACKEND.rglob("*.py"):
        relative = path.relative_to(BACKEND).as_posix()
        if relative.startswith("tests/"):
            continue
        for line in path.read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith("import clickhouse_connect") or stripped.startswith(
                "from clickhouse_connect import"
            ):
                out.setdefault(relative, []).append(stripped)
    return out


def test_clickhouse_connect_is_only_imported_by_the_chokepoint_and_write_side():
    importers = _direct_importers()
    offenders = {path: lines for path, lines in importers.items() if path not in ALLOWED}
    assert not offenders, (
        "clickhouse_connect may only be imported by analytics.guard, analytics.ch and "
        "otlp_writer. Every analytical read must go through TenantQuery; importing the "
        f"driver elsewhere bypasses it. Offenders: {sorted(offenders)}"
    )


def test_the_chokepoint_modules_still_exist():
    """Guards the guard: a rename of the allowed modules must not silently pass.

    If someone renames the chokepoint, the allowlist above should be wrong and
    this fails, rather than quietly letting a new import path through.
    """
    for relative in ALLOWED:
        assert (BACKEND / relative).exists(), f"{relative} is gone; update the allowlist"
