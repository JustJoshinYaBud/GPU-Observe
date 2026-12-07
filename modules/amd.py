"""AMD reference: identity table, sensor names, classification, CLI tools.

The quirks encoded here are the ones we have actually hit on AMD hardware:

* the memory temperature sensor is named ``GPU Memory`` - not ``GPU Memory
  Junction`` like NVIDIA - and some cards (the RX 6900 XT) report **no**
  memory sensor at all, so the lookup is strict and shows ``--``;
* there is no ``amd-smi`` on a stock Windows driver: it only exists alongside
  a ROCm install, and the HIP SDK ships ``hipInfo`` rather than ``rocm-smi``.
  The collector reads AMD through ADL (via the helper); :class:`AmdSmi` is a
  gap-filler, never the primary source;
* the committed GPU performance counters are unusable on AMD's WDDM provider
  (a 130 MB process reported 22.7 GB), which is why the app uses the resident
  ``Local/Non Local Usage`` pair - that decision is vendor-independent but
  documented here because AMD is where it was discovered.

Classification is by name pattern: an RX / Radeon Pro / FirePro / VII /
Instinct part is a discrete card, every other AMD Radeon (the APU "Radeon(TM)
Graphics", 780M, Vega) is integrated.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time

from .base import NO_WINDOW, VendorProfile, VendorSampler, _num


def kind(name: str, vram: int = 0) -> str:
    """A discrete AMD card names itself; an APU part does not."""
    low = (name or "").lower()
    if (re.search(r"\brx\s?\d", low) or "radeon pro" in low
            or "firepro" in low or "radeon vii" in low or "instinct" in low):
        return "discrete"
    return "integrated"                       # "Radeon(TM) Graphics", 780M, Vega


def _smi_number(value):
    """A number from amd-smi's JSON, which mixes ints, strings and dicts."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return _num(value)
    if isinstance(value, dict):
        for key in ("clk", "value", "current", "average"):
            if key in value:
                found = _smi_number(value[key])
                if found is not None:
                    return found
        for inner in value.values():
            found = _smi_number(inner)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for inner in value:
            found = _smi_number(inner)
            if found is not None:
                return found
    return None


def parse_amd_smi(payload, index: int = 0) -> dict:
    """Values from ``amd-smi metric --json``, tolerating ROCm's schema drift.

    Only units we are sure of are mapped (percent, watts, degrees C, MHz). The
    memory section is ignored on purpose: ADL/DXGI already supply it and its
    units have moved between ROCm releases.
    """
    if isinstance(payload, dict):
        rows = payload.get("gpu_data") or payload.get("gpus") or payload.get("data") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        return {}
    if isinstance(rows, dict):
        rows = [rows]
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        return {}
    row = next((item for item in rows if _smi_number(item.get("gpu")) == index), rows[0])

    def section(name: str) -> dict:
        value = row.get(name)
        return value if isinstance(value, dict) else {}

    usage, power = section("usage"), section("power")
    temp, clock, fan = section("temperature"), section("clock"), section("fan")
    out: dict = {}

    def put(key: str, value) -> None:
        number = _smi_number(value)
        if number is not None:
            out[key] = number

    put("gpu_util", usage.get("gfx_activity", usage.get("gfx")))
    put("mem_util", usage.get("mem_activity", usage.get("umc_activity")))
    put("power", power.get("socket_power", power.get("average_socket_power")))
    put("temp", temp.get("edge"))
    put("hot_spot", temp.get("hotspot", temp.get("junction")))
    put("sm_clock", clock.get("gfx_0", clock.get("gfx")))
    put("fan", fan.get("fan_speed", fan.get("speed")))
    return out


class AmdSmi(VendorSampler):
    """Optional AMD SMI (ROCm) sampler - only where the user installed ROCm.

    AMD has no `nvidia-smi`. On Windows the driver library (ADL) already feeds
    the helper, and `amd-smi` exists only alongside a ROCm install; when it does
    it can fill values ADL does not hand us (edge temperature, socket power),
    so it is a gap-filler, never the primary source. Same idea as gputaskman's
    optional AMD SMI fallback.
    """

    INTERVAL = 5.0
    TIMEOUT = 2.0
    tool_name = "amd-smi"

    def __init__(self, log=None) -> None:
        super().__init__(log)
        self.exe = shutil.which("amd-smi")
        self.available = bool(self.exe)
        self.error: str | None = None
        self._cache: dict = {}
        self._misses = 0

    def query(self, index: int = 0) -> dict:
        if not self.available:
            return {}
        cached = self._cache.get(index)
        now = time.monotonic()
        if cached is not None and now - cached[0] < self.INTERVAL:
            return cached[1]
        try:
            out = subprocess.run([self.exe, "metric", "--json"], capture_output=True,
                                 text=True, timeout=self.TIMEOUT,
                                 creationflags=NO_WINDOW)
            if out.returncode != 0:
                raise RuntimeError((out.stderr or out.stdout or "no output").strip()[:200])
            payload = json.loads(out.stdout or "{}")
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self._misses += 1
            if self._misses >= 3:      # a broken install must not be retried forever
                self.available = False
                self._log(f"amd-smi disabled: {self.error}")
            return cached[1] if cached is not None else {}
        self.error = None
        self._misses = 0
        values = parse_amd_smi(payload, index)
        self._cache[index] = (now, values)
        return values

    def query_for(self, adapter: dict) -> dict:
        """amd-smi is addressed by the DXGI adapter index (it has no smi index)."""
        if adapter.get("vendor") != "amd":
            return {}
        return self.query(int(adapter.get("index") or 0))


VENDOR = VendorProfile(
    key="amd",
    label="AMD",
    color="#f05252",
    vendor_ids=(0x1002, 0x1410),   # AMD / ATI; 0x1410 as the monolith mapped it
    name_keywords=("amd", "radeon", "ati", "firepro", "instinct"),
    source_label="ADL",
    cli_tools=("amd-smi", "rocm-smi", "hipInfo"),
    sensors={
        "gpu_util": ("GPU Core", "D3D 3D"),
        "mem_util": ("GPU Memory Controller", "GPU Memory"),
        "temp": ("GPU Core", "GPU Hot Spot"),
        "hot_spot": ("GPU Hot Spot",),
        # strict: AMD names this "GPU Memory" and some cards lack it entirely
        "mem_temp": ("GPU Memory",),
        "power": ("GPU Package", "GPU Power", "GPU Core"),
        "sm_clock": ("GPU Core", "GPU GFX"),
        "mem_clock": ("GPU Memory",),
        "voltage": ("GPU Core Voltage",),
        "video_load": ("GPU Video Engine",),
        "bus_load": ("GPU Bus",),
        "fan_rpm": ("GPU Fan",),
        "mem_used": ("GPU Memory Used",),
        "mem_total": ("GPU Memory Total",),
        # no pcie_rx/pcie_tx entries: AMD/Windows has no user-mode PCIe byte
        # counters (ADL exposes link state at most); the generic lookup tries
        # the LHM names and finds nothing, which is the truth.
    },
    strict_fields=("mem_temp",),
    kind=kind,
    sampler=AmdSmi,
)
