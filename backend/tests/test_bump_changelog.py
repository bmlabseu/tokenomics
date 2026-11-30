"""scripts/bump-changelog.py: the substitution `make release` depends on.

A wrong regex or a silently-skipped rename here means `make release` commits
a CHANGELOG.md that still says [Unreleased] for the version being tagged --
the file loaded by path for the same reason test_release_compose.py loads
its script that way: the filename is not a valid module name.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "bump-changelog.py"

_spec = importlib.util.spec_from_file_location("bump_changelog", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
bump_changelog = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump_changelog)


def test_unreleased_becomes_a_dated_version_heading():
    text = "# Changelog\n\n## [Unreleased]\n\n- Something.\n"

    result = bump_changelog.bump(text, "1.2.3", "2026-09-01")

    assert "## [Unreleased]" in result  # left behind, empty, for future work
    assert "## [1.2.3] - 2026-09-01" in result
    assert result.index("## [Unreleased]") < result.index("## [1.2.3]")
    # The existing entries move under the new dated heading, not the old one.
    assert result.index("## [1.2.3]") < result.index("- Something.")


def test_missing_unreleased_section_fails_loudly():
    with pytest.raises(ValueError, match="Unreleased"):
        bump_changelog.bump("# Changelog\n\n## [1.0.0] - 2026-01-01\n", "1.2.3", "2026-09-01")


def test_a_version_already_in_the_changelog_refuses_to_double_release():
    text = "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-08-01\n"

    with pytest.raises(ValueError, match=r"1\.2\.3"):
        bump_changelog.bump(text, "1.2.3", "2026-09-01")


def test_main_writes_the_file_and_reports_the_change(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n- Entry.\n")

    exit_code = bump_changelog.main(
        ["1.0.0", "--changelog", str(changelog), "--date", "2026-09-01"]
    )

    assert exit_code == 0
    assert "## [1.0.0] - 2026-09-01" in changelog.read_text()


def test_main_exits_nonzero_and_leaves_the_file_alone_on_a_bad_changelog(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    original = "# Changelog\n\n## [1.0.0] - 2026-01-01\n"
    changelog.write_text(original)

    exit_code = bump_changelog.main(["1.2.3", "--changelog", str(changelog)])

    assert exit_code == 1
    assert changelog.read_text() == original
