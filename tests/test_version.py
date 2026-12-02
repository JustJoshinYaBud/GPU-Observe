"""Tests for tools/version.py - the build number every build carries.

The rule this file protects: ``APP_VERSION`` changes when we *release*, the
build number changes on every *build*, and the two are stamped into the EXE's
file version, the Setup EXE and the app's own log line.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import version  # noqa: E402  (path is set up above)


def test_app_version_is_a_semver():
    assert version.app_version().count(".") == 2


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


def test_a_corrupt_counter_restarts_at_one(tmp_path):
    counter = tmp_path / "counter"
    counter.write_text("garbage", encoding="utf-8")
    assert version.next_build_number(counter, {}) == 1


def test_stamp_version_info_sets_the_fourth_field_everywhere():
    text = ("ffi=FixedFileInfo(filevers=(1,0,1,0), prodvers=(1,0,1,0), mask=0x3f, flags=0x0,\n"
            "    StringStruct('FileVersion', '1.0.1.0'),\n"
            "    StringStruct('ProductVersion', '1.0.1.0')])]")
    stamped = version.stamp_version_info(text, 42)
    assert "filevers=(1,0,1,42)" in stamped
    assert "prodvers=(1,0,1,42)" in stamped
    assert stamped.count("'1.0.1.42'") == 2
    assert "1.0.1.0" not in stamped


def test_stamping_twice_changes_nothing():
    once = version.stamp_version_info("StringStruct('FileVersion', '1.0.1.0')", 42)
    assert version.stamp_version_info(once, 42) == once


def test_the_stamp_module_is_valid_python():
    code = version.stamp_module(42, when="2026-12-01 20:44", channel="ci", commit="abc1234")
    namespace: dict[str, object] = {}
    exec(compile(code, "_build_stamp.py", "exec"), namespace)  # noqa: S102 - we generate it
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

    assert full == f"{version.app_version()}.7"
    assert "BUILD_NUMBER = 7" in (tmp_path / "_build_stamp.py").read_text(encoding="utf-8")
    assert "BUILD_CHANNEL = \"ci\"" in (tmp_path / "_build_stamp.py").read_text(encoding="utf-8")
    stamped = (tmp_path / "version_info.txt").read_text(encoding="utf-8")
    assert f"'{version.app_version()}.7'" in stamped
    assert (tmp_path / "build-number.txt").read_text(encoding="utf-8").strip() == "7"
