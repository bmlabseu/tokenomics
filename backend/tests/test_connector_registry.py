"""Every shipped provider is registered by app start-up, not by a test import.

A provider registers itself when its module is imported. If nothing imports the
package at start-up, a fresh web or worker process reports no providers, the
connectors page is empty, and every scheduled sync fails with "Unknown
provider" -- while the test suite stays green because each provider's own test
module imports it. So this test must not import any provider module itself.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]

EXPECTED = {
    "anthropic_claude_code",
    "aws_bedrock",
    "google_vertex_agent_engine",
    "mistral",
    "deepseek",
}


def test_a_fresh_process_knows_every_shipped_provider():
    script = (
        "import django, os; "
        "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.test'); "
        "django.setup(); from connectors import base; "
        "print(','.join(sorted(c.key for c in base.available())))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], cwd=BACKEND, capture_output=True, text=True, check=True
    )
    keys = set(out.stdout.strip().split(","))
    missing = EXPECTED - keys
    assert not missing, f"not registered at start-up: {sorted(missing)} (got {sorted(keys)})"
