"""NVIDIA reference: identity table, sensor names, classification, CLI tools.

The quirks encoded here are the ones we have actually hit on NVIDIA hardware:

* the memory temperature sensor is named ``GPU Memory Junction`` (AMD calls
  the same sensor ``GPU Memory``);
* compute kernels surface as the ``D3D Cuda`` engine counter alongside the
  generic ``D3D Compute_N`` instances;
* ``nvidia-smi`` is the only vendor CLI that exists on Windows, and it is the
  one place the app shells out to for driver version and PCIe link state -
  :class:`NvidiaSmi` wraps it and :class:`PcieDmon` streams its byte counters.

Every NVIDIA part is a discrete card (there are no NVIDIA iGPUs), so the
classifier is trivial.
"""

from __future__ import annotations

import csv
import os
import shutil
import subprocess
import threading

from PyQt6.QtCore import QThread

from .base import (IS_WINDOWS, MIB, NO_WINDOW, VendorProfile, VendorSampler,
                    _num, norm_name)

SMI_QUERY = "name,driver_version,memory.total,memory.used," \
            "utilization.gpu,utilization.memory,temperature.gpu," \
            "power.draw,power.limit,clocks.sm,clocks.mem,fan.speed," \
            "pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current"


def find_nvidia_smi() -> str:
    """Locate nvidia-smi, working around WOW64's System32 -> SysWOW64 redirection."""
    candidates = []
    if IS_WINDOWS:
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        program_files = os.environ.get("ProgramW6432") or os.environ.get(
            "ProgramFiles", r"C:\Program Files"
        )
        candidates += [
            os.path.join(system_root, "Sysnative", "nvidia-smi.exe"),
            os.path.join(system_root, "System32", "nvidia-smi.exe"),
            os.path.join(program_files, "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe"),
        ]
    if found := shutil.which("nvidia-smi"):
        candidates.insert(0, found)
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    return "nvidia-smi"


def kind(name: str, vram: int = 0) -> str:
    """Every NVIDIA part is a discrete card - there are no NVIDIA iGPUs."""
    return "discrete"


class NvidiaSmi(VendorSampler):
    """Tiny, cached wrapper around `nvidia-smi --query-gpu` (64-bit vendor tool)."""

    tool_name = "nvidia-smi"

    def __init__(self, log=None) -> None:
        super().__init__(log)
        self.available = True
        self.error: str | None = None
        self._misses = 0
        self.exe = find_nvidia_smi()

    def inventory(self) -> list:
        """All NVIDIA GPUs with their smi index and PCI bus id (one call)."""
        if not self.available:
            return []
        try:
            out = subprocess.run(
                [self.exe, "--query-gpu=index,name,pci.bus_id",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=6, creationflags=NO_WINDOW)
            if out.returncode != 0:
                return []
        except Exception:
            return []
        rows = []
        for line in out.stdout.strip().splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) >= 3 and parts[0].isdigit():
                rows.append({"index": int(parts[0]), "name": parts[1], "bus": parts[2]})
        return rows

    @staticmethod
    def index_for(adapter: dict, inventory: list):
        """Match a DXGI adapter to the nvidia-smi index that describes it."""
        pci = adapter.get("pci")
        if pci and inventory:
            device, function = pci[1] & 0xFFFF, pci[2] & 0xFFFF
            for row in inventory:
                parts = row["bus"].split(":")
                if len(parts) != 2:
                    continue
                try:
                    dev, fn = (int(value, 16) for value in parts[1].split("."))
                except ValueError:
                    continue
                if (dev, fn) == (device, function):
                    return row["index"]
        wanted = norm_name(adapter.get("name"))
        for row in inventory:
            if norm_name(row["name"]) == wanted:
                return row["index"]
        return None

    def query(self, index: int = 0) -> dict:
        if os.environ.get("GPUTASKMAN_GUI_NO_NVIDIA") == "1":
            return {}  # exercise the AMD/Intel fallback path on an NVIDIA box
        if not self.available:
            self._misses += 1
            if self._misses < 30:
                return {}
            self.available, self._misses = True, 0
        try:
            out = subprocess.run(
                [self.exe, f"--query-gpu={SMI_QUERY}",
                 "--format=csv,noheader,nounits", "-i", str(index)],
                capture_output=True, text=True, timeout=6,
                creationflags=NO_WINDOW,
            )
            if out.returncode != 0 or not out.stdout.strip():
                raise RuntimeError((out.stderr or out.stdout or "no output").strip()[:200])
        except Exception as exc:
            self.available, self.error = False, f"{type(exc).__name__}: {exc}"
            return {}

        self.error = None
        row = next(csv.reader([out.stdout.strip().splitlines()[0]]))
        row += [""] * (14 - len(row))
        mem_total = _num(row[2])
        return {
            "name": row[0].strip(),
            "driver": row[1].strip(),
            "mem_total": int(mem_total * MIB) if mem_total else None,
            "mem_used": (lambda v: int(v * MIB) if v is not None else None)(_num(row[3])),
            "gpu_util": _num(row[4]),
            "mem_util": _num(row[5]),
            "temp": _num(row[6]),
            "power": _num(row[7]),
            "power_limit": _num(row[8]),
            "sm_clock": _num(row[9]),
            "mem_clock": _num(row[10]),
            "fan": _num(row[11]),
            "pcie_gen": _num(row[12]) if len(row) > 12 else None,
            "pcie_gen_max": _num(row[13]) if len(row) > 13 else None,
            "pcie_width": _num(row[14]) if len(row) > 14 else None,
            "sensor_source": "nvidia-smi",
        }

    def query_for(self, adapter: dict) -> dict:
        """nvidia-smi is addressed by its own index, not the DXGI one."""
        index = adapter.get("smi_index")
        return self.query(index) if index is not None else {}

    def start_pcie(self, adapter: dict):
        index = adapter.get("smi_index")
        return PcieDmon(index) if index is not None else None


class PcieDmon(QThread):
    """Streams real PCIe RX/TX throughput (MB/s) from `nvidia-smi dmon -s t`.

    `nvidia-smi --query-gpu` exposes no byte counters, so a single long-lived
    dmon process is used; it emits one line per second and we keep the newest.
    """

    def __init__(self, index: int = 0, exe: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.index = index
        self.exe = exe or find_nvidia_smi()
        self.latest: dict = {"rx_mbps": None, "tx_mbps": None}
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        if os.environ.get("GPUTASKMAN_GUI_NO_NVIDIA") == "1":
            return
        try:
            proc = subprocess.Popen(
                [self.exe, "dmon", "-s", "t", "-d", "1", "-i", str(self.index)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, text=True, bufsize=1,
                creationflags=NO_WINDOW,
            )
        except Exception:
            return

        try:
            for line in proc.stdout:
                if self._stop.is_set():
                    break
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) < 3:
                    continue
                try:
                    self.latest["rx_mbps"] = float(parts[1])
                    self.latest["tx_mbps"] = float(parts[2])
                except ValueError:
                    continue
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                pass


VENDOR = VendorProfile(
    key="nvidia",
    label="NVIDIA",
    color="#76b900",
    vendor_ids=(0x10DE,),
    name_keywords=("nvidia", "geforce", "quadro", "tesla"),
    source_label="NVAPI",
    cli_tools=("nvidia-smi",),
    sensors={
        "gpu_util": ("GPU Core", "D3D 3D"),
        "mem_util": ("GPU Memory Controller", "GPU Memory"),
        "temp": ("GPU Core", "GPU Hot Spot"),
        "hot_spot": ("GPU Hot Spot",),
        # strict: never borrow the core temperature when this sensor is absent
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
    },
    strict_fields=("mem_temp",),
    kind=kind,
    sampler=NvidiaSmi,
)
