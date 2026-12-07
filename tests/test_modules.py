"""Tests for the vendor-module framework (modules/).

The framework's promise: the front interface never hard-codes a brand. These
tests pin the contract a vendor module must honour, and prove the folder is
really the source of truth - a drop-in module joins the registry with no other
change.
"""

from __future__ import annotations

import modules
import gpu_observe


def test_registry_holds_the_three_builtin_makers():
    assert set(modules.REGISTRY.keys()) == {"nvidia", "amd", "intel"}
    for profile in modules.REGISTRY.all():
        assert profile.key and profile.label and profile.color
        assert profile.vendor_ids
        assert profile.name_keywords
        assert profile.source_label


def test_colors_and_vendor_ids_match_the_old_hard_coded_tables():
    # the monolith used to carry these literals; the registry must serve the
    # same values so nothing downstream changes
    assert gpu_observe.BRAND_COLORS == {
        "nvidia": "#76b900", "amd": "#f05252", "intel": "#2f8fe0"}
    assert gpu_observe.adapter_vendor(0x10DE) == "nvidia"
    assert gpu_observe.adapter_vendor(0x1002) == "amd"
    assert gpu_observe.adapter_vendor(0x8086) == "intel"
    assert gpu_observe.adapter_vendor(9999) == ""


def test_every_maker_marks_mem_temp_strict():
    # the bug this prevents: borrowing the core temperature when a card has no
    # memory sensor. Each profile decides for itself; all three say strict.
    for profile in modules.REGISTRY.all():
        assert profile.is_strict("mem_temp"), profile.key


def test_sensor_names_fall_back_to_the_generic_list():
    # a field the profile omits (Intel has no fan/voltage entries) must still
    # resolve through GENERIC_SENSORS, never to an empty lookup
    intel = modules.profile_for_key("intel")
    assert modules.sensor_names("mem_temp", intel) == ("GPU Memory",)
    assert modules.sensor_names("gpu_util", intel) == ("GPU Core", "D3D 3D")
    assert modules.sensor_names("fan_rpm", intel) == modules.GENERIC_SENSORS["fan_rpm"]
    assert modules.sensor_names("no_such_field", None) == ()


def test_brand_detection_uses_the_profile_keywords():
    assert gpu_observe.brand_of("AMD Radeon RX 7800 XT") == "amd"
    assert gpu_observe.brand_of("Intel(R) Arc(TM) A770") == "intel"
    assert gpu_observe.brand_of("NVIDIA GeForce RTX 4060") == "nvidia"
    assert modules.source_label("/gpu-amd/0 Radeon") == "ADL"
    assert modules.source_label("/gpu-intel/0") == "IGCL"
    assert modules.source_label("/gpu-unknown/0") == "vendor driver"


def test_kind_dispatches_to_the_matching_vendor():
    """The registry's kind() is the monolith's old gpu_kind, now per-brand.

    Each vendor module owns its own classifier; the registry picks one by name
    and falls back to the VRAM-size rule for a name no vendor claims.
    """
    # integrated parts
    assert modules.kind("AMD Radeon(TM) Graphics") == "integrated"
    assert modules.kind("AMD Radeon Vega 8 Graphics") == "integrated"
    assert modules.kind("Intel(R) UHD Graphics 620") == "integrated"
    assert modules.kind("Intel(R) Arc(TM) Graphics") == "integrated"
    assert modules.kind("Microsoft Basic Render Driver") == "integrated"
    # discrete cards
    assert modules.kind("NVIDIA GeForce RTX 4060 Laptop GPU") == "discrete"
    assert modules.kind("AMD Radeon RX 7800 XT") == "discrete"
    assert modules.kind("AMD Radeon Pro W7900") == "discrete"
    assert modules.kind("Intel(R) Arc(TM) A770 Graphics") == "discrete"
    assert modules.kind("Intel(R) Arc(TM) B580 Graphics") == "discrete"
    # a name no vendor claims falls back to the VRAM-size rule
    assert modules.kind("Mystery GPU", 12 * 2**30) == "discrete"
    assert modules.kind("Mystery GPU", 128 * 2**20) == "integrated"


def test_samplers_are_the_three_vendor_cli_classes():
    """Each vendor's CLI reference tool is reachable through the registry.

    The worker drives these through modules.samplers() and never names one;
    this pins the mapping so a renamed/moved class is caught, not discovered
    at runtime on someone's machine.
    """
    assert modules.samplers() == {
        "nvidia": modules.nvidia.NvidiaSmi,
        "amd": modules.amd.AmdSmi,
        "intel": modules.intel.IntelIgpu,
    }
    assert modules.sampler_for("nvidia") is modules.nvidia.NvidiaSmi
    assert modules.sampler_for("amd") is modules.amd.AmdSmi
    assert modules.sampler_for("intel") is modules.intel.IntelIgpu
    assert modules.sampler_for("no_such_vendor") is None


def _modules_dir() -> str:
    path = modules.__path__
    return path[0] if isinstance(path, list) else str(next(iter(path)))


def _remove_probe(name: str) -> None:
    import os
    import sys
    try:
        os.remove(f"{_modules_dir()}/{name}.py")
    except OSError:
        pass
    sys.modules.pop(f"modules.{name}", None)


def test_a_drop_in_module_joins_the_registry():
    """The folder is the source of truth: drop a vendor file in, it is found."""
    try:
        with open(f"{_modules_dir()}/_zz_probe_vendor.py", "w",
                  encoding="utf-8") as fh:
            fh.write(
                "from modules.base import VendorProfile\n"
                "VENDOR = VendorProfile(\n"
                "    key='_probe', label='Probe', color='#123456',\n"
                "    vendor_ids=(0xAAAA,), name_keywords=('probe',),\n"
                "    source_label='PROBE', cli_tools=('probe-smi',),\n"
                ")\n")
        discovered = modules._discover()
        assert "_probe" in {p.key for p in discovered}
        registry = modules.VendorRegistry(discovered)
        assert registry.by_vendor_id(0xAAAA).key == "_probe"
        assert registry.by_name("Probe GPU").source_label == "PROBE"
        assert "probe-smi" in registry.cli_tools()
    finally:
        _remove_probe("_zz_probe_vendor")


def test_a_broken_vendor_module_never_breaks_discovery():
    """One bad vendor file must not take the monitor down."""
    try:
        with open(f"{_modules_dir()}/_zz_broken_vendor.py", "w",
                  encoding="utf-8") as fh:
            fh.write("this is not valid python(((\n")
        discovered = modules._discover()
        assert {p.key for p in discovered} == {"nvidia", "amd", "intel"}
    finally:
        _remove_probe("_zz_broken_vendor")