"""scripts/make-release-compose.py stays honest against the real compose file.

Testing against a fixture instead of docker-compose.yml itself would keep
passing after someone reshapes the real file's `build:` blocks, and the
release workflow would then silently ship a docker-compose.release.yml that
still says `build:` -- exactly the failure mode render() is written to raise
on instead.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "make-release-compose.py"

# The script's filename is not a valid module name (a hyphen), so it is
# loaded by path rather than imported normally -- the same trick the script
# would need if it were ever turned into an importable package, which it
# deliberately is not (see its own module docstring on staying stdlib-only
# and self-contained).
_spec = importlib.util.spec_from_file_location("make_release_compose", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
make_release_compose = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_release_compose)


@pytest.fixture
def compose_source() -> str:
    return (REPO_ROOT / "docker-compose.yml").read_text()


def test_every_build_block_in_the_real_compose_file_becomes_a_pinned_image(compose_source):
    rendered = make_release_compose.render(compose_source, "v9.9.9")

    assert "build:" not in rendered
    assert "image: ghcr.io/bmlabseu/tokenomics:v9.9.9" in rendered
    assert "image: ghcr.io/bmlabseu/tokenomics-frontend:v9.9.9" in rendered


def test_nothing_else_in_the_file_changes(compose_source):
    rendered = make_release_compose.render(compose_source, "v1.0.0")

    source_lines = compose_source.splitlines()
    rendered_lines = rendered.splitlines()
    assert len(source_lines) == len(rendered_lines)

    changed = [
        (before, after)
        for before, after in zip(source_lines, rendered_lines, strict=True)
        if before != after
    ]
    # Exactly the backend build: line (inherited by every service under the
    # shared x-app anchor) and the frontend service's own build: line.
    assert len(changed) == 2
    for before, after in changed:
        assert "build:" in before
        assert after.strip().startswith("image: ghcr.io/bmlabseu/tokenomics")


def test_the_result_is_valid_yaml():
    yaml = pytest.importorskip("yaml")
    rendered = make_release_compose.render((REPO_ROOT / "docker-compose.yml").read_text(), "v1.2.3")

    parsed = yaml.safe_load(rendered)

    assert parsed["services"]["web"]["image"] == "ghcr.io/bmlabseu/tokenomics:v1.2.3"
    assert parsed["services"]["frontend"]["image"] == "ghcr.io/bmlabseu/tokenomics-frontend:v1.2.3"
    # migrate, worker and beat inherit `image:` from the same x-app anchor
    # web does -- the release compose has no `build:` key left anywhere for
    # any of them to fall back to.
    for service in ("migrate", "worker", "beat", "otlp-writer", "otlp-writer-metrics"):
        assert parsed["services"][service]["image"] == "ghcr.io/bmlabseu/tokenomics:v1.2.3"
        assert "build" not in parsed["services"][service]


def test_a_reshaped_compose_file_with_no_recognisable_build_block_fails_loudly():
    with pytest.raises(ValueError, match="tokenomics-frontend"):
        make_release_compose.render(
            "services:\n  web:\n    build: {context: ., dockerfile: Dockerfile}\n",
            "v1.0.0",
        )


def test_a_compose_file_with_neither_build_block_fails_on_the_first_missing_one():
    with pytest.raises(ValueError, match=r"tokenomics\b"):
        make_release_compose.render("services:\n  web:\n    image: already-pinned\n", "v1.0.0")
