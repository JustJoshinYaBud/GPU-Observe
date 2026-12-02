"""Tests for tools/preflight.py - the pre-push / pre-release gate.

A gate nobody has seen fail is decoration: these tests feed it the mistakes it
claims to catch (a stale repository owner, a build artifact in git, a dead
README screenshot, a CHANGELOG section that does not match the version) and
assert it reports them.

    python -m pytest tests -q
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import preflight  # noqa: E402  (path is set up above)


# ---------------------------------------------------------------------------
# CHANGELOG extraction - the release body comes from this
# ---------------------------------------------------------------------------

CHANGELOG = """# Changelog

## [Unreleased]

### Fixed
- something small.

## [1.0.0] - 2026-12-01

### Added
- VRAM Insights.

## [0.2.0] - 2026-11-29

### Added
- LLM Insights.
"""


def test_changelog_section_returns_only_that_version():
    body = preflight.changelog_section(CHANGELOG, "1.0.0")
    assert "VRAM Insights" in body
    assert "LLM Insights" not in body
    assert "### Added" in body


def test_changelog_section_is_none_for_an_unreleased_version():
    assert preflight.changelog_section(CHANGELOG, "1.0.1") is None


def test_changelog_section_handles_the_last_section_at_eof():
    assert "LLM Insights" in preflight.changelog_section(CHANGELOG, "0.2.0")


# ---------------------------------------------------------------------------
# Repository slug - caught the real install/gpu-observe.iss bug
# ---------------------------------------------------------------------------

def test_stale_owner_urls_flags_a_foreign_owner():
    texts = {"install/gpu-observe.iss":
             '#define AppURL "https://github.com/zambo/gpu-observe"'}
    wrong = preflight.stale_owner_urls(texts, "JustJoshinYaBud")
    assert wrong == ["install/gpu-observe.iss: github.com/zambo/gpu-observe"]


def test_stale_owner_urls_accepts_the_real_slug_and_other_projects():
    texts = {
        "README.md": "[release](https://github.com/JustJoshinYaBud/GPU-Observe/releases) "
                     "[llama.cpp](https://github.com/ggml-org/llama.cpp)",
        "install/install.ps1": "[string]$Repo = 'JustJoshinYaBud/GPU-Observe'",
    }
    assert preflight.stale_owner_urls(texts, "JustJoshinYaBud") == []


def test_stale_owner_urls_ignores_commented_out_examples():
    texts = {"tools/publish.ps1":
             "#   .\\tools\\publish.ps1 -Repo yourname/GPU-Observe\n"
             "$repo = $args[0]"}
    assert preflight.stale_owner_urls(texts, "JustJoshinYaBud") == []


# ---------------------------------------------------------------------------
# Junk detection - what must never be committed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "dist/GPU-Observe.exe",
    "build/app/x.toc",
    "GPU-Observe.spec",
    "gpu-observe.log",
    "gpu-observe.ini",
    "context.md",
    "tests/__pycache__/test_x.cpython-313.pyc",
    "docs/_scratch.png",
])
def test_is_junk_catches_publishable_junk(path):
    assert preflight.is_junk(path) is True


@pytest.mark.parametrize("path", [
    "gpu_observe.py",
    "README.md",
    "assets/gpu-observe.ico",
    "_build_info.py",
    "PYTHON-LICENSE.txt",
    "docs/info-tab.png",
])
def test_is_junk_leaves_real_files_alone(path):
    assert preflight.is_junk(path) is False


# ---------------------------------------------------------------------------
# README links - screenshots rot silently
# ---------------------------------------------------------------------------

def test_dead_relative_links_flags_a_missing_screenshot():
    dead = preflight.dead_relative_links("![x](docs/does-not-exist.png)")
    assert dead == ["docs/does-not-exist.png"]


def test_dead_relative_links_accepts_real_files_anchors_and_urls():
    text = ("![real](docs/info-tab.png) "
            "[anchor](#updates) "
            "[doc](README.md#install) "
            "[site](https://example.com/missing.png) "
            "[mail](mailto:a@b.c)")
    assert preflight.dead_relative_links(text) == []


# ---------------------------------------------------------------------------
# Version literals - the check that catches "the files still say 0.2.0"
# ---------------------------------------------------------------------------

def test_version_literals_flags_a_stale_release_number():
    offenders = preflight.version_literals({"AGENTS.md": "GPU Observe v0.2.0\n"}, "1.1")
    assert offenders == ["AGENTS.md:1: v0.2.0"]


def test_version_literals_accepts_the_current_line_and_its_builds():
    text = "line v1.1, build 1.1.42, tag v1.1.3, file version 1.1.3.0\n"
    assert preflight.version_literals({"README.md": text}, "1.1") == []


def test_version_literals_accepts_third_party_versions():
    text = ("gputaskman 0.4.5, LibreHardwareMonitorLib 0.9.6,\n"
            "Framework64\\v4.0.30319, 127.0.0, driver 32.0.16, example 0.3.1\n")
    assert preflight.version_literals({"AGENTS.md": text}, "1.1") == []


def test_scanned_text_files_skips_history_and_tests():
    files = preflight.scanned_text_files(
        ["CHANGELOG.md", "tests/test_x.py", "docs/info-tab.png", "README.md"])
    assert "CHANGELOG.md" not in files
    assert "tests/test_x.py" not in files
    assert "docs/info-tab.png" not in files
    assert "README.md" in files


# ---------------------------------------------------------------------------
# The gate itself
# ---------------------------------------------------------------------------

def test_gate_counts_a_failure_and_returns_false(capsys):
    gate = preflight.Gate()
    assert gate.check("thing", False, "it broke") is False
    assert gate.failed == 1
    assert gate.passed == 0
    assert "it broke" in capsys.readouterr().out


def test_gate_counts_a_pass():
    gate = preflight.Gate()
    assert gate.check("thing", True) is True
    assert (gate.passed, gate.failed, gate.warned) == (1, 0, 0)


def test_preflight_passes_on_this_checkout():
    """The gate must be green on the tree that ships it (tests excluded: this
    test would recurse)."""
    done = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "preflight.py"), "--ci", "--no-tests"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "READY" in done.stdout
