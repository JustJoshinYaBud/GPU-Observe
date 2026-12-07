"""Intel reference: identity table, sensor names, classification, CLI tools.

The quirks encoded here are the ones we have actually hit on Intel hardware:

* Intel ships integrated and discrete parts under confusingly similar names -
  "Arc(TM) Graphics" on a Core Ultra is the *integrated* GPU, while "Arc(TM)
  A770/B580" are real cards - so :func:`kind` matches by name pattern, not by
  vendor id alone;
* integrated Intel GPUs often report little or nothing through LHM/IGCL, and
  the app is designed to drop missing sensors silently rather than invent
  values;
* ``xpu-smi`` / ``intel_gpu_top`` only exist with a oneAPI / GPU-top install,
  so they are probed and logged, never required. :class:`IntelIgpu` reads the
  iGPU's xe/i915 sysfs on Linux (inert on Windows, where the driver library
  already feeds the helper).
"""

from __future__ import annotations

import os
import re
import time

from .base import IS_WINDOWS, VendorProfile, VendorSampler


def kind(name: str, vram: int = 0) -> str:
    """Discrete Intel (Arc A/B-series, Xe Max) vs integrated (UHD/Iris/Arc iGPU)."""
    low = (name or "").lower()
    if "xe max" in low:                       # DG1, a real (if odd) card
        return "discrete"
    if "arc" in low:
        return "discrete" if re.search(r"\b[ab]\d{3}\b", low) else "integrated"
    return "integrated"                       # UHD / HD / Iris


class IntelIgpu(VendorSampler):
    """Reads Intel integrated GPU metrics from xe/i915 sysfs (Linux only).

    Inert on Windows (``available`` is False), where the driver library already
    feeds the helper; on a Linux box with an Xe/i915 iGPU it supplies clock and
    residency the LHM path does not.
    """

    tool_name = "Intel sysfs"

    def __init__(self, log=None) -> None:
        super().__init__(log)
        self.available = not IS_WINDOWS
        self._misses = 0

    def query(self, index: int = 0) -> dict:
        if not self.available:
            return {}
        try:
            import glob
            tile_dirs = glob.glob("/sys/devices/pci*/*/device/tile*/gt*")
            if not tile_dirs:
                return {}

            best_gt = None
            max_clock = 0
            for d in sorted(tile_dirs, reverse=True):
                gt_path = os.path.join(d, "gt")
                if not os.path.isdir(gt_path):
                    continue
                clock_file = os.path.join(gt_path, "clk")
                idle_file = os.path.join(gt_path, "gtidle", "idle_residency_ms")
                if os.path.exists(clock_file) and os.path.exists(idle_file):
                    with open(clock_file) as f:
                        clk_mhz = int(f.read().strip())
                    best_gt = gt_path
                    max_clock = clk_mhz
                    break

            if not best_gt:
                return {}

            idle_file = os.path.join(best_gt, "gtidle", "idle_residency_ms")
            with open(idle_file) as f:
                idle_ms = int(f.read().strip())

            time.sleep(0.05)
            with open(idle_file) as f:
                idle_ms_2 = int(f.read().strip())
            dt_wall = 0.05
            util_pct = max(0.0, min(100.0, (1.0 - (idle_ms_2 - idle_ms) / dt_wall) * 100))

            vram_used: int | None = None
            try:
                import psutil
                pids = [p.pid for p in psutil.process_iter() if "vllm" in p.name().lower()]
                for pid in pids[:1]:
                    fdinfo_path = f"/proc/{pid}/fdinfo"
                    vram_total = None
                    with open(f"{fdinfo_path}/mem") as mf:
                        for line in mf:
                            if "DRM" in line and "resident-vram0" in line:
                                match = re.search(r'resident-vram0:\s*(\d+)', line)
                                if match:
                                    vram_total = int(match.group(1))
                    if vram_total is not None:
                        break
            except Exception:
                pass

            return {
                "name": f"Intel Iris Xe (GT{best_gt.split('/')[-2]})" if best_gt else "Intel iGPU",
                "driver": "xe/i915 kernel driver",
                "mem_total": None,
                "mem_used": vram_used,
                "gpu_util": util_pct,
                "temp": None,
                "power": None,
                "sm_clock": max_clock,
                "mem_clock": None,
                "fan": None,
                "sensor_source": "Intel sysfs",
            }

        except Exception:
            self.available = False
            return {}

    def query_for(self, adapter: dict) -> dict:
        return self.query(int(adapter.get("index") or 0))


VENDOR = VendorProfile(
    key="intel",
    label="Intel",
    color="#2f8fe0",
    vendor_ids=(0x8086,),
    name_keywords=("intel", "arc", "uhd", "iris"),
    source_label="IGCL",
    cli_tools=("xpu-smi", "intel_gpu_top"),
    sensors={
        "gpu_util": ("GPU Core", "D3D 3D"),
        "mem_util": ("GPU Memory Controller", "GPU Memory"),
        "temp": ("GPU Core",),
        # Intel iGPUs rarely expose a hot spot, fan RPM, voltage or PCIe byte
        # counters; those fields are simply absent from the table, and the
        # monolith's generic lookup tries the LHM names and finds nothing.
        # strict: an Intel card without a memory sensor shows "--", never the core
        "mem_temp": ("GPU Memory",),
        "power": ("GPU Package", "GPU Power", "GPU Core"),
        "sm_clock": ("GPU Core", "GPU GFX"),
        "mem_clock": ("GPU Memory",),
        "video_load": ("GPU Video Engine",),
        "bus_load": ("GPU Bus",),
        "mem_used": ("GPU Memory Used",),
        "mem_total": ("GPU Memory Total",),
    },
    strict_fields=("mem_temp",),
    kind=kind,
    sampler=IntelIgpu,
)
