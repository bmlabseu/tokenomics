"""GITHUB_APP_PRIVATE_KEY_B64: the one encoding that survives a `.env` file and
a compose `environment:` block intact (see `config/settings/base.py`'s
comment). Settings modules are evaluated once at process start, so the only
honest way to test "does this raise/decode correctly" is a fresh interpreter
per case -- exactly what `docker-compose.yml`'s own fail-closed guards are
proved with in `.github/workflows/ci.yml`'s `compose` job.
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys

PEM = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n"

BASE_ENV = {
    "PATH": os.environ.get("PATH", ""),
    "DJANGO_SETTINGS_MODULE": "config.settings.dev",
    "DJANGO_SECRET_KEY": "test-only",
    "DATABASE_URL": os.environ["DATABASE_URL"],
    "REDIS_URL": os.environ["REDIS_URL"],
    "CLICKHOUSE_HOST": os.environ.get("CLICKHOUSE_HOST", "localhost"),
    "CLICKHOUSE_USER": os.environ.get("CLICKHOUSE_USER", "tokenomics"),
    "CLICKHOUSE_PASSWORD": os.environ.get("CLICKHOUSE_PASSWORD", "tokenomics"),
}

CHECK = (
    "import django; django.setup(); from django.conf import settings; "
    "print(settings.GITHUB_APP_PRIVATE_KEY, end='')"
)


def _run(extra_env: dict) -> subprocess.CompletedProcess:
    backend_dir = os.path.join(os.path.dirname(__file__), "..")
    return subprocess.run(  # noqa: S603 -- fixed argv, no shell, test-only
        [sys.executable, "-c", CHECK],
        cwd=backend_dir,
        env={**BASE_ENV, **extra_env},
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_b64_variable_decodes_to_the_pem():
    encoded = base64.b64encode(PEM.encode()).decode()

    result = _run({"GITHUB_APP_PRIVATE_KEY_B64": encoded})

    assert result.returncode == 0, result.stderr
    assert result.stdout == PEM


def test_setting_both_variables_at_once_refuses_to_start():
    encoded = base64.b64encode(PEM.encode()).decode()

    result = _run({"GITHUB_APP_PRIVATE_KEY_B64": encoded, "GITHUB_APP_PRIVATE_KEY": "x"})

    assert result.returncode != 0
    assert "GITHUB_APP_PRIVATE_KEY_B64" in result.stderr


def test_invalid_base64_refuses_to_start_rather_than_crash_at_first_use():
    result = _run({"GITHUB_APP_PRIVATE_KEY_B64": "not-valid-base64!!"})

    assert result.returncode != 0
    assert "GITHUB_APP_PRIVATE_KEY_B64" in result.stderr


def test_neither_variable_set_leaves_the_key_empty():
    result = _run({})

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
