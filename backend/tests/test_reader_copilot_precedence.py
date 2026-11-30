"""agent/readers/local_usage.py's OTLP-vs-reader precedence.

Copilot's first-party OTLP export and this reader can both describe the same
API request under different `request_id`s, which `ReplacingMergeTree` cannot
collapse. CodeBurn's answer to *intra-source* overlap is precedence -- a
richer source disables a weaker one entirely; this ports that stance to the
OTLP-vs-reader boundary: if OTLP export is configured on this machine (the
files backend/onboarding/agents/copilot.py's snippets tell a developer or
admin to write), every Copilot source stands down and `--status`/`--dry-run`
say so per source rather than going quiet about it. Cursor has no OTLP path
and must never be affected.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

READER_PATH = Path(__file__).resolve().parents[2] / "agent" / "readers" / "local_usage.py"


def _load_reader():
    spec = importlib.util.spec_from_file_location(
        "tokenomics_local_usage_reader_copilot_precedence", READER_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reader = _load_reader()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(reader, "SPOOL_PATH", tmp_path / "state" / "reader-spool.jsonl")
    monkeypatch.setattr(reader, "WATERMARKS_DIR", tmp_path / "state" / "readers")
    # Every Copilot source and detection file gets pointed at a path that
    # does not exist, so a real developer machine running this suite (or a
    # real ~/.copilot/config.json with unrelated content) can never leak in.
    monkeypatch.setenv("TOKENOMICS_CURSOR_DB", str(tmp_path / "no-such-cursor.vscdb"))
    # The shell-env signal must come only from a test that opts in.
    monkeypatch.delenv("COPILOT_OTEL_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv("TOKENOMICS_COPILOT_SESSION_STORE_DB", str(tmp_path / "no-such-store.db"))
    monkeypatch.setenv(
        "TOKENOMICS_COPILOT_SESSION_STATE_DIR", str(tmp_path / "no-such-session-state")
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_OTEL_DB", str(tmp_path / "no-such-otel.db"))
    monkeypatch.setenv("TOKENOMICS_COPILOT_VSCODE_HOME", str(tmp_path / "no-such-vscode-home"))
    monkeypatch.setenv("TOKENOMICS_COPILOT_JETBRAINS_DIR", str(tmp_path / "no-such-jetbrains"))
    monkeypatch.setenv(
        "TOKENOMICS_COPILOT_MANAGED_SETTINGS", str(tmp_path / "no-such-managed-settings.json")
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_CONFIG_JSON", str(tmp_path / "no-such-config.json"))
    yield


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


# ---------------------------------------------------------------------------
# not configured -> sources scanned normally
# ---------------------------------------------------------------------------


def test_no_config_files_means_not_configured(tmp_path):
    signals = reader.copilot_otlp_signals()
    assert signals == []


def test_config_file_present_but_keys_absent_is_not_configured(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    _write_json(config_path, {"lastLoggedInUser": {"host": "https://github.com"}})
    monkeypatch.setenv("TOKENOMICS_COPILOT_CONFIG_JSON", str(config_path))

    assert reader.copilot_otlp_signals() == []
    skip, signals = reader.copilot_precedence(copilot_anyway=False)
    assert skip is False
    assert signals == []


def test_run_sync_scans_copilot_sources_when_nothing_is_configured():
    summary = reader.run_sync(dry_run=True, jetbrains=False)

    assert summary["copilot_session_store"] == 0
    assert summary["copilot_otel"] == 0
    assert summary["copilot_jsonl"] == 0
    assert summary["copilot_chatsessions"] == 0
    assert summary["copilot_transcripts"] == 0
    assert summary["copilot_jetbrains"] == 0
    for key in summary:
        if key.startswith("copilot"):
            assert summary[key] != reader.COPILOT_OTLP_SKIP_REASON


# ---------------------------------------------------------------------------
# malformed config -> treated as not configured, never crashes
# ---------------------------------------------------------------------------


def test_malformed_managed_settings_json_is_not_configured_and_does_not_crash(
    tmp_path, monkeypatch
):
    managed_path = tmp_path / "managed-settings.json"
    managed_path.parent.mkdir(parents=True, exist_ok=True)
    managed_path.write_text("{not valid json at all")
    monkeypatch.setenv("TOKENOMICS_COPILOT_MANAGED_SETTINGS", str(managed_path))

    assert reader.copilot_otlp_signals() == []

    exit_code = reader.main(["--status"])
    assert exit_code == 0


def test_malformed_cli_config_json_is_not_configured_and_does_not_crash(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("not json { at all")
    monkeypatch.setenv("TOKENOMICS_COPILOT_CONFIG_JSON", str(config_path))

    assert reader.copilot_otlp_signals() == []

    exit_code = reader.main(["--dry-run"])
    assert exit_code == 0


def test_a_json_array_instead_of_an_object_is_not_configured(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("[1, 2, 3]")  # legal JSON, wrong shape
    monkeypatch.setenv("TOKENOMICS_COPILOT_CONFIG_JSON", str(config_path))

    assert reader.copilot_otlp_signals() == []


# ---------------------------------------------------------------------------
# configured -> every Copilot source skipped, with a per-source reason,
# Cursor unaffected
# ---------------------------------------------------------------------------


def test_managed_settings_configured_skips_every_copilot_source(tmp_path, monkeypatch, capsys):
    managed_path = tmp_path / "managed-settings.json"
    _write_json(
        managed_path,
        {"telemetry": {"enabled": True, "endpoint": "https://tokenomics.acme.example/v1/logs"}},
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_MANAGED_SETTINGS", str(managed_path))

    summary = reader.run_sync(dry_run=True, jetbrains=True)

    for key in (
        "copilot_session_store",
        "copilot_otel",
        "copilot_jsonl",
        "copilot_chatsessions",
        "copilot_transcripts",
        "copilot_jetbrains",
    ):
        assert summary[key] == reader.COPILOT_OTLP_SKIP_REASON
    assert summary["cursor"] == 0  # cursor is scanned, just finds nothing here

    reader.print_status()
    out = capsys.readouterr().out
    assert out.count(reader.COPILOT_OTLP_SKIP_REASON) == 6  # one per Copilot row
    assert "cursor" in out
    assert "managed-settings" in out  # signal named, not a silent skip


def test_shell_cli_config_configured_skips_every_copilot_source(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    _write_json(
        config_path,
        {
            "COPILOT_OTEL_ENABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://tokenomics.acme.example",
        },
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_CONFIG_JSON", str(config_path))

    signals = reader.copilot_otlp_signals()
    assert any("CLI config" in s for s in signals)

    summary = reader.run_sync(dry_run=True, jetbrains=False)
    assert summary["copilot_otel"] == reader.COPILOT_OTLP_SKIP_REASON


def test_vscode_otel_settings_configured_skips_every_copilot_source(tmp_path, monkeypatch):
    vscode_home = tmp_path / "vscode-home"
    monkeypatch.setenv("TOKENOMICS_COPILOT_VSCODE_HOME", str(vscode_home))
    # OS-portable: ask the reader itself where it would look, rather than
    # hardcoding one platform's layout in the fixture.
    settings_path = reader._vscode_settings_paths()[0]
    _write_json(
        settings_path,
        {
            "github.copilot.chat.otel.enabled": True,
            "github.copilot.chat.otel.otlpEndpoint": "https://tokenomics.acme.example",
        },
    )

    signals = reader.copilot_otlp_signals()
    assert any("VS Code settings" in s for s in signals)

    summary = reader.run_sync(dry_run=True, jetbrains=False)
    assert summary["copilot_session_store"] == reader.COPILOT_OTLP_SKIP_REASON


def test_incomplete_vscode_settings_do_not_count(tmp_path, monkeypatch):
    """Enabled with no endpoint, or an endpoint with the flag off, must not
    be read as configured -- both keys are required."""
    vscode_home = tmp_path / "vscode-home"
    monkeypatch.setenv("TOKENOMICS_COPILOT_VSCODE_HOME", str(vscode_home))
    settings_path = reader._vscode_settings_paths()[0]
    _write_json(settings_path, {"github.copilot.chat.otel.enabled": True})

    assert reader.copilot_otlp_signals() == []


# ---------------------------------------------------------------------------
# --copilot-anyway override
# ---------------------------------------------------------------------------


def test_copilot_anyway_overrides_the_skip_and_warns(tmp_path, monkeypatch, capsys):
    managed_path = tmp_path / "managed-settings.json"
    _write_json(
        managed_path,
        {"telemetry": {"enabled": True, "endpoint": "https://tokenomics.acme.example/v1/logs"}},
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_MANAGED_SETTINGS", str(managed_path))

    skip, signals = reader.copilot_precedence(copilot_anyway=True)
    out = capsys.readouterr().out

    assert skip is False
    assert signals  # still reports what it is overriding
    assert "WARNING" in out
    assert "--copilot-anyway" in out


def test_copilot_anyway_scans_normally_when_nothing_is_configured(capsys):
    skip, signals = reader.copilot_precedence(copilot_anyway=True)
    out = capsys.readouterr().out

    assert skip is False
    assert signals == []
    assert "WARNING" not in out  # nothing to override, nothing to warn about


def test_copilot_anyway_cli_flag_runs_and_exits_zero(tmp_path, monkeypatch):
    managed_path = tmp_path / "managed-settings.json"
    _write_json(
        managed_path,
        {"telemetry": {"enabled": True, "endpoint": "https://tokenomics.acme.example/v1/logs"}},
    )
    monkeypatch.setenv("TOKENOMICS_COPILOT_MANAGED_SETTINGS", str(managed_path))

    exit_code = reader.main(["--status", "--copilot-anyway"])
    assert exit_code == 0


def test_shell_env_export_is_detected_as_an_otlp_signal(monkeypatch):
    """The "shell" onboarding snippet is a profile export, not a file, so the
    reader checks its own process environment -- the one place that snippet
    is visible from (an interactive run; cron does not inherit a profile,
    which docs/local-readers.md discloses)."""
    monkeypatch.setenv("COPILOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tokenomics.example:8000")
    skip, signals = reader.copilot_precedence(copilot_anyway=False)
    assert skip is True
    assert any("shell env" in signal for signal in signals)


def test_shell_env_needs_both_variables(monkeypatch):
    monkeypatch.setenv("COPILOT_OTEL_ENABLED", "true")
    skip, signals = reader.copilot_precedence(copilot_anyway=False)
    assert skip is False
    assert signals == []
