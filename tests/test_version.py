"""Tests for tools/version.py - the release line and the per-build patch.

The rule this file protects: ``APP_VERSION`` is ``major.minor`` and only moves
for a minor/major release, the build number becomes the *patch*, and both are
stamped into the EXE's file version, the Setup EXE and the app's own log line.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import version  # noqa: E402  (path is set up above)


def test_app_version_is_major_minor():
    assert len(version.app_version().split(".")) == 2


def test_full_version_uses_the_build_as_the_patch():
    assert version.full_version(3) == f"{version.app_version()}.3"


def test_ci_run_number_wins_and_leaves_the_local_counter_alone(tmp_path):
    counter = tmp_path / "counter"
    assert version.next_build_number(counter, {"GPU_OBSERVE_BUILD": "412"}) == 412
    assert not counter.exists()


def test_local_builds_increment_one_at_a_time(tmp_path):
    counter = tmp_path / "counter"
    assert version.next_build_number(counter, {}) == 1
    assert version.next_build_number(counter, {}) == 2
    assert counter.read_text(encoding="utf-8").strip() == "2"


def test_current_build_number_reads_without_reserving(tmp_path, monkeypatch):
    counter = tmp_path / "counter"
    monkeypatch.setattr(version, "COUNTER", counter)
    assert version.current_build_number() == 0
    version.next_build_number(counter, {})
    assert version.current_build_number() == 1


def test_stamp_version_info_puts_the_build_in_the_patch_field():
    app = version.app_version()
    major, minor = app.split(".")[:2]
    text = (f"ffi=FixedFileInfo(filevers=({major},{minor},0,0), "
            f"prodvers=({major},{minor},0,0), mask=0x3f,\n"
            f"    StringStruct('FileVersion', '{app}.0.0'),\n"
            f"    StringStruct('ProductVersion', '{app}.0.0')])]")

    stamped = version.stamp_version_info(text, 42)

    assert f"filevers=({major},{minor},42,0)" in stamped
    assert f"prodvers=({major},{minor},42,0)" in stamped
    assert stamped.count(f"'{app}.42.0'") == 2
    assert f"'{app}.0.0'" not in stamped


def test_stamping_twice_changes_nothing():
    app = version.app_version()
    once = version.stamp_version_info(f"StringStruct('FileVersion', '{app}.0.0')", 42)
    assert version.stamp_version_info(once, 42) == once


def test_the_stamp_module_is_valid_python():
    app = version.app_version()
    code = version.stamp_module(42, when="2026-12-01 20:44", channel="ci", commit="abc1234")
    namespace: dict[str, object] = {}
    exec(compile(code, "_build_stamp.py", "exec"), namespace)  # noqa: S102 - we generate it
    assert namespace["VERSION_FULL"] == f"{app}.42"
    assert namespace["BUILD_NUMBER"] == 42
    assert namespace["BUILD_CHANNEL"] == "ci"
    assert namespace["BUILD_TIME"] == "2026-12-01 20:44"
    assert namespace["BUILD_COMMIT"] == "abc1234"


def test_write_stamp_produces_all_three_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "BUILD_DIR", tmp_path)
    monkeypatch.setattr(version, "STAMP_MODULE", tmp_path / "_build_stamp.py")
    monkeypatch.setattr(version, "STAMPED_VERSION_FILE", tmp_path / "version_info.txt")
    monkeypatch.setattr(version, "BUILD_NUMBER_FILE", tmp_path / "build-number.txt")

    full = version.write_stamp(7, {"GPU_OBSERVE_BUILD": "7"})

    app = version.app_version()
    assert full == f"{app}.7"
    module = (tmp_path / "_build_stamp.py").read_text(encoding="utf-8")
    assert f'VERSION_FULL = "{app}.7"' in module
    assert 'BUILD_CHANNEL = "ci"' in module
    assert f"'{app}.7.0'" in (tmp_path / "version_info.txt").read_text(encoding="utf-8")
    assert (tmp_path / "build-number.txt").read_text(encoding="utf-8").strip() == "7"
