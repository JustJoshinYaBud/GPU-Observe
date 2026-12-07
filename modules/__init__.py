"""The vendor-module registry: the front interface pulls brands from here.

``gpu_observe.py`` imports this package once at startup and never hard-codes a
brand again. Each maker lives in its own module (``nvidia.py``, ``amd.py``,
``intel.py``) exporting a ``VENDOR`` :class:`~modules.base.VendorProfile`;
this package discovers them, builds the :class:`~modules.base.VendorRegistry`,
and exposes the lookups the monolith needs.

Discovery is two-tier:

1. the three built-in makers are imported explicitly, so a PyInstaller frozen
   build (where the folder is an archive, not loose files) always has them;
2. any *other* ``*.py`` in this folder that exports ``VENDOR`` is imported too
   - drop in ``qualcomm.py`` and it joins the registry with no other change.
   A module that fails to import is skipped, never fatal: one broken vendor
   file must not take the monitor down.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Dict, Optional, Tuple

from .base import VendorProfile, VendorRegistry

#: Makers that must always be present, in registry order. Imported explicitly
#: (not just via importlib) so PyInstaller traces and bundles them in a frozen
#: build - dynamic importlib calls are invisible to the module graph.
from . import nvidia as _m_nvidia      # noqa: E402
from . import amd as _m_amd            # noqa: E402
from . import intel as _m_intel        # noqa: E402

_BUILTIN_MODULES = (_m_nvidia, _m_amd, _m_intel)
_BUILTIN_KEYS = tuple(getattr(m, "VENDOR").key for m in _BUILTIN_MODULES)

#: Module names that are part of the framework, never vendor profiles.
_FRAMEWORK = ("base", "__init__")


def _profile_of(module_name: str) -> Optional[VendorProfile]:
    """Import ``modules.<module_name>`` and return its ``VENDOR`` (or None)."""
    try:
        module = importlib.import_module(f"{__name__}.{module_name}")
    except Exception:
        return None
    profile = getattr(module, "VENDOR", None)
    return profile if isinstance(profile, VendorProfile) else None


def _discover() -> Tuple[VendorProfile, ...]:
    profiles = [getattr(m, "VENDOR") for m in _BUILTIN_MODULES
                if isinstance(getattr(m, "VENDOR", None), VendorProfile)]
    # drop-in discovery: any extra vendor module sitting in this folder
    folder = Path(__file__).resolve().parent
    try:
        names = sorted(path.stem for path in folder.glob("*.py"))
    except OSError:
        names = []
    for name in names:
        if name in _FRAMEWORK or name in _BUILTIN_KEYS:
            continue
        profile = _profile_of(name)
        if profile is not None:
            profiles.append(profile)
    if not profiles:                       # should be impossible; keep the app alive
        raise RuntimeError("no vendor profiles found in modules/")
    return tuple(profiles)


REGISTRY = VendorRegistry(_discover())

#: field -> generic LibreHardwareMonitor sensor names, used when a profile has
#: no entry for the field (unknown vendors, or a maker that reports nothing).
GENERIC_SENSORS: Dict[str, Tuple[str, ...]] = {
    "gpu_util": ("GPU Core", "D3D 3D"),
    "mem_util": ("GPU Memory Controller", "GPU Memory"),
    "temp": ("GPU Core", "GPU Hot Spot"),
    "hot_spot": ("GPU Hot Spot",),
    "mem_temp": ("GPU Memory Junction", "GPU Memory"),
    "power": ("GPU Package", "GPU Power", "GPU Core"),
    "sm_clock": ("GPU Core", "GPU GFX"),
    "mem_clock": ("GPU Memory",),
    "voltage": ("GPU Core Voltage",),
    "video_load": ("GPU Video Engine",),
    "bus_load": ("GPU Bus",),
    "fan_rpm": ("GPU Fan",),
    "mem_used": ("GPU Memory Used",),
    "mem_total": ("GPU Memory Total",),
    "pcie_rx": ("GPU PCIe Rx",),
    "pcie_tx": ("GPU PCIe Tx",),
}


# -- the lookups the monolith uses -------------------------------------------------

def colors() -> Dict[str, str]:
    return REGISTRY.colors()


def vendor_ids() -> Dict[int, str]:
    return REGISTRY.vendor_ids()


def cli_tools() -> Tuple[str, ...]:
    return REGISTRY.cli_tools()


def profile_for_key(key: str) -> Optional[VendorProfile]:
    return REGISTRY.by_key(key)


def profile_for_vendor_id(vendor_id: int) -> Optional[VendorProfile]:
    return REGISTRY.by_vendor_id(vendor_id)


def profile_for_name(name: str) -> Optional[VendorProfile]:
    return REGISTRY.by_name(name)


def source_label(text: str) -> str:
    """The vendor API label (NVAPI/ADL/IGCL) for an adapter name/prefix."""
    return REGISTRY.source_label(text)


def kind(name: str, vram: int = 0) -> str:
    """Discrete/integrated: the matching vendor decides, else the VRAM fallback.

    This is the monolith's old ``gpu_kind`` - now the per-brand classifiers in
    the vendor modules, dispatched by the registry.
    """
    return REGISTRY.kind(name, vram)


def sampler_for(key: str):
    """The ``VendorSampler`` subclass for a vendor key (``NvidiaSmi``/``AmdSmi``
    /``IntelIgpu``), or ``None`` where the maker has no CLI tool."""
    return REGISTRY.sampler(key)


def samplers() -> Dict[str, type]:
    """``{key: sampler_class}`` for every vendor that ships one."""
    return REGISTRY.samplers()


def sensor_names(field: str, profile: Optional[VendorProfile] = None) -> Tuple[str, ...]:
    """Candidate LHM sensor names for ``field``: the vendor's table first,
    the generic list when the profile has none."""
    if profile is not None:
        names = profile.sensor_names(field)
        if names:
            return names
    return GENERIC_SENSORS.get(field, ())