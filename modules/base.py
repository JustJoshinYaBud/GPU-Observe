"""The vendor-profile contract for GPU-Observe.

Each GPU maker lives in its own module (``nvidia.py``, ``amd.py``,
``intel.py``) that exports a single :class:`VendorProfile` and, where the
maker ships a CLI reference tool, a :class:`VendorSampler`. The front
interface (``gpu_observe.py``) never hard-codes a brand: it asks the registry
in :mod:`modules` for the profile/sampler that matches an adapter and reads
its tables. Adding a vendor is one new module; nothing in the monolith
changes.

The profile is pure data - no Qt, no I/O - so it is trivially testable and can
be imported from any process (the helper, the tests, the GUI). The sampler is
the brand's own way of reading the values the driver library does not expose
(``nvidia-smi``, ``amd-smi``, Intel's sysfs); it may shell out and, on
NVIDIA, stream PCIe bytes in a ``QThread``.

This module also owns the small vendor-agnostic primitives the samplers share
(the no-window subprocess flag, the MiB unit, name/number parsing, the
discrete/integrated VRAM thresholds) so they are defined once; the monolith
imports them back from here rather than re-declaring them.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Tuple


# ---------------------------------------------------------------------------
# Vendor-agnostic primitives (shared by the samplers and the monolith)
# ---------------------------------------------------------------------------

IS_WINDOWS = sys.platform == "win32"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

#: MiB - the unit the vendor CLIs report memory in (nvidia-smi, amd-smi).
MIB = float(1 << 20)

#: A "card" below this is sharing system RAM; at/above it has real dedicated
#: VRAM. Identity (a vendor's ``kind``) usually decides first; these are the
#: size fallback for a name no vendor profile claims.
INTEGRATED_VRAM = 1 << 30
DISCRETE_VRAM = 3 << 29


def _num(text) -> Optional[float]:
    """A float from a vendor-CLI CSV cell; N/A / [Not Supported] -> None."""
    text = (text or "").strip()
    if not text or text.upper().startswith("N/A") or text == "[Not Supported]":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def norm_name(text: str) -> str:
    """Loose model-name key, so helper and DXGI names still compare equal."""
    low = (text or "").lower()
    for junk in ("(r)", "(tm)", "nvidia", "geforce", "amd", "radeon", "intel",
                 "graphics", "laptop gpu", "series"):
        low = low.replace(junk, " ")
    return re.sub(r"[^a-z0-9]+", "", low)


def generic_kind(name: str, vram: int = 0) -> str:
    """Discrete/integrated fallback for a name no vendor profile claims.

    Vendor-agnostic markers first (the Microsoft basic display adapter and
    remote-display mirrors are never real cards), then the VRAM size: a
    carve-out below ``DISCRETE_VRAM`` is an APU sharing system RAM.
    """
    low = (name or "").lower()
    if "microsoft basic" in low or "remote display" in low:
        return "integrated"
    return "discrete" if vram >= DISCRETE_VRAM else "integrated"


# ---------------------------------------------------------------------------
# The profile + sampler contract
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VendorProfile:
    """Everything the app knows about one GPU maker, in one place.

    The fields map 1:1 onto the brand-specific knowledge that used to be
    scattered through ``gpu_observe.py``:

    ``key``
        Stable id (``"nvidia"``/``"amd"``/``"intel"``). Used as the registry
        key and the ``sensor_source`` brand tint lookup.
    ``label``
        Human name for the badge / legend.
    ``color``
        Brand tint (already lightened to clear 4.5:1 on the ``#131418``
        panels - see the contrast test).
    ``vendor_ids``
        PCI vendor ids (decimal) the DXGI/helper layer reports for this maker,
        so ``adapter_vendor()`` can map an id back to a ``key``.
    ``name_keywords``
        Lower-cased substrings that identify the maker from an adapter *name*
        (the fallback when no PCI id is available): ``brand_of()``.
    ``source_label``
        The vendor API the collector reads through (``NVAPI``/``ADL``/``IGCL``),
        shown in the status bar.
    ``cli_tools``
        Optional vendor CLIs to probe for and log (``nvidia-smi``, ``amd-smi``,
        ``rocm-smi``, ``hipInfo``, ``xpu-smi``...). Empty where none exist.
    ``sensors``
        field -> ordered tuple of LibreHardwareMonitor sensor names to try for
        that field. This is the table that encodes the per-brand quirks we have
        hit: NVIDIA names the memory temperature ``GPU Memory Junction`` while
        AMD names it ``GPU Memory`` and the 6900 XT reports none at all.
    ``strict_fields``
        Fields whose lookup must NOT fall back to "first sensor of that type".
        ``mem_temp`` is strict: borrowing the core temperature is the bug we
        fixed, so a card without a memory sensor shows ``--``.
    ``kind``
        Optional discrete/integrated classifier for this maker's names
        (``"discrete"``/``"integrated"``). ``None`` lets the registry fall
        back to :func:`generic_kind` (the VRAM-size rule).
    ``sampler``
        Optional :class:`VendorSampler` subclass - the maker's CLI reference
        tool (``NvidiaSmi``, ``AmdSmi``, ``IntelIgpu``). ``None`` where the
        maker has none.
    """

    key: str
    label: str
    color: str
    vendor_ids: Tuple[int, ...]
    name_keywords: Tuple[str, ...]
    source_label: str
    cli_tools: Tuple[str, ...]
    sensors: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    strict_fields: Tuple[str, ...] = ()
    kind: Optional[Callable[[str, int], str]] = None
    sampler: Optional[type] = None

    def is_strict(self, field_name: str) -> bool:
        return field_name in self.strict_fields

    def sensor_names(self, field_name: str) -> Tuple[str, ...]:
        """Ordered candidate sensor names for ``field_name`` (may be empty)."""
        return self.sensors.get(field_name, ())


class VendorSampler:
    """Contract for a vendor's CLI reference tool (``nvidia-smi``, ``amd-smi``).

    A sampler reads the values the driver library (LHM) does not expose -
    NVIDIA's power limit and PCIe link, AMD's socket power and edge
    temperature, Intel's iGPU residency. It is always a gap-filler: the
    helper's driver-library sensors win wherever both answer, so a broken or
    missing tool degrades to ``{}`` and the card still shows its LHM numbers.

    The interface is uniform so the worker can drive any vendor's tool the
    same way and never name one:

    * ``inventory()`` - the tool's device list (NVIDIA: its GPU rows); ``[]``
      where the tool has none.
    * ``index_for(adapter, inventory)`` - map a DXGI adapter to the tool's
      index for it; ``None`` where it cannot.
    * ``query_for(adapter)`` - sensor values for one adapter; ``{}`` on
      failure/unsupported.
    * ``start_pcie(adapter)`` - a live PCIe byte-rate handle (NVIDIA dmon)
      with ``.latest`` / ``.stop()`` / ``.wait()``; ``None`` where absent.

    A sampler may take a ``log`` callable (the app's ``log_event``) for
    diagnostics; it defaults to a no-op so a bare import stays silent.
    """

    tool_name = "vendor sensors"

    def __init__(self, log: Optional[Callable[[str], None]] = None) -> None:
        self._log = log or (lambda _text: None)

    def inventory(self) -> list:
        return []

    @staticmethod
    def index_for(adapter: dict, inventory: list):
        return None

    def query_for(self, adapter: dict) -> dict:
        return {}

    def start_pcie(self, adapter: dict):
        return None


class VendorRegistry:
    """Lookup over the loaded profiles, keyed by ``key``/vendor id/name."""

    def __init__(self, profiles) -> None:
        self._profiles = {p.key: p for p in profiles}
        self._by_vendor_id: Dict[int, str] = {}
        for profile in profiles:
            for vid in profile.vendor_ids:
                self._by_vendor_id[int(vid)] = profile.key
        self._order = [p.key for p in profiles]

    # -- iteration ------------------------------------------------------------
    def all(self):
        """Profiles in registry order (the order the modules were loaded)."""
        return [self._profiles[key] for key in self._order]

    def keys(self):
        return list(self._order)

    def colors(self) -> Dict[str, str]:
        return {p.key: p.color for p in self.all()}

    def vendor_ids(self) -> Dict[int, str]:
        return dict(self._by_vendor_id)

    def cli_tools(self) -> Tuple[str, ...]:
        """Union of every profile's CLI tools, de-duplicated, order preserved."""
        seen, out = set(), []
        for profile in self.all():
            for tool in profile.cli_tools:
                if tool not in seen:
                    seen.add(tool)
                    out.append(tool)
        return tuple(out)

    # -- lookup -------------------------------------------------------------------
    def by_key(self, key: str):
        return self._profiles.get(key)

    def by_vendor_id(self, vendor_id: int):
        key = self._by_vendor_id.get(int(vendor_id))
        return self._profiles.get(key) if key else None

    def by_name(self, name: str):
        """Match an adapter *name* to a profile by ``name_keywords``.

        Returns ``None`` when nothing matches, so the caller can fall back to a
        neutral/unknown treatment rather than guessing a brand.
        """
        low = (name or "").lower()
        if not low:
            return None
        best = None
        for profile in self.all():
            for keyword in profile.name_keywords:
                if keyword and keyword in low:
                    # longest keyword wins, so "radeon pro" beats "radeon"
                    if best is None or len(keyword) > len(best[1]):
                        best = (profile, keyword)
        return best[0] if best else None

    def source_label(self, name: str) -> str:
        profile = self.by_name(name)
        return profile.source_label if profile else "vendor driver"

    # -- device classification + samplers --------------------------------------
    def kind(self, name: str, vram: int = 0) -> str:
        """Discrete/integrated: the matching profile decides, else the generic
        VRAM fallback. This is the monolith's old ``gpu_kind``, now per-brand."""
        profile = self.by_name(name)
        if profile is not None and profile.kind is not None:
            return profile.kind(name, vram)
        return generic_kind(name, vram)

    def sampler(self, key: str):
        """The ``VendorSampler`` subclass for a vendor key, or ``None``."""
        profile = self.by_key(key)
        return profile.sampler if profile is not None else None

    def samplers(self) -> Dict[str, type]:
        """``{key: sampler_class}`` for every vendor that ships one."""
        return {p.key: p.sampler for p in self.all() if p.sampler is not None}
