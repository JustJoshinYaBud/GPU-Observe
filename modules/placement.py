"""Where the model actually lives: llama.cpp's own load report.

Windows reports per-process *totals* - Local Usage (resident) and Non Local
Usage (host-backed) - and nothing about which allocation sits where. There is
no user-mode API that says "of these 7.72 GB, 5.1 GB is weights and 2.6 GB is
the KV cache". That is why the memory map used to *infer* the split from
``-ngl`` and the file size, and why the inference kept producing nonsense on
big models: the inference, not the measurement, was wrong.

llama.cpp publishes the split at load time. It prints, per backend and per
device, exactly how many bytes each buffer took::

    load_tensors: offloaded 21/65 layers to GPU
    load_tensors:        Vulkan0 model buffer size = 10376.71 MiB
    load_tensors:     CPU_Mapped model buffer size = 22825.38 MiB
    llama_kv_cache:      Vulkan0 KV buffer size =      576.00 MiB
    llama_context:       Vulkan0 compute buffer size =  304.75 MiB
    llama_context:      Vulkan_Host compute buffer size =  20.01 MiB

This module reads that (pure functions, unit-tested), finds the file it lives
in, and hands the split to the UI. The measured counters stay the fact for
*residency* - the driver decides what is actually kept on the card - but the
report is the fact for *identity*: which resident byte is the model, which is
the cache, which is the runtime, and on which device.

Everything here is optional and degrade-safe: no report found simply means the
caller keeps its previous estimate.
"""

from __future__ import annotations

import os
import re
import time
from typing import Dict, Iterable, List, Optional, Tuple

MIB = 1024 * 1024

#: ``Vulkan0 model buffer size = 10376.71 MiB`` and its KV / compute / output
#: siblings. The token before the kind is the backend device name.
_BUFFER = re.compile(
    r"(\S+)\s+(model|KV|compute|output)\s+buffer size\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*MiB")

#: ``offloaded 21/65 layers to GPU``
_OFFLOADED = re.compile(r"offloaded\s+(\d+)\s*/\s*(\d+)\s+layers")

#: ``loading model 'C:\...\model.gguf'``
_LOADING = re.compile(r"loading model ['\"]([^'\"]+)['\"]")

#: Host-side buckets: they are real allocations, just not on a card.
_HOST_TOKENS = ("cpu", "host")

#: Backend device names end in their index: Vulkan0, CUDA1, ROCm0, Metal0,
#: SYCL0, MTL0. Anything else with a trailing digit is treated the same way.
_DEVICE = re.compile(r"^[A-Za-z_]+(\d+)$")


def device_index(name: str) -> Optional[int]:
    """``Vulkan0`` -> 0. ``CPU`` / ``Vulkan_Host`` -> None (host side)."""
    token = (name or "").strip()
    if not token:
        return None
    lowered = token.lower()
    if any(h in lowered for h in _HOST_TOKENS):
        return None
    match = _DEVICE.match(token)
    if match:
        return int(match.group(1))
    return None


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path or ""))


def _same_model(logged: str, wanted: str) -> bool:
    """The log may carry a different case or separators than the command line."""
    if not logged or not wanted:
        return False
    a, b = _path_key(logged), _path_key(wanted)
    if a == b:
        return True
    return os.path.basename(a) == os.path.basename(b)


def iter_blocks(text: str) -> Iterable[Tuple[Optional[str], str]]:
    """Split a log into per-load blocks, each starting at its ``loading model``.

    One log file holds many loads; a block runs from its own load line to the
    next one, so a restart cannot mix two models' buffers together.
    """
    starts = [(m.start(), m.group(1)) for m in _LOADING.finditer(text or "")]
    if not starts:
        yield None, text or ""
        return
    for index, (position, path) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
        yield path, text[position:end]


def parse_load_report(text: str, model_path: Optional[str] = None) -> Optional[dict]:
    """Parse one log body into a placement report, or ``None`` if it has none.

    ``model_path`` selects the block for that model when the body holds several
    loads; without it the last load in the body wins.
    """
    blocks = list(iter_blocks(text))
    chosen: Optional[Tuple[Optional[str], str]] = None
    for path, block in blocks:
        if model_path and path and _same_model(path, model_path):
            chosen = (path, block)
        elif chosen is None and model_path is None:
            chosen = (path, block)
    if chosen is None and model_path and len(blocks) == 1 \
            and blocks[0][0] is None:
        # Older builds do not echo the path; one load in the file cannot be the
        # wrong one.
        chosen = blocks[0]
    if chosen is None:
        return None
    path, block = chosen

    devices: Dict[int, Dict[str, float]] = {}
    host: Dict[str, float] = {}
    for name, kind, value in _BUFFER.findall(block):
        index = device_index(name)
        bucket = host if index is None else devices.setdefault(index, {})
        bucket[kind.lower()] = float(value) * MIB
    if not devices and not host:
        return None

    layers_gpu = layers_total = None
    totals = _OFFLOADED.search(block)
    if totals:
        layers_gpu, layers_total = int(totals.group(1)), int(totals.group(2))

    return {"model_path": path or model_path or "",
            "devices": devices,
            "host": host,
            "layers_gpu": layers_gpu,
            "layers_total": layers_total,
            "source": "",
            "evidence": "llama.cpp load report"}


def gpu_buffers(report: Optional[dict], index: Optional[int] = None) -> dict:
    """Buffers on one card (``index``) or summed over every card (``None``)."""
    if not report:
        return {}
    devices = report.get("devices") or {}
    if index is not None:
        if index in devices:
            return dict(devices[index])
        # A single-device report cannot be wrong about which card it meant.
        if len(devices) == 1:
            return dict(next(iter(devices.values())))
        return {}
    total: Dict[str, float] = {}
    for buffers in devices.values():
        for kind, value in buffers.items():
            total[kind] = total.get(kind, 0.0) + value
    return total


def plan_from_gguf(model: Optional[dict], n_gpu_layers=0,
                   n_cpu_moe=0) -> Optional[dict]:
    """The loader's own arithmetic: which tensor bytes go to a card.

    Used when no load report can be found (the current LM Studio backend does
    not write one to its log). It is not an estimate: llama.cpp offloads the
    first ``-ngl`` blocks plus the embedding/output tensors when every layer is
    offloaded, and ``--n-cpu-moe N`` moves N blocks' expert tensors back. The
    per-layer byte counts come straight from the GGUF tensor table.
    """
    if not model:
        return None
    layers = int(model.get("layers") or 0)
    per_layer = model.get("layer_bytes") or {}
    if layers <= 0 or not per_layer:
        return None
    try:
        offload = int(n_gpu_layers or 0)
    except (TypeError, ValueError):
        offload = 0
    if offload <= 0:
        offload = layers
    offload = min(offload, layers)

    gpu = float(sum(per_layer.get(block, 0) for block in range(offload)))
    if offload >= layers:
        gpu += float(model.get("outside_layers") or 0)

    # --n-cpu-moe: the experts of the first N layers stay on the CPU.
    moe_layers = int(model.get("moe_layers") or 0)
    expert_total = float(model.get("expert_bytes") or 0)
    try:
        n_moe = max(0, min(int(n_cpu_moe or 0), moe_layers))
    except (TypeError, ValueError):
        n_moe = 0
    if n_moe and moe_layers and expert_total > 0:
        gpu = max(0.0, gpu - expert_total * n_moe / moe_layers)

    total = float(model.get("tensor_bytes") or 0)
    return {"gpu": gpu, "cpu": max(0.0, total - gpu),
            "layers_gpu": offload, "layers_total": layers,
            "evidence": "GGUF layer plan"}


def describe(report: Optional[dict], index: Optional[int] = None) -> str:
    """One-line evidence string for the notes row, or ``""``."""
    if not report:
        return ""
    buffers = gpu_buffers(report, index)
    parts: List[str] = []
    layers_gpu = report.get("layers_gpu")
    layers_total = report.get("layers_total")
    if layers_gpu is not None and layers_total:
        parts.append(f"{layers_gpu}/{layers_total} layers on GPU")
    model = buffers.get("model") or 0.0
    kv = buffers.get("kv") or 0.0
    compute = buffers.get("compute") or 0.0
    if model:
        parts.append(f"model buffer {model / 2**30:.2f} GB")
    if kv:
        parts.append(f"KV buffer {kv / 2**30:.2f} GB")
    if compute:
        parts.append(f"compute {compute / 2**30:.2f} GB")
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Finding the file the report lives in
# ---------------------------------------------------------------------------

def _lmstudio_log_dirs() -> List[str]:
    """``~/.lmstudio/server-logs`` split into YYYY-MM folders, newest first."""
    root = os.path.join(os.path.expanduser("~"), ".lmstudio", "server-logs")
    try:
        months = [os.path.join(root, name) for name in os.listdir(root)]
    except OSError:
        return []
    return sorted((m for m in months if os.path.isdir(m)), reverse=True)


def _swap_log_dirs() -> List[str]:
    """llama-swap / llama-server stdout captures, where they are kept."""
    home = os.path.expanduser("~")
    candidates = [os.path.join(home, "llama-swap", "logs"),
                  os.path.join(home, "llama-swap"),
                  os.path.join(os.environ.get("LOCALAPPDATA", ""),
                               "llama-swap", "logs")]
    return [path for path in candidates if path and os.path.isdir(path)]


def candidate_logs(extra_paths: Optional[Iterable[str]] = None,
                   limit: int = 8) -> List[str]:
    """The newest log files worth reading, most recent first."""
    files: List[Tuple[float, str]] = []
    for folder in list(extra_paths or []) + _lmstudio_log_dirs() + _swap_log_dirs():
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith((".log", ".txt")):
                continue
            path = os.path.join(folder, name)
            try:
                files.append((os.path.getmtime(path), path))
            except OSError:
                continue
    files.sort(reverse=True)
    return [path for _, path in files[:limit]]


def _read_tail(path: str, limit: int = 4 * MIB) -> str:
    """The file's last ``limit`` bytes: a load block is written near the end."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            data = handle.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


_CACHE: Dict[Tuple[str, Optional[int]], Tuple[float, Optional[dict]]] = {}
_HIT_TTL = 3600.0      # a load's buffers never change while that server lives
_MISS_TTL = 5.0        # the log may be written a moment after the process starts


def find_load_report(model_path: str, pid: Optional[int] = None,
                     extra_paths: Optional[Iterable[str]] = None) -> Optional[dict]:
    """The load report for ``model_path``, or ``None`` when no log has one."""
    if not model_path:
        return None
    key = (_path_key(model_path), pid)
    now = time.time()
    cached = _CACHE.get(key)
    if cached is not None:
        when, report = cached
        if report is not None:
            return report
        if now - when < _MISS_TTL:
            return None

    report = None
    for log in candidate_logs(extra_paths):
        parsed = parse_load_report(_read_tail(log), model_path)
        if parsed is not None:
            parsed["source"] = log
            report = parsed
            break
    _CACHE[key] = (now, report)
    return report


def clear_cache() -> None:
    """Drop memoised lookups (tests, and a manual refresh)."""
    _CACHE.clear()
