#!/usr/bin/env python3
"""GPU-Observe - live observability for one or more GPUs.

Charts every value the cards broadcast (temperature, clocks, loads, power,
voltage, fan, memory, PCIe), breaks VRAM down per process (dedicated + shared
via the Windows GPU counters), and shows what an LLM server is doing with its
KV cache, token throughput and model metadata.

Everything is self-contained: the bundled headless helper (helper/, built on
LibreHardwareMonitor's MPL-2.0 library) collects sensors, DXGI adapters and the
per-process performance counters; nvidia-smi adds what only the driver exposes;
psutil covers CPU/RAM. No Python packages beyond PyQt6 and psutil, no vendor SDK.

    python gpu_observe.py               # every GPU, combined
    python gpu_observe.py --gpu 1       # isolate one adapter
    python gpu_observe.py --once        # print one sample as JSON (debug)

The packaged build (GPU-Observe.exe) ships Python, PyQt6, psutil and the
helper, so it runs on a machine that has no Python installed.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import psutil
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request

import modules  # vendor profiles: modules/{nvidia,amd,intel}.py + registry
# The vendor-agnostic primitives the samplers share live in the framework; the
# monolith imports them back so they are defined exactly once.
from modules.base import (DISCRETE_VRAM, INTEGRATED_VRAM, IS_WINDOWS, MIB,
                          NO_WINDOW, norm_name)
# llama.cpp's own per-device buffer report: weights vs KV vs compute on each
# card, read from the server log instead of inferred from -ngl.
from modules import placement as placement_mod
# The vendor CLI reference tools (NvidiaSmi/AmdSmi/IntelIgpu) live in the vendor
# modules; the worker drives them through the registry (modules.samplers()) and
# never names one. See modules/{nvidia,amd,intel}.py for the classes themselves.

try:
    from PyQt6.QtCore import (Qt, QByteArray, QPointF, QRectF, QSettings, QSize,
                              QThread, QTimer, pyqtSignal)
    from PyQt6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QKeySequence,
                             QLinearGradient, QPainter, QPainterPath, QPen,
                             QBrush, QShortcut)
    from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QComboBox,
                                 QFrame, QGridLayout, QHBoxLayout, QHeaderView,
                                 QLabel, QMainWindow, QMessageBox, QProgressDialog,
                                 QPushButton, QScrollArea,
                                 QSizePolicy, QStatusBar, QTabWidget, QTableWidget,
                                 QTableWidgetItem, QVBoxLayout, QWidget,
                                 QSplitter)
except ImportError as exc:  # pragma: no cover - dependency hint
    sys.exit(
        "PyQt6 is required:\n"
        "  pip install PyQt6\n"
        f"(error: {exc})\n"
    )

APP_NAME = "GPU-Observe"
# major.minor - the release line, changed only for a minor/major release (and the
# only time CHANGELOG.md gains a section). The patch is the build number stamped
# at build time, so every build reports its own version: 1.1.3, 1.1.4, ...
APP_VERSION = "1.1"

# Auto-update source. CI rewrites _build_info.py with the real ``owner/name``
# before building, so a released EXE always checks its own repository; local
# builds use the default there. GPU_OBSERVE_REPO overrides at run time.
try:
    from _build_info import GITHUB_REPO as _BUILT_REPO
except Exception:                      # pragma: no cover - file is in the repo
    _BUILT_REPO = "JustJoshinYaBud/GPU-Observe"
GITHUB_REPO = os.environ.get("GPU_OBSERVE_REPO") or _BUILT_REPO

# The updater looks for the portable app the release attached. New releases
# name it with the version (`GPU-Observe-1.1.28.exe`); UPDATE_ASSET is the old
# unversioned name, kept only so releases made before that change still update.
UPDATE_ASSET = "GPU-Observe.exe"
UPDATE_ASSET_PREFIX = "GPU-Observe-"

# Every build is stamped (tools/version.py --stamp), so two builds of the same
# release are never confused: the release line stays 1.1 while the build number
# moves 3 -> 4 (so the app reports 1.1.3, 1.1.4). Source runs have no
# _build_stamp.py and report 1.1.
BUILD_NUMBER, BUILD_CHANNEL, BUILD_TIME = 0, "source", ""
VERSION_FULL = APP_VERSION             # 1.1 in a source run, 1.1.3 in a build
if getattr(sys, "frozen", False):     # only a packaged build is stamped
    try:
        from _build_stamp import BUILD_CHANNEL as BUILD_CHANNEL
        from _build_stamp import BUILD_NUMBER as BUILD_NUMBER
        from _build_stamp import BUILD_TIME as BUILD_TIME
        from _build_stamp import VERSION_FULL as VERSION_FULL
    except Exception:                  # pragma: no cover - unstamped frozen build
        pass


def build_stamp() -> str:
    """'1.1.3 2026-12-01 20:44 (ci)', or the file time for an unstamped run."""
    if BUILD_NUMBER:
        return f"{VERSION_FULL} {BUILD_TIME} ({BUILD_CHANNEL})".strip()
    try:
        target = (sys.executable if getattr(sys, "frozen", False)
                  else os.path.abspath(__file__))
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(target)))
    except Exception:
        return "?"


UPDATE_API = "https://api.github.com/repos/{repo}/releases/latest"


# ---------------------------------------------------------------------------
# Constants & helpers
# ---------------------------------------------------------------------------

_LOG_PATH = None


def log_path() -> str:
    """Log next to the app so the folder stays self-contained (true portable).

    Falls back to %LOCALAPPDATA% only when the app folder is not writable
    (Program Files, read-only media).
    """
    global _LOG_PATH
    if _LOG_PATH:
        return _LOG_PATH
    try:
        candidate = os.path.join(app_dir(), "gpu-observe.log")
        with open(candidate, "a", encoding="utf-8"):
            pass
        _LOG_PATH = candidate
    except Exception:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        folder = os.path.join(base, APP_NAME)
        os.makedirs(folder, exist_ok=True)
        _LOG_PATH = os.path.join(folder, "app.log")
    return _LOG_PATH


def log_event(text: str) -> None:
    """Append a line to the per-user log (best effort)."""
    try:
        with open(log_path(), "a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except Exception:
        pass


_SETTINGS: QSettings | None = None


def settings_store() -> QSettings:
    """INI next to the app when the folder is writable, else the user store."""
    global _SETTINGS
    if _SETTINGS is None:
        path = os.path.join(app_dir(), "gpu-observe.ini")
        try:
            with open(path, "a", encoding="utf-8"):
                pass
            _SETTINGS = QSettings(path, QSettings.Format.IniFormat)
        except Exception:
            _SETTINGS = QSettings(APP_NAME, APP_NAME)
    return _SETTINGS


def load_saved_interval() -> float | None:
    """Sampling interval from the last session, if one was stored."""
    try:
        value = settings_store().value("interval")
        return max(0.1, float(value)) if value is not None else None
    except Exception:
        return None


def save_interval(value: float) -> None:
    try:
        store = settings_store()
        store.setValue("interval", float(value))
        store.sync()
    except Exception:
        pass


def expert_cpu_bytes(n_cpu_moe, expert_bytes: float, moe_layers: int,
                     gpu_budget: float) -> float:
    """Expert weights `--n-cpu-moe N` keeps off the card, in bytes.

    The GGUF tensor table says how many bytes of expert FFN the model carries
    and how many layers own them, so a "layers" setting becomes a byte amount:
    `N x per-layer`, capped by what is left of the planned GPU weights (llama.cpp
    will not offload more than exists). Zero for dense models - they have no
    expert tensors to move.
    """
    n = _scalar_int(n_cpu_moe)
    expert_bytes = max(0.0, float(expert_bytes or 0))
    layers = int(moe_layers or 0)
    if not n or expert_bytes <= 0 or layers <= 0:
        return 0.0
    return min(float(n) * (expert_bytes / layers), max(0.0, gpu_budget))


WINDOW_FRACTION = 0.86          # of the available desktop, never a fixed size
WINDOW_CAP = (1500, 980)        # above this a monitor app is just a wall of panels
WINDOW_FLOOR = (980, 640)       # below this the adaptive grid has no room


def pending_tiles(used, total, ram_used=0.0, ram_total=None) -> dict:
    """Tiles for a card whose per-process counters have not arrived yet.

    A cold PDH session takes tens of seconds to enumerate a game's per-process
    instances, and the map is driven by them - but the card's own usage is
    known immediately, so show it unattributed instead of a blank panel. The
    caption says what is still collecting.
    """
    used = max(0.0, float(used or 0))
    if used <= 0 or not total:
        return {}
    return memory_map_tiles(weights_total=used, vram_used=used, vram_total=total,
                            kv_host=0, ram_used=ram_used, ram_total=ram_total,
                            main_label="in use", main_legend="VRAM used",
                            spill_label="shared", other_kind="apps")


def window_size(avail_w: int, avail_h: int) -> tuple[int, int]:
    """Default window size for a screen: a fraction of the desktop, capped.

    Never a fixed size - a window that is comfortable on a 4K display is
    unusable on a laptop - and deliberately not ~94% either, which read as "the
    app took the whole screen" on a 1080p one. The floor is clamped to the
    screen so a small display (or a high DPI scale) can never make the window
    taller than the desktop.
    """
    avail_w = max(1, int(avail_w))
    avail_h = max(1, int(avail_h))
    floor_w = min(WINDOW_FLOOR[0], avail_w)
    floor_h = min(WINDOW_FLOOR[1], avail_h)
    width = min(max(round(avail_w * WINDOW_FRACTION), floor_w), WINDOW_CAP[0], avail_w)
    height = min(max(round(avail_h * WINDOW_FRACTION), floor_h), WINDOW_CAP[1], avail_h)
    return int(width), int(height)


def load_window_geometry():
    """Window placement from the last session, if one was stored."""
    try:
        raw = settings_store().value("window_geometry")
    except Exception:
        return None
    if not raw:
        return None
    if isinstance(raw, QByteArray):
        return raw
    try:
        return QByteArray.fromBase64(str(raw).encode("ascii"))
    except Exception:
        return None


def save_window_geometry(window) -> None:
    """Remember size and position, so a resize survives the next launch."""
    try:
        store = settings_store()
        blob = bytes(window.saveGeometry().toBase64()).decode("ascii")
        store.setValue("window_geometry", blob)
        store.sync()
    except Exception:
        pass


def load_skipped_update() -> str:
    """Release tag the user asked not to be reminded about."""
    try:
        return str(settings_store().value("skip_update") or "")
    except Exception:
        return ""


def save_skipped_update(tag: str) -> None:
    try:
        store = settings_store()
        store.setValue("skip_update", str(tag))
        store.sync()
    except Exception:
        pass


def set_label_text(label: QLabel, text: str) -> None:
    """setText only when it changes - avoids relayout/repaint churn at high FPS."""
    if label.text() != text:
        label.setText(text)


def install_qt_logging() -> None:
    """Route Qt warnings/criticals into the log - they usually precede an abort."""
    try:
        from PyQt6.QtCore import QtMsgType, qInstallMessageHandler
    except Exception:
        return
    names = {QtMsgType.QtDebugMsg: "debug", QtMsgType.QtInfoMsg: "info",
             QtMsgType.QtWarningMsg: "warning", QtMsgType.QtCriticalMsg: "critical",
             QtMsgType.QtFatalMsg: "fatal"}

    def handler(mode, context, message) -> None:
        if mode == QtMsgType.QtDebugMsg:
            return
        try:
            log_event(f"qt {names.get(mode, mode)}: {message}")
        except Exception:
            pass

    qInstallMessageHandler(handler)


def install_crash_handler() -> None:
    """Never die silently in a windowed build: log the traceback and say where."""

    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        log_event(f"{APP_NAME} {VERSION_FULL} crashed "
                  f"(frozen={getattr(sys, 'frozen', False)})\n{text}")
        try:
            from PyQt6.QtWidgets import QApplication, QMessageBox
            if QApplication.instance() is not None:
                QMessageBox.critical(
                    None, APP_NAME,
                    f"Unexpected error:\n\n{exc}\n\nDetails were written to:\n{log_path()}",
                )
        except Exception:
            pass
        if getattr(sys, "frozen", False):
            os._exit(1)
        try:
            sys.__excepthook__(exc_type, exc, tb)   # may be None in a GUI build
        except Exception:
            pass

    def thread_hook(args) -> None:
        text = "".join(traceback.format_exception(args.exc_type, args.exc_value,
                                                  args.exc_traceback))
        log_event(f"{APP_NAME} {VERSION_FULL} thread crashed "
                  f"({getattr(args.thread, 'name', '?')})\n{text}")

    sys.excepthook = hook
    threading.excepthook = thread_hook


# GIB/KIB are display-only (the charts); MIB - the unit the vendor CLIs report
# memory in - lives in modules/base.py, shared with the samplers.
GIB = float(1 << 30)
KIB = float(1 << 10)

# How much system-backed GPU memory counts as a spill. WDDM keeps a surprising
# amount of it mapped when nothing is wrong: an idle RX 7800 XT reports 0.64 GB
# of shared GPU memory (dwm's surfaces, staging heaps, the driver's own
# bookkeeping) with 13 GB of VRAM free, and accelerated desktops sit in that
# 0.3-0.7 GB band generally. Below a gigabyte it is the platform's housekeeping,
# not pressure, so it is not worth an alarm.
SPILL_WARNING = 1024 * MIB

# A process needs half a gigabyte of VRAM before it earns its own slice in
# the whole-card memory map; everything below that shares one grey "Other
# apps" block. Naming every 30-40 MB helper made the bar unreadable, and
# leaving the remainder anonymous made a half-used card look like a
# half-explained bar. 500 MB keeps a browser or a game engine's helpers visible
# without turning the row into a stripe of 0.1 GB slivers.
PROCESS_SLICE_FLOOR = 500 * MIB

# Per-process VRAM is the driver's account of one process; the adapter counters
# are the card's. A healthy driver keeps the two within a few percent, so rows
# that add up to far more than the card reports are not a measurement - they are
# a counter that has gone wrong. Windows documents the bug behind this
# (KB4490156, "GPU process memory counters report incorrect values"); on AMD it
# is severe, reporting 22.7 GB for a 130 MB process on a 16 GB card.
VRAM_TRUST_RATIO = 1.5


def spill_state(shared_bytes, free_bytes=None, total_bytes=None) -> bool:
    """True only when memory is host-backed *and* the card had nowhere to put it.

    WDDM hands out system-backed GPU memory on request - D3D staging and
    upload heaps, host-visible buffers - and keeps roughly half a gigabyte of
    it mapped on a desktop that is merely switched on. A spill needs both
    halves: a sizeable host-backed block (over SPILL_WARNING, a gigabyte) and a
    card that is out of room (under 5% free, floored at 256 MiB). Either half
    alone made an idle card with a game look like it was spilling.
    """
    shared = float(shared_bytes or 0)
    if shared <= SPILL_WARNING:
        return False
    if free_bytes is None or not total_bytes:
        return True                      # size is all we know
    slack = max(256 * MIB, 0.05 * float(total_bytes))
    return float(free_bytes) < slack


def normalize_process_vram(processes: list, adapter_used) -> tuple[list, bool]:
    """Fit the driver's per-process VRAM into what the adapter says is in use.

    The card is authoritative: it cannot be using less than one process holds,
    so a row claiming more than the whole adapter is a broken counter, not a
    resident allocation, and its figure is dropped (``vram_unreliable``) rather
    than drawn as a bar longer than the card. If the survivors still overshoot,
    every figure is scaled to fit and marked ``vram_estimated`` so the UI can
    say so instead of printing an attribution nobody can reconcile.

    Returns ``(rows, corrected)``. Corrected means the numbers on screen came
    from the adapter's total, not from the driver's per-process counter.
    """
    rows = list(processes or [])
    try:
        used = float(adapter_used or 0)
    except (TypeError, ValueError):
        used = 0.0
    if not rows or used <= 0:
        return rows, False                 # nothing to check the rows against

    def total() -> float:
        return sum(float(row.get("vram_bytes") or 0) for row in rows)

    if total() <= used * VRAM_TRUST_RATIO:
        return rows, False                 # the accounts agree

    corrected = False
    for row in rows:
        if float(row.get("vram_bytes") or 0) > used:
            row["vram_unreliable"] = True
            row["vram_bytes"] = 0
            corrected = True
    if total() > used * VRAM_TRUST_RATIO:
        scale = used / total()
        for row in rows:
            value = float(row.get("vram_bytes") or 0)
            if value:
                row["vram_bytes"] = int(value * scale)
                row["vram_estimated"] = True
        corrected = True
    return rows, corrected


def measured_model_tiles(*, weights_total=0.0, vision_total=0.0, draft_total=0.0,
                         weights_cpu=0.0, vision_cpu=0.0, kv_used=0.0,
                         kv_in_vram=True,
                         kv_pool=0.0, vram_bytes=0.0, shared_bytes=0.0,
                         vram_used=0.0, vram_total=None,
                         ram_used=0.0, ram_total=None,
                         main_label="Model", draft_label="Draft model",
                         main_legend=None, vision_legend=None, draft_legend=None,
                         spill_label="KV cache", spill_legend="KV cache",
                         other_kind="apps",
                         weights_card_total=None,
                         weights_gpu=None, kv_gpu=None,
                         compute_gpu=None) -> dict:
    """Tile the model's memory from what the card measures, not what was planned.

    ``memory_map_tiles`` models the loader's plan: a model file, a ``-ngl``
    split, a KV pool - and it fills the card even when the driver could not
    honour the plan, which made a 19.7 GB model on a 16 GB card read as a
    15.98 GB block at "100% used". This one keeps the plan for *names and
    shares* (which resident byte is weights, which is the KV cache) but takes
    every total from the measurements:

    - ``vram_bytes`` is the process's resident block (Local Usage) and
      ``shared_bytes`` its host-backed block (Non Local Usage);
    - the KV cache *in use* (``kv_used``, measured from ``/slots``) claims its
      bytes first, resident then host, so the cache is always visible even when
      the weights fill the card (a MoE file bigger than the VRAM). Only the
      in-use portion is drawn - the reserved pool (``kv_pool``) is a fact in
      the caption, not a bar slice, because untouched pages cost no VRAM. The
      weights fill whatever the cache leaves, capped at their file size, and
      whatever did not fit is host-backed, named after the model;
    - any host-backed bytes the plan cannot explain stay grey as the process's
      own runtime (staging heaps, command buffers);
    - ``weights_card_total`` is the resident bytes of the whole server, summed
      over every adapter. One process's VRAM spans every card it is on, so the
      model file is the *server's* total: each card's map distributes it by the
      share of that total this process's resident block holds, and only claims
      its file share as "weights" - the rest of its resident bytes are the
      process's own runtime. Without it (the combined view, one adapter) the
      block stays at the file size.

    ``vram_other`` is what the rest of the desktop holds - it is measured as the
    card's own usage minus this process - and ``ram_other`` is the machine's RAM
    minus this process's host-backed block. Both rows therefore sum to the card
    and to the machine exactly as the MEMORY card reports them.
    """
    weights_total = max(0.0, float(weights_total or 0))
    vision_total = max(0.0, min(float(vision_total or 0), weights_total))
    draft_total = max(0.0, min(float(draft_total or 0), weights_total))
    weights_cpu = max(0.0, min(float(weights_cpu or 0), weights_total))
    # The plan may say the vision encoder is CPU-resident (--no-mmproj-offload
    # / --mmproj-device none). weights_cpu alone cannot carry that: it is an
    # aggregate, and the split below re-derives draft/vision/text from it, which
    # would put the whole encoder back on the GPU side. vision_cpu caps it.
    vision_cpu = max(0.0, min(float(vision_cpu or 0),
                               min(weights_cpu, vision_total)))
    kv_used = max(0.0, float(kv_used or 0))
    kv_pool = max(0.0, float(kv_pool or 0))
    resident = max(0.0, float(vram_bytes or 0))
    host = max(0.0, float(shared_bytes or 0))

    # The plan splits its VRAM side among draft, Vision and text: the draft is
    # the smallest and the most latency-sensitive, then Vision, then text.
    planned_gpu = max(0.0, weights_total - weights_cpu)
    draft_gpu = min(draft_total, planned_gpu)
    vision_gpu = min(max(0.0, vision_total - vision_cpu),
                     max(0.0, planned_gpu - draft_gpu))
    text_gpu = max(0.0, planned_gpu - draft_gpu - vision_gpu)

    # KV-in-use is a measured fact (from /slots): the tokens the server is
    # actually caching. It claims its bytes first, so the cache is always
    # visible even when the weights fill the card - the MoE case, where the
    # file is bigger than the VRAM and a "weights first" split left the cache
    # with nothing to draw. Only the in-use portion is drawn: untouched pool
    # pages cost no VRAM, so the reserved pool (kv_pool) stays a fact in the
    # caption, not a bar slice. The weights fill whatever the cache leaves,
    # capped at their file size (a file on disk does not grow).
    # === THE ONE RULE. Do not add a second one. ==========================
    # The cache in use is a measurement, so it is resident at that size and the
    # weights take the rest. The single exception is a cache that alone is at
    # least the whole card: then neither allocation can be "first", because a
    # cache bigger than the card is not a claim on the card, so the two share
    # it in proportion. That is the entire policy - every past bug here came
    # from adding an ordering on top of it ("weights first" hid the cache,
    # "cache first" hid the weights). See tests/test_placement_invariants.py:
    # both slices must stay visible whenever the plan has both.
    if weights_gpu is None and kv_gpu is None:
        weight_plan = planned_gpu
        cache_plan = kv_used if kv_in_vram else 0.0
    else:
        # llama.cpp published this card's buffers at load (modules/placement),
        # so the plans are exact rather than derived from -ngl.
        weight_plan = max(0.0, float(weights_gpu or 0.0))
        cache_plan = max(0.0, float(kv_gpu or 0.0)) if kv_in_vram else 0.0
    if cache_plan > 0.0 and cache_plan >= resident:
        planned = weight_plan + cache_plan
        share = (resident / planned) if planned > 0.0 else 0.0
        weights_resident = weight_plan * share
        kv_vram = cache_plan * share
    else:
        kv_vram = min(cache_plan, resident)
        weights_resident = min(weight_plan, max(0.0, resident - kv_vram))
    kv_host = min(max(0.0, kv_used - kv_vram), host)
    # Whatever is left is the process's own runtime (compute / graph buffers /
    # staging). ``compute_gpu`` from the report is named in the notes, not
    # double-counted here.
    runtime_vram = max(0.0, resident - kv_vram - weights_resident)
    # One process's VRAM spans every card the model is on, so the file is the
    # server's total, not one card's. When the caller passes the server-wide
    # resident total, this card's model block is its measured share of the file
    # (by the share of that total the resident block holds); the rest of the
    # resident bytes are the process's own runtime, not more model.
    card_total = max(0.0, float(weights_card_total or 0.0))
    if card_total > 0.0 and weights_gpu is None:
        # Each card's model block is capped at its share of the server's
        # resident total (resident / card_total, the loader's GPU-side weights
        # plan scaled by that share). The share is measured from the driver's
        # per-process Local Usage, so the split follows the real placement;
        # the cap is a ceiling - a card whose block IS the model keeps it all.
        share = min(1.0, resident / card_total)
        weights_resident = max(0.0, min(weights_resident,
                                         planned_gpu * share))
        runtime_vram = max(0.0, resident - kv_vram - weights_resident)
    scale = (min(1.0, weights_resident / planned_gpu)
             if planned_gpu else 0.0)
    text_vram = text_gpu * scale
    vision_vram = vision_gpu * scale
    draft_vram = draft_gpu * scale
    text_vram = max(0.0, text_vram + (weights_resident - text_vram
                                      - vision_vram - draft_vram))

    weights_host = max(0.0, weights_total - weights_resident - weights_cpu)
    # The model's own bytes in system RAM: the layers the loader planned onto
    # the CPU (including --n-cpu-moe's experts) plus whatever spilled. Capped at
    # the measured host-backed block left after the cache, because a plan can
    # over-commit and the measurement is the fact.
    model_ram = min(weights_cpu + weights_host, max(0.0, host - kv_host))
    host_runtime = max(0.0, host - kv_host - model_ram)
    # Name the vision encoder's own CPU-resident bytes on the RAM row (green),
    # the same way memory_map_tiles does - the total is unchanged, only the
    # colour and the label.
    ram_vision = min(vision_cpu, model_ram)

    used = max(0.0, float(vram_used or 0))
    boundary = float(vram_total) if vram_total else None
    vram_other = max(0.0, used - resident)
    free = (max(0.0, boundary - max(used, resident + vram_other))
            if boundary is not None else 0.0)

    ram_used = max(0.0, float(ram_used or 0))
    ram_other = max(0.0, ram_used - host)
    ram_free = (max(0.0, float(ram_total) - ram_used)
                if ram_total else 0.0)

    return {"weights_vram": weights_resident,
            "text_vram": text_vram,
            "vision_vram": vision_vram,
            "draft_vram": draft_vram,
            "vram_other": vram_other,
            "vram_runtime": runtime_vram,
            "overhead": 0.0,
            "other_kind": other_kind,
            "main_label": main_label,
            "spill_label": spill_label,
            "main_legend": main_legend or main_label,
            "draft_label": draft_label,
            "draft_legend": draft_legend or draft_label,
            "vision_legend": vision_legend or "Vision engine",
            "spill_legend": spill_legend or (
                "Shared GPU memory" if spill_label == "shared"
                else f"{spill_label} in system RAM"),
            "kv_vram": kv_vram,
            "kv_host": kv_host,
            "weights_cpu": weights_cpu,
            "text_cpu": weights_cpu,
            "vision_cpu": vision_cpu,
            "kv_reserved": max(0.0, float(kv_pool or 0) - kv_used),
            "free_vram": free,
            "boundary": boundary,
            "vram_used": used or resident,
            "content": weights_resident + kv_vram + weights_host + kv_host,
            "ram_kv": kv_host,
            "ram_weights": model_ram,
            "ram_text": max(0.0, model_ram - ram_vision),
            "ram_vision": ram_vision,
            "ram_draft": 0.0,
            "ram_runtime": host_runtime,
            "ram_other": ram_other,
            "ram_free": ram_free,
            "ram_used": ram_used,
            "ram_total": ram_total}


# Sample interval until the user picks one. 0.1 s is the floor (the helper's own
# minimum); anything faster only makes the process counters lag behind the UI.
DEFAULT_INTERVAL = 0.25


def gb(value, digits: int = 2) -> str:
    if value is None:
        return "--"
    return f"{value / GIB:.{digits}f} GB"


def mib(value, digits: int = 1) -> str:
    if value is None:
        return "--"
    return f"{value / MIB:.{digits}f} MB"


def mbps(value) -> str:
    """Format a PCIe throughput given in MB/s."""
    if value is None:
        return "--"
    if value < 10:
        return f"{value:.1f} MB/s"
    if value < 1_024:
        return f"{value:.0f} MB/s"
    return f"{value / 1_024:.2f} GB/s"


def pct(value, digits: int = 0) -> str:
    if value is None:
        return "--"
    return f"{value:.{digits}f}%"


def human_mem(value) -> str:
    """Memory for one process: MB under 100 MB, GB above."""
    if not value:
        return "--"
    if value < 100 * MIB:
        return f"{value / MIB:.0f} MB"
    return f"{value / GIB:.2f} GB"


def mhz(value) -> str:
    return "--" if value is None else str(int(round(float(value))))


def watts(value) -> str:
    return "--" if value is None else f"{float(value):.1f}"


def celsius(value) -> str:
    return "--" if value is None else f"{int(round(float(value)))} °C"


KIND_COLORS = {
    "LLM": "#a78bfa",
    "game": "#4ade80",
    "browser": "#38bdf8",
    "app": "#60a5fa",
    "kernel": "#94a3b8",
    "service": "#94a3b8",
    "compute": "#f59e0b",
}


def kind_color(kind: str) -> QColor:
    return KIND_COLORS.get((kind or "").lower(), QColor("#cbd5e1"))


# Stacked LLM memory segments (LLM Insights). Hues are deliberately far
# apart: blue text / green vision / magenta KV / red spill / yellow CPU /
# near-white runtime. The old blue-teal-violet run read as one cool smear on the
# #131418 panels, and teal in particular disappeared between blue and violet.
SEG_WEIGHTS = "#4aa3ff"
# Green: the multimodal projector / vision tower, a separate mmproj GGUF.
SEG_VISION = "#4ade80"
SEG_KV = "#ef4444"
SEG_ACTIVATION = "#e2e8f0"
SEG_UNKNOWN = "#94a3b8"
# Speculative decoding's draft model. It is a second model in the same
# process, so it gets its own slice/legend entry. Magenta is clear of the
# blue target model, green Vision, red KV cache and grey other apps.
SEG_DRAFT = "#d946ef"
# The KV cache is red wherever it sits: VRAM or system RAM. `SEG_KV_HOST`
# aliases it for the Model-details segments and the generic "shared" block.
SEG_KV_HOST = SEG_KV
# Model weights that live in system RAM: layers beyond -ngl, the excess of a
# model larger than VRAM, or MoE experts kept on the CPU. The LLM map keeps the
# model blue on both rows; this orange is for the Model-details segments.
SEG_CPU = "#f59e0b"
# One hue per process on the whole-card map, so the legend can name every
# block. The first is the model blue; the rest stay clear of each other (and of
# the KV cache's red and the Shared GPU memory amber, which only appear when a
# model is in the picture).
OWNER_COLORS = ("#60a5fa", "#a78bfa", "#2dd4bf", "#f472b6", "#4ade80", "#facc15")

# Series name for system-backed GPU memory on the Info tab's VRAM chart: the
# part of the GPU's working set that lives in system RAM. It is *not* system-RAM
# utilisation - the System memory chart next to it answers that - and Windows
# calls the same counter "Shared GPU memory".
SHARED_SERIES = "shared GPU memory"

# The Temperatures chart, in the order the heat matters: the hot spot is what
# throttles and should catch the eye (bright red), the core is the number on
# every card (orange), the memory junction is the quiet one (yellow).
TEMP_GPU = "#fb923c"
TEMP_HOT = "#ef4444"
TEMP_MEM = "#facc15"

SEGMENT_COLORS = {"weights": SEG_WEIGHTS, "weights_cpu": SEG_CPU,
                  "weights_host": SEG_CPU,
                  "vision": SEG_VISION, "draft": SEG_DRAFT,
                  "kv": SEG_KV, "kv_host": SEG_KV_HOST,
                  "activation": SEG_ACTIVATION, "unknown": SEG_UNKNOWN}


def segment_color(seg: dict) -> str:
    """Colour for one weights / KV / runtime segment (shared by every view)."""
    kind = (seg.get("kind") or "").lower()
    if kind == "vision_cpu":
        return SEG_VISION
    if kind == "draft_cpu":
        return SEG_DRAFT
    if kind in SEGMENT_COLORS:
        return SEGMENT_COLORS[kind]
    label = (seg.get("label") or "").lower()
    if "vision" in label:
        return SEG_VISION
    if "system ram" in label:
        return SEG_KV_HOST
    if "kv" in label:
        return SEG_KV
    if "cpu" in label:
        return SEG_CPU
    return SEG_UNKNOWN


# ---------------------------------------------------------------------------
# Sensor discovery (nvidia-smi / xe sysfs)
# ---------------------------------------------------------------------------

DISPLAY_CLASS = "{4d36e968-e325-11ce-bfc1-08002be10318}"


def match_driver_version(adapter_name: str, entries: list) -> str:
    """Pick the display-driver version for an adapter from registry rows.

    ``entries`` are ``(DriverDesc, DriverVersion)`` pairs (extra fields are
    ignored). An exact normalised match wins over a substring one; unknown names
    give "" so the caller can fall back to "--" rather than guess.
    """
    target = norm_name(adapter_name)
    if not target:
        return ""
    loose = ""
    for entry in entries:
        desc, version = entry[0], entry[1]
        key = norm_name(_resource_desc(desc))     # PnP rows may be INF strings
        if not key or not version:
            continue
        if key == target:
            return str(version)
        if not loose and (key in target or target in key):
            loose = str(version)
    return loose


def _resource_desc(value) -> str:
    """'@oem12.inf,%nvidia_dev.28e0%;NVIDIA GeForce …' -> 'NVIDIA GeForce …'."""
    text = str(value or "")
    if ";" in text:
        text = text.rsplit(";", 1)[-1]
    return text.strip()


def _class_driver_version(pointer) -> str:
    """``{4d36e968-…}\\0000`` -> the DriverVersion stored under that key."""
    text = str(pointer or "").strip().strip("\\")
    if not text:
        return ""
    try:
        import winreg
        path = "SYSTEM\\CurrentControlSet\\Control\\Class\\" + text
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            return str(winreg.QueryValueEx(key, "DriverVersion")[0])
    except Exception:
        return ""


def pnp_display_drivers() -> list:
    """``(DeviceDesc, DriverVersion)`` for display devices present *right now*.

    HKLM\\SYSTEM\\CurrentControlSet\\Enum\\PCI only lists devices that are
    actually installed, unlike the display class key which keeps stale subkeys
    for cards that have been pulled. That is the gputaskman idea we borrow: read
    the version from the device's own registry entry rather than guessing from
    a driver-name match. A PCI instance stores `Driver` (a path into the display
    class key) rather than the version itself on most systems, so follow it.
    """
    if not IS_WINDOWS:
        return []
    try:
        import winreg
    except Exception:              # pragma: no cover - non-Windows
        return []
    rows = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Enum\PCI") as pci:
            for vendor_index in range(winreg.QueryInfoKey(pci)[0]):
                vendor_key = winreg.EnumKey(pci, vendor_index)
                if not vendor_key.upper().startswith("VEN_"):
                    continue
                try:
                    with winreg.OpenKey(pci, vendor_key) as vendor:
                        for instance_index in range(winreg.QueryInfoKey(vendor)[0]):
                            desc = version = ""
                            try:
                                with winreg.OpenKey(vendor,
                                                    winreg.EnumKey(vendor, instance_index)) as dev:
                                    guid = str(winreg.QueryValueEx(dev, "ClassGUID")[0]).lower()
                                    if guid == DISPLAY_CLASS:
                                        desc = _resource_desc(
                                            winreg.QueryValueEx(dev, "DeviceDesc")[0])
                                        try:
                                            version = str(
                                                winreg.QueryValueEx(dev, "DriverVersion")[0])
                                        except OSError:
                                            version = ""
                                        if not version:
                                            try:
                                                driver = winreg.QueryValueEx(dev, "Driver")[0]
                                            except OSError:
                                                driver = None
                                            version = _class_driver_version(driver)
                            except OSError:
                                continue
                            if desc and version:
                                rows.append((desc, version))
                except OSError:
                    continue
    except OSError:
        return []
    return rows


def windows_driver_version(adapter_name: str) -> str:
    r"""Driver version from the display class registry (vendor independent).

    `nvidia-smi` reports the NVIDIA driver, but AMD/Intel have no such tool, so
    those cards used to show "Driver --". Windows stores the installed driver in
    the display class key under HKLM\SYSTEM\CurrentControlSet\Control\Class, in
    numbered subkeys next to the adapter description - same for every vendor.
    """
    if not IS_WINDOWS:
        return ""
    try:
        import winreg
    except Exception:              # pragma: no cover - non-Windows
        return ""
    pnp = match_driver_version(adapter_name, pnp_display_drivers())
    if pnp:
        return pnp
    # Fall back to the display class key: it still lists the version even when
    # the PnP tree is unreadable (permissions, unusual enumerators).
    class_key = "SYSTEM\\CurrentControlSet\\Control\\Class\\" + DISPLAY_CLASS
    entries = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, class_key) as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                name = winreg.EnumKey(root, index)
                if not name.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, name) as entry:
                        desc = winreg.QueryValueEx(entry, "DriverDesc")[0]
                        version = winreg.QueryValueEx(entry, "DriverVersion")[0]
                except OSError:
                    continue
                entries.append((str(desc), str(version)))
    except OSError:
        return ""
    return match_driver_version(adapter_name, entries)


def app_dir() -> str:
    """Folder the app runs from (frozen build or source checkout)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def icon_path() -> str | None:
    """Window icon for source runs; the frozen EXE carries its own."""
    for root in (getattr(sys, "_MEIPASS", None), app_dir()):
        if not root:
            continue
        candidate = os.path.join(root, "assets", "gpu-observe.ico")
        if os.path.exists(candidate):
            return candidate
    return None


def adapter_vendor(vendor_id: int) -> str:
    """PCI vendor id -> brand key, from the vendor registry (modules/)."""
    profile = modules.profile_for_vendor_id(int(vendor_id))
    return profile.key if profile else ""


# Card-maker colours come from the vendor modules (modules/nvidia.py etc.),
# lightened just enough to read on the #131418 panels (the raw brand
# reds/blues sit below 4.5:1 contrast there).
BRAND_COLORS = modules.colors()
BRAND_NEUTRAL = "#cbd5e1"        # "MIXED" / unknown


def brand_of(name: str) -> str:
    """Which maker an adapter name belongs to; unknown names read as nvidia.

    The keyword tables live in the vendor modules, so a new brand is a new
    module - this function never changes.
    """
    profile = modules.profile_for_name(name or "")
    return profile.key if profile else "nvidia"


def brand_color(name: str) -> str:
    return BRAND_COLORS[brand_of(name)]


def hex_rgba(colour: str, alpha: float = 0.14) -> str:
    raw = colour.lstrip("#")
    red, green, blue = (int(raw[index:index + 2], 16) for index in (0, 2, 4))
    return f"rgba({red}, {green}, {blue}, {alpha})"


def short_label(name: str) -> str:
    text = name or "GPU"
    for prefix in ("NVIDIA GeForce ", "NVIDIA ", "AMD Radeon ", "AMD ",
                   "Intel(R) ", "Intel "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    for suffix in (" Laptop GPU", " Graphics", " Series"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text.strip() or "GPU"


GGML_TYPE_NAMES = {
    0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 6: "Q5_0", 7: "Q5_1", 8: "Q8_0",
    9: "Q8_1", 10: "Q2_K", 11: "Q3_K", 12: "Q4_K", 13: "Q5_K", 14: "Q6_K",
    15: "Q8_K", 16: "IQ2_XXS", 17: "IQ2_XS", 18: "IQ3_XXS", 19: "IQ1_S",
    20: "IQ4_NL", 21: "IQ3_S", 22: "IQ2_S", 23: "IQ4_XS", 24: "I8",
    25: "I16", 26: "I32", 27: "I64", 28: "F64", 29: "IQ1_M", 30: "BF16",
}

LLM_EXE_HINTS = ("llama-server", "llama.cpp", "llamafile", "vllm", "ollama",
                 "koboldcpp", "llama-cli", "text-generation-launcher",
                 "lm studio", "lmstudio")

# ggml tensor layout: type -> (elements per block, bytes per block). Mirrors
# ggml_type_size()/ggml_blck_size(); unknown types fall back to 4 bytes/element.
GGML_TYPE_SIZES = {
    0: (1, 4), 1: (1, 2), 2: (32, 18), 3: (32, 20), 6: (32, 22), 7: (32, 24),
    8: (32, 34), 9: (32, 40), 10: (256, 84), 11: (256, 110), 12: (256, 144),
    13: (256, 176), 14: (256, 210), 15: (256, 292), 16: (256, 66),
    17: (256, 74), 18: (256, 98), 19: (256, 50), 20: (32, 18), 21: (256, 110),
    22: (256, 82), 23: (256, 136), 24: (1, 1), 25: (1, 2), 26: (1, 4),
    27: (1, 8), 28: (1, 8), 29: (256, 56), 30: (1, 2),
}

# llama.cpp's mmproj prefixes the vision tower with `v.` and the projector with
# `mm.`; HF conversions spell the same modules vision_tower / multi_modal_projector.
_VISION_PREFIXES = ("v.", "mm.", "vit.", "vision.", "visual.", "image_encoder.")
_VISION_HINTS = ("vision", "visual", "mm_projector", "multi_modal_projector",
                 "multi_modal", "vision_tower", "vision_model", "image_encoder",
                 "patch_embed", "image_newline", "image_pos_embed", "vpm")


def _tensor_bytes(dims, kind: int) -> int:
    """Bytes a GGUF tensor occupies, from its dims and ggml type."""
    elements = _prod(dims)
    block, width = GGML_TYPE_SIZES.get(kind, (1, 4))
    blocks = (elements + block - 1) // block if block > 1 else elements
    return int(blocks * width)


def _is_vision_tensor(name: str) -> bool:
    """True for a vision tower / multimodal projector tensor.

    A text-only GGUF matches none of these, so the vision share stays at zero
    instead of guessing from the architecture name.
    """
    low = (name or "").lower()
    if low.startswith(_VISION_PREFIXES):
        return True
    return any(hint in low for hint in _VISION_HINTS)


def _is_expert_tensor(name: str) -> bool:
    """True for a MoE layer's expert FFN tensors (the ones --n-cpu-moe moves).

    llama.cpp names them `blk.N.ffn_gate_exps` / `ffn_up_exps` /
    `ffn_down_exps` (plus shared experts, which are always active and tiny next
    to the routed ones). A dense model matches none of these, so the expert
    share stays at zero instead of being guessed.
    """
    return "exps" in (name or "").lower()


def _prod(values) -> int:
    total = 1
    for value in values:
        total *= int(value)
    return total


_GGUF_CACHE: dict = {}


def _scalar_int(value, default: int = 0) -> int:
    """One integer from a GGUF metadata value.

    Several keys we treat as scalars are legal GGUF *arrays* in some
    architectures - ``attention.head_count`` is stored per layer by Inkling, for
    example. Taking the largest entry keeps the KV maths working instead of
    blowing up the whole sampler on ``embedding // heads``.
    """
    if isinstance(value, (list, tuple)):
        numbers = [item for item in value if isinstance(item, (int, float))]
        return int(max(numbers)) if numbers else default
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def read_gguf(path: str) -> dict:
    """Read a GGUF header (metadata + tensor shapes, not the weights).

    The metadata block is walked in full: tokenizer vocabularies and merge
    tables hold hundreds of thousands of entries, and every byte has to be
    consumed or the following fields desynchronise. Only the first elements
    of a huge array are kept. Results are memoised per (path, mtime, size)
    because the live poller re-inspects processes every few seconds.
    """
    import struct

    try:
        stat = os.stat(path)
        size = stat.st_size
        cache_key = (os.path.abspath(path), stat.st_mtime_ns, size)
    except Exception:
        return {}
    cached = _GGUF_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    try:
        with open(path, "rb") as handle:
            def take(count):
                return handle.read(count)

            def u32():
                return struct.unpack("<I", take(4))[0]

            def u64():
                return struct.unpack("<Q", take(8))[0]

            def text():
                return take(u64()).decode("utf-8", "replace")

            def value(kind):
                if kind == 0:
                    return struct.unpack("<B", take(1))[0]
                if kind == 1:
                    return struct.unpack("<b", take(1))[0]
                if kind == 2:
                    return struct.unpack("<H", take(2))[0]
                if kind == 3:
                    return struct.unpack("<h", take(2))[0]
                if kind == 4:
                    return u32()
                if kind == 5:
                    return struct.unpack("<i", take(4))[0]
                if kind == 6:
                    return struct.unpack("<f", take(4))[0]
                if kind == 7:
                    return bool(struct.unpack("<B", take(1))[0])
                if kind == 8:
                    return text()
                if kind == 9:
                    element = u32()
                    count = u64()
                    items = []
                    for index in range(count):
                        item = value(element)
                        if index < 64:
                            items.append(item)
                    return items
                if kind == 10:
                    return u64()
                if kind == 11:
                    return struct.unpack("<q", take(8))[0]
                if kind == 12:
                    return struct.unpack("<d", take(8))[0]
                raise ValueError(f"gguf value type {kind}")

            if take(4) != b"GGUF":
                return {}
            version = u32()
            tensor_count = u64()
            kv_count = u64()
            meta = {}
            for _ in range(kv_count):
                key = text()
                meta[key] = value(u32())
            tensors = []
            for _ in range(tensor_count):
                name = text()
                dims = [u64() for _ in range(u32())]
                tensor_type = u32()
                u64()  # data offset
                tensors.append((name, dims, tensor_type))
    except Exception:
        return {}

    arch = str(meta.get("general.architecture") or "")
    prefix = f"{arch}." if arch else ""
    layers = _scalar_int(meta.get(prefix + "block_count"))
    heads = _scalar_int(meta.get(prefix + "attention.head_count"))
    kv_heads = _scalar_int(meta.get(prefix + "attention.head_count_kv")) or heads
    params = sum(_prod(dims) for _name, dims, _kind in tensors)
    tensor_bytes = 0
    vision_bytes = 0
    expert_bytes = 0
    moe_layers = set()
    # Bytes per transformer layer, keyed by block number. llama.cpp offloads a
    # prefix of the layers, so this is what turns "-ngl N" into the exact byte
    # count that lands on a card (modules/placement.plan_from_gguf).
    layer_bytes: dict = {}
    outside_layers = 0
    for name, dims, kind in tensors:
        tensor_size = _tensor_bytes(dims, kind)
        tensor_bytes += tensor_size
        block = (name.split("blk.")[-1].split(".")[0]
                 if name.startswith("blk.") else "")
        if block.isdigit():
            layer_bytes[int(block)] = layer_bytes.get(int(block), 0) + tensor_size
        else:
            outside_layers += tensor_size     # token_embd, output, norms
        if _is_vision_tensor(name):
            vision_bytes += tensor_size
        if _is_expert_tensor(name):
            expert_bytes += tensor_size
            if block.isdigit():
                moe_layers.add(int(block))
    elements: dict = {}
    for _name, dims, kind in tensors:
        elements[kind] = elements.get(kind, 0) + _prod(dims)
    # weight by element count, not tensor count: MoE checkpoints carry many tiny
    # F32 tensors (norms, routers) that would otherwise label a Q4_K file "F32"
    main_kind = max(elements, key=elements.get) if elements else None
    result = {
        "name": meta.get("general.name") or os.path.splitext(os.path.basename(path))[0],
        "path": path,
        "arch": arch,
        "layers": layers,
        "ctx_train": _scalar_int(meta.get(prefix + "context_length")),
        "embedding": _scalar_int(meta.get(prefix + "embedding_length")),
        "heads": heads,
        "kv_heads": kv_heads,
        "key_length": _scalar_int(meta.get(prefix + "attention.key_length")),
        "value_length": _scalar_int(meta.get(prefix + "attention.value_length")),
        "params": params,
        "quant": GGML_TYPE_NAMES.get(main_kind, f"type{main_kind}"),
        "size_bytes": size,
        "tensor_bytes": tensor_bytes,
        "vision_bytes": vision_bytes,
        "expert_bytes": expert_bytes,
        "moe_layers": len(moe_layers),
        "layer_bytes": layer_bytes,
        "outside_layers": outside_layers,
        "text_bytes": max(0, tensor_bytes - vision_bytes),
        "version": version,
    }
    if len(_GGUF_CACHE) >= 16:
        _GGUF_CACHE.pop(next(iter(_GGUF_CACHE)))
    _GGUF_CACHE[cache_key] = result
    return dict(result)


def _int_or_none(text):
    try:
        return int(str(text).strip())
    except Exception:
        return None


# Bytes per KV element for the ggml types llama.cpp accepts in --cache-type-k/v.
_GGML_ELEMENT_BYTES = {
    "f32": 4.0, "f16": 2.0, "bf16": 2.0,
    "q8_0": 34 / 32, "q5_1": 24 / 32, "q5_0": 22 / 32,
    "q4_1": 20 / 32, "q4_0": 18 / 32, "iq4_nl": 18 / 32,
}


def _kv_element_bytes(cache_type) -> float:
    """Bytes per KV element for a llama.cpp cache type (f16 when unknown)."""
    return _GGML_ELEMENT_BYTES.get(str(cache_type or "f16").lower(), 2.0)


def estimate_kv_bytes_per_token(model: dict, flags: dict) -> float | None:
    """KV-cache bytes per token from GGUF geometry and the cache dtype flags."""
    heads = _scalar_int(model.get("heads"))
    kv_heads = _scalar_int(model.get("kv_heads")) or heads
    embedding = _scalar_int(model.get("embedding"))
    layers = _scalar_int(model.get("layers"))
    if not (heads and layers and embedding):
        return None
    head_dim = embedding // heads
    key_dim = _scalar_int(model.get("key_length")) or head_dim
    value_dim = _scalar_int(model.get("value_length")) or head_dim
    return float(layers * kv_heads * (
        key_dim * _kv_element_bytes(flags.get("ctk")) +
        value_dim * _kv_element_bytes(flags.get("ctv"))))


def clamp_percent(value):
    """Engine loads are 0-100; anything above is a summed-counter artefact."""
    if value is None:
        return None
    try:
        return max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        return None


def offload_split(flags: dict, layers: int, *, weights_bytes=None,
                 vram_bytes=None, overhead_bytes=None, ready: bool = True) -> dict:
    """How many transformer layers actually run on the GPU.

    Preferred source is llama.cpp's ``-ngl`` / ``--n-gpu-layers``: a value at or
    above the layer count means "all of them", anything lower leaves the rest of
    the stack on the CPU.

    LM Studio's auto-fit (``--fit on``) passes **no** ``-ngl``, so once the
    server is actually serving we fall back to how much of the weights are
    resident in VRAM and mark the result ``estimated``. ``known`` stays False
    when there is nothing trustworthy to say - the UI must not guess then.

    ``overhead_bytes`` is the KV that is currently *resident*, not the reserved
    pool: a 150k context on an 8 GB card has an 18 GB pool that would otherwise
    make this claim every layer lives on the CPU.
    """
    total = int(layers or 0)
    if isinstance(flags, dict) and flags.get("device_none"):
        # --device none means "do not offload": llama.cpp ignores -ngl and the
        # whole stack runs on the CPU - the same trap as --mmproj-device none.
        return {"total": total, "gpu": 0, "cpu": total,
                "known": True, "estimated": False}
    raw = flags.get("n_gpu_layers", flags.get("ngl")) if isinstance(flags, dict) else None
    requested = None
    if raw is not None:
        try:
            requested = int(float(raw))
        except (TypeError, ValueError):
            requested = None
    if requested is not None and total > 0:
        gpu = max(0, min(total, requested))
        return {"total": total, "gpu": gpu, "cpu": total - gpu,
                "known": True, "estimated": False}
    if ready and total > 0 and weights_bytes and vram_bytes:
        resident = float(vram_bytes) - float(overhead_bytes or 0)
        fraction = max(0.0, min(1.0, resident / float(weights_bytes)))
        gpu = int(round(total * fraction))
        return {"total": total, "gpu": gpu, "cpu": total - gpu,
                "known": True, "estimated": True}
    return {"total": total, "gpu": total, "cpu": 0,
            "known": False, "estimated": False}


def kv_usage_percent(slots) -> float | None:
    """Occupancy of the KV cache from llama.cpp's ``/slots`` payload.

    Every slot reports the *whole* pool in ``n_ctx``. With ``--parallel`` (LM
    Studio passes it, plus ``--kv-unified``) four slots each report 150k for a
    single 150k-token cache, so summing the capacities divides the real
    occupancy by the slot count. The pool is the largest reported capacity; the
    tokens held are the sum across slots (each slot owns a disjoint slice).
    """
    tokens = 0
    pool = 0
    for slot in slots or []:
        if not isinstance(slot, dict):
            continue
        pool = max(pool, _int_or_none(slot.get("n_ctx")) or 0)
        tokens += (_int_or_none(slot.get("n_prompt_tokens")) or 0)
        tokens += (_int_or_none((slot.get("next_token") or [{}])[0].get("n_decoded")) or 0)
    if pool <= 0:
        return None
    return tokens / pool * 100.0


def kv_placement(pool_bytes, weights_in_vram, vram_bytes) -> dict:
    """Split the KV pool between VRAM and system memory.

    llama.cpp allocates KV per layer, and the weights get first claim on the
    card. Whatever the pool needs beyond the remaining dedicated VRAM is backed
    by system memory - that is the ``shared_bytes`` column of the process table
    and the reason a 150k context on an 8 GB card still "loads". It is an
    estimate: a driver may back only the *touched* pages, and a card can page
    the pool in and out.
    """
    pool = float(pool_bytes or 0)
    weights = float(weights_in_vram or 0)
    vram = float(vram_bytes or 0)
    headroom = max(0.0, vram - weights)
    host = max(0.0, pool - headroom)
    return {"pool": pool, "headroom": headroom, "host": host,
            "vram_kv": min(pool, headroom), "estimated": True,
            "known": bool(pool > 0 and vram > 0)}


def memory_map_tiles(*, weights_total=0.0, weights_cpu=0.0, vision_total=0.0,
                     vision_cpu=0.0, draft_total=0.0, draft_cpu=0.0,
                     kv_used=0.0, kv_in_vram=True,
                     kv_pool=0.0, vram_total=None, vram_used=None, kv_host=None,
                     shared_bytes=None, ram_used=0.0, ram_total=None, other_vram=None,
                     main_label="weights", draft_label="Draft model",
                     spill_label="KV", main_legend=None, draft_legend=None,
                     vision_legend=None, spill_legend=None,
                     other_kind="apps") -> dict:
    """Tile the model across the two memories it lives in.

    Two rows, each scaled to its own capacity like a disk-usage bar: the card
    (text weights / vision encoder / KV / free) and the machine's RAM (the
    model's spill / other apps / free). ``weights_total`` is the whole model
    (text + vision + speculative draft); ``vision_total`` and ``draft_total``
    are the projector and draft-model shares, so the target, Vision and the
    draft can be drawn separately.

    The card is authoritative for the split it implies - a driver cannot
    address more VRAM than the card has - while the RAM row prefers the measured
    ``kv_host`` (WDDM shared memory), so its "other apps" slice is whatever the
    OS reports as used minus the model's own share.

    ``weights_cpu`` / ``vision_cpu`` are trusted only when the caller knows them
    (llama.cpp's ``-ngl`` and ``--no-mmproj-offload``); a residency estimate
    belongs in the caption, not in a confident amber block.

    ``kv_in_vram=False`` models llama.cpp's ``--no-kv-offload``: the used KV
    stays on the SYSTEM RAM row even when the card has room for it.

    ``shared_bytes`` is the process's measured WDDM shared GPU memory. It
    corrects the theoretical KV split without pretending the driver labels each
    page: subtract the CPU weights first, then treat the remainder as KV on the
    host, bounded by the card's room.

    ``other_kind`` names the VRAM remainder. The generic map is fed the whole
    adapter, so whatever the subject process does not hold is other apps
    ("apps"). The LLM map is fed one process's usage, so the same remainder is
    that process's own runtime - the CUDA context and the compute buffers - and
    is named as its own slice ("runtime"), never as somebody else's memory.
    """
    weights_total = max(0.0, float(weights_total or 0))
    weights_cpu = max(0.0, float(weights_cpu or 0))
    vision_total = max(0.0, min(float(vision_total or 0), weights_total))
    vision_cpu = max(0.0, min(float(vision_cpu or 0), min(weights_cpu, vision_total)))
    draft_total = max(0.0, min(float(draft_total or 0), weights_total))
    draft_cpu = max(0.0, min(float(draft_cpu or 0), min(weights_cpu, draft_total)))

    weights_gpu = max(0.0, weights_total - weights_cpu)
    vision_gpu = max(0.0, vision_total - vision_cpu)
    draft_gpu = max(0.0, draft_total - draft_cpu)
    if vision_gpu + draft_gpu > weights_gpu:
        # keep the draft first, then Vision; the target text takes the rest
        draft_gpu = min(draft_gpu, weights_gpu)
        draft_cpu = max(0.0, draft_total - draft_gpu)
        vision_gpu = max(0.0, weights_gpu - draft_gpu)
        vision_cpu = max(0.0, vision_total - vision_gpu)
    text_gpu = max(0.0, weights_gpu - vision_gpu - draft_gpu)
    text_cpu = max(0.0, weights_cpu - vision_cpu - draft_cpu)

    boundary = float(vram_total) if vram_total else None
    if boundary is not None and weights_gpu > boundary:
        # the model cannot fit: shed target text first, then Vision, then the
        # draft (the draft is the smallest and the most latency-sensitive)
        excess = weights_gpu - boundary
        shed = min(excess, text_gpu)
        text_gpu -= shed
        text_cpu += shed
        excess -= shed
        shed = min(excess, vision_gpu)
        vision_gpu -= shed
        vision_cpu += shed
        excess -= shed
        shed = min(excess, draft_gpu)
        draft_gpu -= shed
        draft_cpu += shed
        weights_gpu = text_gpu + vision_gpu + draft_gpu
        weights_cpu = text_cpu + vision_cpu + draft_cpu
    kv_used = max(0.0, float(kv_used or 0))
    kv_remaining = kv_used
    kv_vram = kv_remaining
    room = 0.0
    free = 0.0
    measured_vram = float(vram_used) if vram_used else 0.0
    if boundary is not None:
        room = max(0.0, boundary - weights_gpu)
        if measured_vram > weights_gpu:
            # trust the driver's own used figure so the row's fill matches its %
            room = min(room, measured_vram - weights_gpu)
        if kv_in_vram:
            kv_vram = max(0.0, min(kv_remaining, room))
            kv_remaining -= kv_vram
        else:
            kv_vram = 0.0
    elif kv_in_vram:
        # no capacity known: one violet strip, the caption carries the spill
        kv_remaining = 0.0
    else:
        kv_vram = 0.0

    # WDDM shared pages are the ground truth for how much of this process is
    # host-backed, but the driver does not say which bytes they are. Subtract
    # the CPU-resident weights first, then make the drawn split agree with that
    # measurement in *both* directions: the KV estimate (tokens x KV/token)
    # over-reports whenever slots share a cached prefix (ctx-checkpoints,
    # --parallel) or the pool is reserved rather than filled, and the old code
    # could only move KV host->VRAM when the card had room left - so on a full
    # card it painted gigabytes of system-RAM KV that Task Manager, the Info
    # tab's "shared" figure and the driver all disagreed with.
    if shared_bytes is not None and kv_in_vram and boundary is not None:
        measured_host = max(0.0, float(shared_bytes) - weights_cpu)
        measured_host = min(measured_host, kv_used)
        kv_vram = min(max(0.0, kv_used - measured_host), room)
        kv_remaining = measured_host

    used = max(0.0, float(ram_used or 0))
    total = float(ram_total) if ram_total else None
    if kv_host is not None:
        # Explicit override: the generic VRAM map passes the whole measured
        # "shared" block here, which may include CPU weights, not just KV.
        host = max(0.0, float(kv_host))
    else:
        host = max(0.0, min(kv_remaining, kv_used))
    if used:
        host = min(host, used)
        weights_ram = min(weights_cpu, used - host)
    else:
        weights_ram = weights_cpu
    ram_vision = min(vision_cpu, weights_ram)
    remaining = max(0.0, weights_ram - ram_vision)
    ram_draft = min(draft_cpu, remaining)
    ram_text = max(0.0, remaining - ram_draft)
    other = max(0.0, used - host - weights_ram)
    ram_free = max(0.0, total - used) if total is not None else 0.0
    if other_vram is None:
        vram_other = max(0.0, measured_vram - weights_gpu - kv_vram)
    else:
        vram_other = max(0.0, float(other_vram))
    # Free is what the card has left after *everything* the driver counts,
    # including the named remainder. Computing it from the parts we could name
    # made a 96%-full card claim gigabytes of free space and drew the row past
    # 100%.
    accounted = weights_gpu + kv_vram + vram_other
    free = (max(0.0, boundary - max(accounted, measured_vram))
            if boundary is not None else 0.0)
    return {"weights_vram": weights_gpu,
            "text_vram": text_gpu,
            "vision_vram": vision_gpu,
            "draft_vram": draft_gpu,
            "draft_cpu": draft_cpu,
            "vram_other": vram_other,
            "overhead": vram_other,
            "other_kind": other_kind,
            "main_label": main_label,
            "spill_label": spill_label,
            "main_legend": main_legend or main_label,
            "draft_label": draft_label,
            "draft_legend": draft_legend or draft_label,
            "vision_legend": vision_legend or "Vision engine",
            "spill_legend": spill_legend or (
                "Shared GPU memory" if spill_label == "shared"
                else f"{spill_label} in system RAM"),
            "kv_vram": kv_vram,
            "kv_host": kv_remaining,
            "weights_cpu": weights_cpu,
            "text_cpu": text_cpu,
            "vision_cpu": vision_cpu,
            "kv_reserved": max(0.0, float(kv_pool or 0) - float(kv_used or 0)),
            "free_vram": free,
            "boundary": boundary,
            "vram_used": measured_vram or (weights_gpu + kv_vram),
            "content": weights_gpu + kv_vram + kv_remaining + weights_cpu,
            "ram_kv": host,
            "ram_weights": weights_ram,
            "ram_text": ram_text,
            "ram_vision": ram_vision,
            "ram_draft": ram_draft,
            "ram_other": other,
            "ram_free": ram_free,
            "ram_used": used,
            "ram_total": total}


def owner_map_tiles(rows, *, vram_total=None, vram_used=None,
                    ram_used=0.0, ram_total=None,
                    floor=PROCESS_SLICE_FLOOR) -> dict:
    """The whole card, broken up by the process that holds each byte.

    Returns the same tile dictionary as `memory_map_tiles`, plus a
    ``vram_slices`` list that the memory map draws instead of its model-specific
    segments. Every process holding at least ``floor`` (500 MB) is named in
    its own slice; the rest share one grey "Other apps" block, so the bar never
    ends in an unexplained remainder. The largest holder is always named, which
    keeps an idle desktop reading ``dwm.exe`` instead of dissolving into
    "Other apps".

    The RAM row carries the measured **Shared GPU memory** - the part of the
    same working set the driver backs with system RAM - scaled to the machine's
    total RAM, exactly like the LLM map's row.
    """
    rows = list(rows or ())
    used = max(0.0, float(vram_used or 0))
    procs = []
    for row in rows:
        resident = max(0.0, float(row.get("vram_bytes") or 0))
        if resident <= 0:
            continue
        procs.append((row.get("name") or f"pid {row.get('pid')}", resident))
    procs.sort(key=lambda item: item[1], reverse=True)
    if not used:
        used = sum(size for _, size in procs)
    if used <= 0 or not procs:
        return {}

    # The card is the ceiling: the driver cannot keep more than it holds. Name
    # owners in order until the measured usage runs out, so a row that
    # over-reports cannot draw past the end of the bar.
    named = []
    budget = used
    for name, size in procs:
        if named and size < floor:
            continue
        take = min(size, budget)
        if take <= 0:
            break
        named.append((name, take))
        budget -= take
    named_total = sum(size for _, size in named)
    shared_total = sum(max(0.0, float(row.get("shared_bytes") or 0))
                       for row in rows)
    # the card's own usage is authoritative even if a stale total disagrees;
    # the Info tab's MEMORY card widens its denominator the same way
    total = float(vram_total) if vram_total else None
    if total is not None and used > total:
        total = used

    tiles = memory_map_tiles(
        weights_total=named_total, vram_total=total, vram_used=used,
        kv_host=shared_total, ram_used=ram_used, ram_total=ram_total,
        main_label="VRAM used", main_legend="VRAM used",
        spill_label="shared", spill_legend="Shared GPU memory")
    tiles["vram_slices"] = [
        {"name": name, "label": f"{name} {gb(size)}", "bytes": size,
         "colour": OWNER_COLORS[index % len(OWNER_COLORS)]}
        for index, (name, size) in enumerate(named)]
    return tiles


def llm_segments(llm: dict, vram_bytes, shared_bytes=0, *,
                 kv_used_bytes=None) -> list[dict]:
    """Model-tab segments, split by *what* each allocation is and *where* it lives.

    The old bar only knew ``weights``; the model details now split that slice
    into the text transformer and the multimodal projector / vision tower
    (``llm['vision']['bytes']``), then ``KV in VRAM`` / ``KV in system RAM``
    (the measured shared GPU memory) / ``KV reserved`` (the pool not touched
    yet), then the runtime remainder inside dedicated VRAM.

    ``kv_used_bytes=None`` means there is no live occupancy reading (the worker
    payload), so the whole pool counts as used. The UI passes the value derived
    from ``/slots`` so the reserved slice is not over-reported.

    Only ``-ngl`` is trusted for the text share: a residency estimate on this
    bar would paint a confident amber block from numbers the Insights tab
    already labels ``≈``. The vision projector is offloaded unless the server
    was started with ``--no-mmproj-offload``.
    """
    model = (llm.get("models") or [{}])[0]
    flags = llm.get("flags") or {}
    vision = llm.get("vision") or {}
    # `text_bytes` is already net of any vision tensors bundled in the model;
    # only fall back to the file size when the vision block is absent.
    text_bytes = float(vision.get("text_bytes") or model.get("size_bytes") or 0)
    vision_bytes = (0.0 if flags.get("mmproj_disabled")
                    else max(0.0, float(vision.get("bytes") or 0)))
    pool = float((llm.get("n_ctx") or 0) * (llm.get("kv_bytes_per_token") or 0))
    layers = int(model.get("layers") or 0)
    split = offload_split(flags, layers, weights_bytes=text_bytes,
                          vram_bytes=vram_bytes, ready=False)
    share = (split["gpu"] / split["total"]) if (split["known"] and split["total"]) else 1.0
    text_gpu = text_bytes * share
    text_cpu = max(0.0, text_bytes - text_gpu)
    if vision_bytes and not flags.get("no_mmproj_offload"):
        vision_gpu, vision_cpu = vision_bytes, 0.0
    else:
        vision_gpu, vision_cpu = 0.0, vision_bytes
    used = pool if kv_used_bytes is None else max(0.0, min(pool, float(kv_used_bytes)))
    # The card holds the cache in use first and the weights take what is left -
    # the same rule the memory map follows, so the two cannot disagree. The old
    # rule charged the whole host-backed block to the KV cache, which named a
    # model's spilled weights "KV in system RAM" while the map called the same
    # bytes the model.
    resident = max(0.0, float(vram_bytes or 0))
    measured_shared = max(0.0, float(shared_bytes or 0))
    planned_gpu = text_gpu + vision_gpu
    planned_cpu = text_cpu + vision_cpu
    if flags.get("kv_offload") is False:
        # --no-kv-offload: the whole cache is on the CPU by definition
        kv_vram, host = 0.0, used
        weights_resident = min(planned_gpu, resident)
        spilled = max(0.0, planned_gpu - weights_resident)
        if planned_gpu:
            scale = weights_resident / planned_gpu
            text_gpu *= scale
            vision_gpu *= scale
        model_ram = min(planned_cpu + spilled, measured_shared)
        if planned_cpu + spilled:
            scale = model_ram / (planned_cpu + spilled)
            text_cpu *= scale
            vision_cpu *= scale
            spilled *= scale
    elif resident:
        # Weights claim their allocation first; the cache takes the room left -
        # the same rule `measured_model_tiles` uses. Splitting the other way
        # round made a resident model look like it had spilled weights.
        weights_resident = min(planned_gpu, resident)
        room = max(0.0, resident - weights_resident)
        kv_vram = min(used, room)
        spilled = max(0.0, planned_gpu - weights_resident)
        if planned_gpu:
            scale = weights_resident / planned_gpu
            text_gpu *= scale
            vision_gpu *= scale
        model_ram = min(planned_cpu + spilled, measured_shared)
        if planned_cpu + spilled:
            scale = model_ram / (planned_cpu + spilled)
            text_cpu *= scale
            vision_cpu *= scale
            spilled *= scale
        # A KV estimate can over-report; never claim more host-backed cache
        # than the driver measured for this process.
        host = min(max(0.0, used - kv_vram),
                   max(0.0, measured_shared - model_ram))
    else:
        # no residency reading: the loader's plan decides, and the measured
        # host-backed block (when there is one) is the cache's
        spilled = 0.0
        host = min(used, measured_shared)
        kv_vram = max(0.0, used - host)
    weights_gpu = text_gpu + vision_gpu
    exact = bool(split["known"])

    segments = []
    if text_gpu > 0:
        label = "text weights" if vision_bytes else "weights"
        segments.append({"label": label, "bytes": text_gpu,
                         "kind": "weights", "exact": exact})
    if vision_gpu > 0:
        segments.append({"label": "vision encoder", "bytes": vision_gpu,
                         "kind": "vision", "exact": True})
    if text_cpu > 0:
        label = (f"weights on CPU ({split['cpu']}/{split['total']} layers)"
                 if split["known"] else "weights on CPU")
        segments.append({"label": label, "bytes": text_cpu,
                         "kind": "weights_cpu", "exact": exact})
    if spilled > 0:
        segments.append({"label": "weights in system RAM", "bytes": spilled,
                         "kind": "weights_host", "exact": True})
    if vision_cpu > 0:
        segments.append({"label": "vision on CPU", "bytes": vision_cpu,
                         "kind": "vision_cpu", "exact": True})
    if kv_vram > 0:
        segments.append({"label": "KV in VRAM", "bytes": kv_vram,
                         "kind": "kv", "exact": False})
    if host > 0:
        segments.append({"label": "KV in system RAM", "bytes": host,
                         "kind": "kv_host", "exact": True})
    if pool - used > 0:
        segments.append({"label": "KV reserved", "bytes": pool - used,
                         "kind": "kv", "alpha": 80, "exact": False})
    runtime = max(0.0, float(vram_bytes or 0) - weights_gpu - kv_vram)
    if runtime > 0:
        segments.append({"label": "runtime", "bytes": runtime,
                         "kind": "activation", "exact": False})
    return segments


# ---------------------------------------------------------------------------
# Model servers: command lines, listening ports, Prometheus metrics
# ---------------------------------------------------------------------------

# The same concept, spelled four ways: llama.cpp / LM Studio, KoboldCpp, TGI and
# vLLM each invented their own flag names. The UI only cares about the values.
_MODEL_FLAGS = {"--model", "-m", "--hf", "--repo", "--model-id", "--model-path",
                "--gguf", "--gguf-file"}
_CTX_FLAGS = {"--ctx-size", "-c", "--contextsize", "--context-size", "--ctx",
              "--max-model-len", "--fit-ctx", "--max-total-tokens", "--num-ctx"}
_LAYER_FLAGS = {"--n-gpu-layers", "-ngl", "--gpu-layers", "--gpulayers",
                "--n_gpu_layers"}
_PORT_FLAGS = {"--port", "-p"}
_HOST_FLAGS = {"--host", "--listen", "--listen-host"}
_BATCH_FLAGS = {"--batch-size", "-b", "--n-batch"}
_SPLIT_FLAGS = {"--tensor-split", "-ts"}
# The multimodal projector (vision encoder + projector) is a separate GGUF in
# llama.cpp and the llama.cpp family; LM Studio passes its path here.
_MMPROJ_FLAGS = {"--mmproj", "--mmproj-file", "--mmproj-path", "--clip-model"}
# Speculative decoding's draft model (target model stays in --model).
_DRAFT_MODEL_FLAGS = {"--spec-draft-model", "--draft-model", "--model-draft", "-md"}


def is_gguf(path: str) -> bool:
    """True when the file starts with the GGUF magic (extension is irrelevant)."""
    try:
        with open(path, "rb") as handle:
            return handle.read(4) == b"GGUF"
    except OSError:
        return False


def parse_server_flags(cmd: list[str]) -> dict:
    """A model server's command line -> the values the UI shows.

    One parser for the whole family. llama.cpp (LM Studio, llama-server,
    llama-swap, llamafile): ``-ngl`` / ``--ctx-size`` / ``-m``. KoboldCpp:
    ``--gpulayers`` / ``--contextsize`` and a *positional* ``model.gguf``. TGI:
    ``--model-id`` / ``--max-total-tokens``. vLLM: ``--model`` (an HF id or a
    directory) / ``--max-model-len``.

    Returns only the keys that were present: ``model_path``, ``mmproj_path``,
    ``draft_path``, ``host``, ``port``, ``ctx``, ``n_gpu_layers``, ``n_batch``,
    ``flash_attn``, ``tensor_split``, ``ctk``, ``ctv``, ``kv_offload``,
    ``n_cpu_moe``, ``cpu_moe``, ``n_cpu_ffn``, ``device``, ``device_none``,
    ``override_tensor``, ``load_mode``, ``spec_type``, ``no_mmproj_offload``,
    ``mmproj_device``, ``mmproj_disabled``.
    """
    out: dict = {}
    for index, arg in enumerate(cmd):
        low = arg.lower()
        following = cmd[index + 1] if index + 1 < len(cmd) else None
        if low in _MODEL_FLAGS and following:
            out["model_path"] = following
        elif low in _PORT_FLAGS:
            port = _int_or_none(following)
            if port:
                out["port"] = port
        elif low in _HOST_FLAGS and following:
            out["host"] = following
        elif low in _CTX_FLAGS:
            ctx = _int_or_none(following)
            if ctx:
                out["ctx"] = ctx
        elif low in _LAYER_FLAGS:
            value = _int_or_none(following)
            if value is not None:
                out["n_gpu_layers"] = value
        elif low in _BATCH_FLAGS:
            value = _int_or_none(following)
            if value is not None:
                out["n_batch"] = value
        elif low in ("--flash-attn", "-fa"):
            out["flash_attn"] = (following if following and not following.startswith("-")
                                 else "on")
        elif low in _SPLIT_FLAGS and following:
            out["tensor_split"] = following
        elif low in ("--cache-type-k", "-ctk") and following:
            out["ctk"] = following
        elif low in ("--cache-type-v", "-ctv") and following:
            out["ctv"] = following
        elif low in ("--kv-offload", "-kvo"):
            out["kv_offload"] = True
        elif low in ("--no-kv-offload", "-nkvo"):
            out["kv_offload"] = False
        elif low == "--n-cpu-moe" and following:
            value = _int_or_none(following)
            if value is not None:
                out["n_cpu_moe"] = value
        elif low in ("--cpu-moe", "-cmoe"):
            # all MoE experts on the CPU - the boolean form of --n-cpu-moe
            out["cpu_moe"] = True
        elif low in ("--n-cpu-ffn", "-ncffn") and following:
            value = _int_or_none(following)
            if value is not None:
                out["n_cpu_ffn"] = value
        elif low in ("--device", "-dev") and following:
            # `--device none` = don't offload at all (llama.cpp ignores -ngl);
            # a device list only picks which cards, it is not a CPU split.
            out["device"] = following
            if following.strip().lower() == "none":
                out["device_none"] = True
        elif low in ("--override-tensor", "-ot") and following:
            out["override_tensor"] = following
        elif low == "--load-mode" and following:
            out["load_mode"] = following
        elif low == "--spec-type" and following:
            out["spec_type"] = following
        elif low in _MMPROJ_FLAGS and following:
            out["mmproj_path"] = following
        elif low in _DRAFT_MODEL_FLAGS and following:
            out["draft_path"] = following
        elif low == "--no-mmproj-offload":
            out["no_mmproj_offload"] = True
        elif low == "--mmproj-device" and following:
            # LM Studio's spelling: `--mmproj-device none` keeps the vision
            # encoder on the CPU, the same as llama.cpp's --no-mmproj-offload.
            out["mmproj_device"] = following
            if following.strip().lower() == "none":
                out["no_mmproj_offload"] = True
        elif low == "--no-mmproj":
            out["mmproj_disabled"] = True

    if "model_path" not in out:
        # KoboldCpp and `llama-server model.gguf` pass the file positionally.
        # Skip the --mmproj value: it is also a .gguf and often comes first.
        mmproj = out.get("mmproj_path")
        draft = out.get("draft_path")
        for arg in cmd:
            if arg.startswith("-") or (mmproj and arg == mmproj) or (draft and arg == draft):
                continue
            if arg.lower().endswith(".gguf") or is_gguf(arg):
                out["model_path"] = arg
                break
    return out


def _mmproj_flag_name(flags) -> str:
    """The flag spelling that kept the vision encoder on the CPU."""
    flags = flags or {}
    if flags.get("mmproj_device"):
        return f"--mmproj-device {flags['mmproj_device']}"
    return "--no-mmproj-offload"


def ports_from_connections(connections) -> list[int]:
    """LISTEN ports out of psutil connection objects (pure, so it can be tested)."""
    ports = set()
    for conn in connections or []:
        try:
            if str(getattr(conn, "status", "")).upper() != "LISTEN":
                continue
            port = getattr(getattr(conn, "laddr", None), "port", None)
            if port:
                ports.add(int(port))
        except (TypeError, ValueError):
            continue
    return sorted(ports)


def listening_ports(pid: int) -> list[int]:
    """TCP ports the process listens on; [] when we are not allowed to look."""
    if not pid:
        return []
    try:
        return ports_from_connections(psutil.Process(pid).net_connections(kind="inet"))
    except Exception:
        return []


def prometheus_values(text: str) -> dict:
    """Parse the text exposition format: metric name -> every sample value."""
    values: dict = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, rest = line.partition(" ")
        parts = rest.split()
        if not name or not parts:
            continue
        try:
            value = float(parts[0])
        except ValueError:
            continue
        values.setdefault(name.split("{", 1)[0], []).append(value)
    return values


def first_metric(values: dict, *names: str):
    """The largest sample of the first metric that exists (vLLM renames things)."""
    for name in names:
        samples = values.get(name)
        if samples:
            return max(samples)
    return None


def metrics_sample(values: dict, previous=None, now: float = 0.0):
    """vLLM's ``/metrics`` -> the same shape ``/slots`` produces, plus next state.

    ``previous`` is the tuple this returned last time, so the monotonic
    ``*_tokens_total`` counters can be turned into tok/s.
    """
    usage = first_metric(values, "vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc")
    if usage is not None and usage > 1.0:      # some builds report percent already
        usage = usage / 100.0
    running = first_metric(values, "vllm:num_requests_running")
    waiting = first_metric(values, "vllm:num_requests_waiting")
    gen_total = sum(values.get("vllm:generation_tokens_total") or []) or None
    prompt_total = sum(values.get("vllm:prompt_tokens_total") or []) or None

    gen_rate = prompt_rate = None
    if previous and gen_total is not None:
        prev_time, prev_gen, prev_prompt = previous
        span = max(1e-3, now - prev_time)
        if gen_total >= prev_gen:
            gen_rate = (gen_total - prev_gen) / span
        if prompt_total is not None and prompt_total >= prev_prompt:
            prompt_rate = (prompt_total - prev_prompt) / span

    latest = {
        "source": "/metrics",
        "error": None,
        "slots_total": None,            # vLLM does not publish a slot count
        "slots_busy": int(running) if running is not None else None,
        "requests_running": int(running) if running is not None else None,
        "requests_waiting": int(waiting) if waiting is not None else None,
        "tokens_cached": None,
        "kv_usage_pct": usage * 100.0 if usage is not None else None,
        "gen_tok_s": gen_rate if gen_rate and gen_rate > 0.05 else None,
        "prompt_tok_s": prompt_rate if prompt_rate and prompt_rate > 0.05 else None,
        "prefix_cache_pct": None,
    }
    return latest, (now, gen_total or 0, prompt_total or 0)


def llm_process_info(pid: int) -> dict:
    """What we can learn about a model server from its command line + GGUF."""
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        cmd = proc.cmdline()
    except Exception:
        return {}

    blob = (name + " " + " ".join(cmd)).lower()
    if not any(hint in blob for hint in LLM_EXE_HINTS):
        return {}

    parsed = parse_server_flags(cmd)
    model_path = parsed.get("model_path")
    host = parsed.get("host") or "127.0.0.1"
    port = parsed.get("port")
    ctx = parsed.get("ctx")
    flags = {key: value for key, value in parsed.items()
             if key not in ("model_path", "host", "mmproj_path", "draft_path")}

    if model_path and not os.path.isfile(model_path):
        model_path = None

    model = read_gguf(model_path) if model_path else {}
    notes = []
    if not model and model_path:
        try:
            model = {"name": os.path.splitext(os.path.basename(model_path))[0],
                     "path": model_path, "size_bytes": os.path.getsize(model_path)}
        except Exception:
            model = {}
        notes.append("GGUF header could not be read")

    n_ctx = ctx or model.get("ctx_train") or 0
    kv_per_token = estimate_kv_bytes_per_token(model, flags)

    # A multimodal model is two allocations: the text transformer in the model
    # GGUF and the vision tower/projector in a separate mmproj file (llama.cpp
    # family). Some conversions bundle the vision tensors in the main GGUF; use
    # that when no mmproj was passed. Never double-count the two.
    mmproj_path = None if flags.get("mmproj_disabled") else parsed.get("mmproj_path")
    if mmproj_path and not os.path.isfile(mmproj_path):
        mmproj_path = None
    mmproj = read_gguf(mmproj_path) if mmproj_path else {}
    mmproj_bytes = int(mmproj.get("size_bytes") or 0) if mmproj else 0
    if mmproj_path and not mmproj_bytes:
        try:
            mmproj_bytes = os.path.getsize(mmproj_path)
        except OSError:
            mmproj_bytes = 0
    model_vision_bytes = int(model.get("vision_bytes") or 0)
    model_size = int(model.get("size_bytes") or 0)
    if mmproj_bytes:
        vision = {"bytes": mmproj_bytes, "text_bytes": model_size,
                  "source": "mmproj", "mmproj_path": mmproj_path,
                  "mmproj_bytes": mmproj_bytes,
                  "mmproj_name": mmproj.get("name") or os.path.basename(mmproj_path),
                  "mmproj_quant": mmproj.get("quant") or None,
                  "model_vision_bytes": 0}
    elif model_vision_bytes:
        vision = {"bytes": model_vision_bytes,
                  "text_bytes": max(0, model_size - model_vision_bytes),
                  "source": "tensors", "mmproj_path": None,
                  "mmproj_bytes": 0, "model_vision_bytes": model_vision_bytes}
    else:
        vision = {"bytes": 0, "text_bytes": model_size, "source": "none",
                  "mmproj_path": None, "mmproj_bytes": 0,
                  "model_vision_bytes": 0}

    # Speculative decoding loads a second, smaller model in the same process
    # (--spec-draft-model). It gets its own slice in the map, so read its GGUF
    # header too rather than treating its bytes as unexplained process memory.
    draft_path = parsed.get("draft_path")
    if draft_path and not os.path.isfile(draft_path):
        draft_path = None
    draft_model = read_gguf(draft_path) if draft_path else {}
    draft = {}
    if draft_path:
        try:
            draft_size = int(draft_model.get("size_bytes") or
                             os.path.getsize(draft_path))
        except OSError:
            draft_size = 0
        draft = {
            "path": draft_path,
            "name": (draft_model.get("name") or
                     os.path.splitext(os.path.basename(draft_path))[0]),
            "size_bytes": draft_size,
            "quant": draft_model.get("quant") or "",
            "layers": draft_model.get("layers") or 0,
            "ctx_train": draft_model.get("ctx_train") or 0,
            "kv_bytes_per_token": estimate_kv_bytes_per_token(draft_model, flags),
        }

    return {
        "flags": flags,
        # The port can be unknown (Ollama's runner is given a random one): the
        # worker then falls back to whatever the process is listening on.
        "server": {"url": f"http://{host}:{port}" if port else None, "port": port,
                   "host": host, "n_ctx": n_ctx},
        "server_source": "command line" if port else "process scan",
        "n_ctx": n_ctx,
        "models": [model] if model else [],
        "vision": vision,
        "draft": draft,
        "kv_bytes_per_token": kv_per_token,
        "segments": [],
        "notes": notes,
    }


def process_kind(pid: int, name: str) -> str:
    low = (name or "").lower()
    if pid <= 4 or low in ("system", "system idle process", "registry", "memory compression"):
        return "kernel"
    if low == "dwm.exe":
        return "compositor"
    if low in ("csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
               "smss.exe", "lsass.exe", "svchost.exe", "explorer.exe"):
        return "system"
    if any(browser in low for browser in ("chrome", "msedge", "firefox", "brave",
                                          "opera", "vivaldi", "iexplore")):
        return "browser"
    return "app"


def list_adapters() -> list:
    """Seed list - the worker adopts the helper's DXGI adapters a moment later."""
    return []


def gpu_kind(name: str, vram: int = 0) -> str:
    """Is this adapter a discrete card or an integrated one?

    Identity beats VRAM size: an AMD APU reports a BIOS carve-out as "dedicated"
    memory, so a size-only test puts an APU next to a Radeon RX and thinks the
    machine has two real cards. The per-brand rules live in the vendor modules
    (modules/{nvidia,amd,intel}.py); the registry dispatches by name and falls
    back to the VRAM-size rule for a name no vendor claims.
    """
    return modules.kind(name, vram)


def _group_vram(group: dict) -> int:
    """Dedicated VRAM of a card group in bytes (cards carry it in several shapes)."""
    total = 0
    for card in group.get("cards") or []:
        size = card.get("vram")
        if not size:
            size = (card.get("sensors") or {}).get("mem_total")
        if not size:
            size = (card.get("snap") or {}).get("vram_total")
        total += int(size or 0)
    return total


def default_view(groups: list) -> int | None:
    """Which card to show first: the discrete GPU, else the combined view.

    A laptop lists its iGPU and dGPU as two groups; starting on the iGPU's empty
    charts (or on a mix of both) is noise, so pick the group with real dedicated
    VRAM when exactly one group has it. Machines with two discrete cards - SLI
    with different names, hybrid AMD+NVIDIA - keep the combined view, and a
    single-GPU machine has nothing to choose.
    """
    if len(groups) < 2:
        return None
    sized = sorted(((_group_vram(group), group) for group in groups),
                   key=lambda item: item[0], reverse=True)

    discrete = [(vram, group) for vram, group in sized
                if gpu_kind(group.get("name") or "", vram) == "discrete"]
    if discrete:
        # the biggest discrete card is the primary one (two cards on one box)
        return max(discrete, key=lambda item: item[0])[1]["id"]

    # Nothing identified itself as discrete: fall back to the VRAM spread.
    best_bytes, best_group = sized[0]
    if best_bytes >= DISCRETE_VRAM and all(size < INTEGRATED_VRAM
                                          for size, _group in sized[1:]):
        return best_group["id"]
    return None


def group_adapters(adapters: list) -> list:
    """Group adapters into cards; identical GPUs (SLI / NVLink) share one card."""
    groups: list = []
    for adapter in adapters:
        key = (norm_name(adapter.get("name")), adapter.get("vendor"))
        for group in groups:
            if (norm_name(group["name"]), group["vendor"]) == key:
                group["cards"].append(adapter)
                break
        else:
            groups.append({
                "id": len(groups),
                "name": adapter.get("name") or "GPU",
                "vendor": adapter.get("vendor"),
                "cards": [adapter],
            })
    for group in groups:
        count = len(group["cards"])
        group["short"] = short_label(group["name"])
        group["label"] = f"{group['short']} x{count}" if count > 1 else group["short"]
        group["linked"] = count > 1
    return groups


SUM_SENSOR_KEYS = {"power", "mem_used", "mem_total", "pcie_rx_mbps", "pcie_tx_mbps",
                   "fan_rpm"}


def aggregate_sensors(items: list) -> dict:
    """Sum capacity-like values, keep the highest for temperatures/loads/clocks."""
    if not items:
        return {}
    if len(items) == 1:
        return dict(items[0])
    keys = set()
    for item in items:
        keys.update(item)
    out = {}
    for key in keys:
        numbers = [item.get(key) for item in items
                   if isinstance(item.get(key), (int, float))]
        if not numbers:
            out[key] = items[0].get(key)
        elif key in SUM_SENSOR_KEYS:
            out[key] = sum(numbers)
        else:
            out[key] = max(numbers)
    sources = {item.get("sensor_source") for item in items if item.get("sensor_source")}
    if sources:
        order = {"nvidia-smi": 0, "NVAPI": 1, "ADL": 1, "IGCL": 1}
        out["sensor_source"] = " + ".join(
            sorted(sources, key=lambda name: (order.get(name, 2), name)))
    return out


def aggregate_pcie(items: list) -> dict:
    if not items:
        return {"rx_mbps": None, "tx_mbps": None}
    rx = [item.get("rx_mbps") for item in items if item.get("rx_mbps") is not None]
    tx = [item.get("tx_mbps") for item in items if item.get("tx_mbps") is not None]
    return {"rx_mbps": sum(rx) if rx else None, "tx_mbps": sum(tx) if tx else None}


def proc_sort_key(proc: dict, col: int):
    """Sort value for one process-table column (0=PID..5=GPU).

    Numeric columns return the number, so 6 GB sorts above 10 GB - sorting the
    displayed text ("6.00 GB" vs "10.20 GB") would put 10 first. Text columns
    are case-folded.
    """
    if col == 0:
        return proc.get("pid") or 0
    if col == 1:
        return (proc.get("name") or "").lower()
    if col == 2:
        return (proc.get("kind") or "").lower()
    if col == 3:
        return proc.get("vram_bytes") or 0
    if col == 4:
        return proc.get("shared_bytes") or 0
    if col == 5:
        return proc.get("gpu_pct") or 0
    return ""


def merge_processes(lists: list) -> list:
    """Add a process's VRAM across adapters; one row per pid."""
    merged: dict = {}
    order: list = []
    for procs in lists:
        for proc in procs:
            pid = proc.get("pid")
            if pid not in merged:
                row = dict(proc)
                row["vram_bytes"] = proc.get("vram_bytes") or 0
                row["shared_bytes"] = proc.get("shared_bytes") or 0
                merged[pid] = row
                order.append(pid)
            else:
                row = merged[pid]
                row["vram_bytes"] = (row.get("vram_bytes") or 0) + (proc.get("vram_bytes") or 0)
                row["shared_bytes"] = (row.get("shared_bytes") or 0) + (proc.get("shared_bytes") or 0)
                values = [v for v in (row.get("gpu_pct"), proc.get("gpu_pct")) if v is not None]
                row["gpu_pct"] = max(values) if values else None
                if not row.get("llm") and proc.get("llm"):
                    row["llm"] = proc["llm"]
    return [merged[pid] for pid in order]


def merge_snapshots(items: list) -> dict:
    """Merge per-adapter snapshots: VRAM sums, one process row per pid.

    ``llm_resident_total`` is the summed resident block of the top LLM process
    across every adapter - the model file's real footprint on the cards. The
    per-card map uses it so each card's model block is its measured share of
    the file, not the whole file (the process's VRAM spans all the cards).
    """
    snaps = [item for item in items if item]
    if not snaps:
        return {}
    base = dict(snaps[0])
    base["processes"] = merge_processes([snap.get("processes") or [] for snap in snaps])
    for key in ("vram_used", "vram_total", "attributed"):
        values = [snap.get(key) for snap in snaps if snap.get(key)]
        if values:
            base[key] = sum(values)
    if len(snaps) > 1:
        base["memory_note"] = f"summed over {len(snaps)} GPUs"
    totals: dict = {}
    for snap in snaps:
        for proc in snap.get("processes") or []:
            if proc.get("llm"):
                totals[proc.get("pid")] = totals.get(proc.get("pid"), 0) + \
                    (proc.get("vram_bytes") or 0)
    if totals:
        pid = max(totals, key=totals.get)
        base["llm_resident_total"] = totals[pid]
    return base


def merge_cards(cards: list) -> dict:
    """One adapter dict for a whole card group, or for the combined view."""
    items = [card for card in cards if card]
    return {
        "sensors": aggregate_sensors([card.get("sensors") or {} for card in items]),
        "pcie": aggregate_pcie([card.get("pcie") or {} for card in items]),
        "snap": merge_snapshots([card.get("snap") for card in items]),
        "error": next((card.get("error") for card in items if card.get("error")), None),
    }


def helper_exe() -> str | None:
    """The headless sensor helper: bundled (_MEIPASS) or next to the app."""
    roots = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        roots.append(bundle)
    roots.append(app_dir())
    for root in roots:
        candidate = os.path.join(root, "helper", "sensor-host.exe")
        if os.path.exists(candidate):
            return candidate
    return None


# ---------------------------------------------------------------------------
# One window, one helper: process-lifetime guards
# ---------------------------------------------------------------------------

_SINGLE_INSTANCE_MUTEX = None
_KILL_ON_CLOSE_JOB = None


class SingleInstanceError(RuntimeError):
    """Another GPU-Observe window already owns the single-instance mutex."""


def acquire_single_instance() -> bool:
    """True when this process may open the window.

    A named mutex is released by the OS when the process exits, so a crash
    leaves no stale lock. ``--once`` never creates a window and is unaffected;
    ``--shot`` creates one, so close the interactive app before taking a shot.
    """
    global _SINGLE_INSTANCE_MUTEX
    if os.name != "nt":
        return True
    if _SINGLE_INSTANCE_MUTEX:
        return True
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool,
                                          ctypes.c_wchar_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.CreateMutexW(
            None, False, "Local\\GPU-Observe-single-instance")
        if not handle:
            return True
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _SINGLE_INSTANCE_MUTEX = handle
        return True
    except Exception:
        return True


def _kill_on_close_job():
    """Create (once) a job that kills its children when this process exits."""
    global _KILL_ON_CLOSE_JOB
    if os.name != "nt":
        return None
    if _KILL_ON_CLOSE_JOB:
        return _KILL_ON_CLOSE_JOB
    try:
        import ctypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong),
                        ("OtherTransferCount", ctypes.c_ulonglong)]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", ctypes.c_uint32),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", ctypes.c_uint32),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", ctypes.c_uint32),
                        ("SchedulingClass", ctypes.c_uint32)]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [("BasicLimitInformation",
                         JOBOBJECT_BASIC_LIMIT_INFORMATION),
                        ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                     ctypes.c_void_p,
                                                     ctypes.c_uint32]
        if not kernel32.SetInformationJobObject(
                ctypes.c_void_p(job), 9, ctypes.byref(info),
                ctypes.sizeof(info)):
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        _KILL_ON_CLOSE_JOB = job
        return job
    except Exception:
        return None


def assign_to_kill_job(proc) -> None:
    """Put a child in the kill-on-close job; fail open on any error."""
    if os.name != "nt" or proc is None:
        return
    job = _kill_on_close_job()
    handle = getattr(proc, "_handle", None)
    if not job or not handle:
        return
    try:
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p,
                                                      ctypes.c_void_p]
        kernel32.AssignProcessToJobObject(ctypes.c_void_p(job),
                                          ctypes.c_void_p(int(handle)))
    except Exception:
        pass


def map_gpu_payload(gpu: dict) -> dict:
    """Turn one GPU of the sensor host's JSON into the dashboard sensor dict.

    LHM conventions: SmallData values are megabytes, Throughput values are
    kilobytes per second, Load/Temperature/Clock/Power are plain units.
    """
    values = {}
    for sensor in gpu.get("sensors") or []:
        key = (sensor.get("type") or "", sensor.get("name") or "")
        if key not in values and isinstance(sensor.get("value"), (int, float)):
            values[key] = float(sensor["value"])

    def number(stype: str, *names: str, strict: bool = False):
        for candidate in names:
            if (stype, candidate) in values:
                return values[(stype, candidate)]
        if not strict:
            for (kind, _name), value in values.items():
                if kind == stype:
                    return value
        return None

    # The vendor profile supplies this card's sensor-name table; the generic
    # list (modules.GENERIC_SENSORS) is the fallback for unknown vendors and
    # for fields a profile leaves out. This is what keeps the per-brand quirks
    # (NVIDIA "GPU Memory Junction" vs AMD "GPU Memory") in modules/ instead of
    # here.
    profile = modules.profile_for_name(
        f"{gpu.get('prefix') or ''} {gpu.get('name') or ''}")

    def names(field: str):
        return modules.sensor_names(field, profile)

    def strict_for(field: str) -> bool:
        return True if profile is None else profile.is_strict(field)

    fan_rpm = None
    for (kind, name), value in values.items():
        if kind == "Fan" and "GPU" in name:
            fan_rpm = value
            break

    mem_used = number("SmallData", *names("mem_used"))
    mem_total = number("SmallData", *names("mem_total"))
    pcie_rx = number("Throughput", *names("pcie_rx"))
    pcie_tx = number("Throughput", *names("pcie_tx"))

    # Windows' GPU Engine counters expose per-engine D3D loads - the same ones
    # Task Manager's per-engine graph shows. CUDA kernels land on "Cuda" on
    # NVIDIA and on "Compute_N" for every vendor (AMD/Intel included), so the
    # busiest of those is the compute activity worth charting.
    engines = {name[4:]: value for (kind, name), value in values.items()
               if kind == "Load" and name.startswith("D3D ")}
    # A per-engine load is a percentage of that engine, but the driver may
    # report several instances under one name and the library adds them up, so
    # the raw figure can read 144% while the card is simply busy. Clip it: a
    # utilisation chart that runs past its own 100% axis is just confusing.
    compute_load = clamp_percent(
        max((value for name, value in engines.items()
             if name.startswith("Compute") or name == "Cuda"), default=None))

    return {
        "name": gpu.get("name") or "GPU",
        "prefix": gpu.get("prefix") or "",
        "driver": "",
        "gpu_util": number("Load", *names("gpu_util")),
        "mem_util": number("Load", *names("mem_util")),
        "temp": number("Temperature", *names("temp")),
        "power": number("Power", *names("power")),
        "sm_clock": number("Clock", *names("sm_clock")),
        "mem_clock": number("Clock", *names("mem_clock")),
        "fan_rpm": fan_rpm,
        "hot_spot": number("Temperature", *names("hot_spot")),
        # strict: a card without a memory sensor must show "--", never borrow
        # the core temperature - the fallback below returns the *first* sensor
        # of a type, which is the core on every AMD card. Whether a field is
        # strict is the vendor profile's call (strict_fields).
        "mem_temp": number("Temperature", *names("mem_temp"),
                           strict=strict_for("mem_temp")),
        "video_load": number("Load", *names("video_load")),
        "bus_load": number("Load", *names("bus_load")),
        "compute_load": compute_load,
        "copy_load": clamp_percent(engines.get("Copy")),
        "voltage": number("Voltage", *names("voltage")),
        "mem_used": int(mem_used * MIB) if mem_used is not None else None,
        "mem_total": int(mem_total * MIB) if mem_total is not None else None,
        "pcie_rx_mbps": (pcie_rx / 1024.0) if pcie_rx is not None else None,
        "pcie_tx_mbps": (pcie_tx / 1024.0) if pcie_tx is not None else None,
        "sensor_source": helper_source_name(gpu),
    }


def helper_source_name(gpu: dict) -> str:
    """Vendor API the helper reads this card through (NVAPI / ADL / IGCL).

    The label comes from the vendor profile (modules/), so a new brand module
    brings its own source label with it.
    """
    text = f"{gpu.get('prefix') or ''} {gpu.get('name') or ''}".lower()
    return modules.source_label(text)


def map_host_payload(payload: dict) -> list:
    """Map every GPU the helper reports."""
    return [map_gpu_payload(gpu) for gpu in (payload.get("gpus") or [])]


def match_helper_gpu(adapter: dict, helper_gpus: list, taken: set) -> dict:
    """Pick the helper GPU that belongs to this DXGI adapter."""
    wanted = norm_name(adapter.get("name"))
    vendor = adapter.get("vendor") or ""

    def score(candidate: dict) -> int:
        name = norm_name(candidate.get("name"))
        if not name:
            return 0
        prefix = candidate.get("prefix") or ""
        same_vendor = bool(vendor) and vendor in prefix
        if name == wanted:
            return 5
        if name.startswith(wanted) or wanted.startswith(name):
            return 4
        if same_vendor and (wanted[:6] in name or name[:6] in wanted):
            return 3
        return 2 if same_vendor else 0

    best, best_score = None, 0
    for candidate in helper_gpus:
        if id(candidate) in taken:
            continue
        value = score(candidate)
        if value > best_score:
            best, best_score = candidate, value
    if best is not None:
        taken.add(id(best))
    return best or {}


def find_api_key(pid) -> str | None:
    """llama-server is launched with `--api-key <key>`; LM Studio passes one."""
    try:
        import psutil
        args = psutil.Process(pid).cmdline()
    except Exception:
        return None
    for index, arg in enumerate(args[:-1]):
        if arg in ("--api-key", "--api_key"):
            return args[index + 1]
    return None


class LlmProbe(QThread):
    """Polls a local model server for live state, whatever it speaks.

    Two protocols cover the field:

    * llama.cpp family (LM Studio, llama-server, llama-swap, llamafile, and
      Ollama's runner, which is llama.cpp underneath): ``/slots`` - per-slot
      tokens, KV occupancy, busy slots.
    * Prometheus-shaped servers (vLLM): ``/metrics`` - KV cache usage, running
      requests, and the ``*_tokens_total`` counters the tok/s rates come from.

    The base URL is discovered too: the command line's ``--port`` first, then
    whatever the process is listening on, so a server that never passes
    ``--port`` is still probed. ``/slots`` wins over ``/metrics`` on each base,
    and the winner is kept until it stops answering.
    """

    ENDPOINTS = (("slots", "/slots"), ("metrics", "/metrics"))

    def __init__(self, urls, api_key: str | None = None,
                 interval: float = 0.8, parent=None) -> None:
        super().__init__(parent)
        if isinstance(urls, str):
            urls = [urls]
        self.bases = [str(url).rstrip("/") for url in urls if url]
        self.base = self.bases[0] if self.bases else ""
        self.api_key = api_key
        self.interval = max(0.1, float(interval))
        self.latest: dict = {}
        self.mode: str | None = None
        self._stop = threading.Event()
        self._previous = None

    def stop(self) -> None:
        self._stop.set()

    @property
    def source(self):
        return self.latest.get("source")

    def _get(self, base: str, path: str) -> str:
        request = urllib.request.Request(base + path)
        if self.api_key:
            request.add_header("Authorization", "Bearer " + self.api_key)
        with urllib.request.urlopen(request, timeout=1.5) as response:
            return response.read().decode("utf-8", "replace")

    def _discover(self) -> bool:
        for base in self.bases:
            for mode, path in self.ENDPOINTS:
                try:
                    body = self._get(base, path)
                except Exception:
                    continue
                if mode == "slots" and body.lstrip().startswith("["):
                    self.base, self.mode = base, mode
                    return True
                # llama.cpp's own /metrics is a different beast, so only accept
                # a Prometheus endpoint that actually speaks vLLM.
                if mode == "metrics" and "vllm:" in body:
                    self.base, self.mode = base, mode
                    return True
        return False

    def _slots_sample(self, slots: list, now: float) -> dict:
        busy = [slot for slot in slots if slot.get("is_processing")]
        decoded = sum(int((slot.get("next_token") or [{}])[0].get("n_decoded") or 0)
                      for slot in busy)
        processed = sum(int(slot.get("n_prompt_tokens_processed") or 0) for slot in busy)

        gen_rate = prompt_rate = None
        if self._previous is not None:
            prev_t, prev_decoded, prev_processed = self._previous
            span = max(1e-3, now - prev_t)
            if decoded >= prev_decoded:
                gen_rate = (decoded - prev_decoded) / span
            if processed >= prev_processed:
                prompt_rate = (processed - prev_processed) / span
        self._previous = (now, decoded, processed)

        tokens = [int(slot.get("n_prompt_tokens") or 0)
                  + int((slot.get("next_token") or [{}])[0].get("n_decoded") or 0)
                  for slot in slots]
        # n_ctx is the whole (often unified) pool on every slot - see
        # kv_usage_percent(); summing it would divide by the slot count.
        usage = kv_usage_percent(slots)
        cached_hits = sum(int(slot.get("n_prompt_tokens_cache") or 0) for slot in slots)
        prompt_total = sum(int(slot.get("n_prompt_tokens") or 0) for slot in slots)

        return {
            "source": "/slots",
            "error": None,
            "slots_total": len(slots),
            "slots_busy": len(busy),
            "requests_running": len(busy),
            "tokens_cached": sum(tokens),
            "kv_usage_pct": usage,
            "gen_tok_s": gen_rate if gen_rate and gen_rate > 0.05 else None,
            "prompt_tok_s": prompt_rate if prompt_rate and prompt_rate > 0.05 else None,
            "prefix_cache_pct": (cached_hits / prompt_total * 100.0) if prompt_total else None,
        }

    def run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                if self.mode is None and not self._discover():
                    self.latest = {
                        "source": None,
                        "error": ("no /slots or /metrics answered on "
                                  + ", ".join(self.bases)),
                    }
                    self._stop.wait(self.interval)
                    continue
                body = self._get(self.base,
                                 "/slots" if self.mode == "slots" else "/metrics")
                now = time.monotonic()
                if self.mode == "slots":
                    slots = json.loads(body)
                    if not isinstance(slots, list):
                        raise ValueError("unexpected /slots payload")
                    self.latest = self._slots_sample(slots, now)
                else:
                    self.latest, self._previous = metrics_sample(
                        prometheus_values(body), self._previous, now)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    self.latest = {
                        "source": "/" + self.mode if self.mode else None,
                        "error": f"HTTP {exc.code} - the server needs an API key",
                    }
                    self._stop.set()
                    break
                self.mode, self._previous = None, None
                self.latest = {"source": None, "error": f"HTTP {exc.code}"}
            except Exception as exc:
                self.mode, self._previous = None, None
                self.latest = {"source": None, "error": f"{type(exc).__name__}: {exc}"}

            self._stop.wait(max(0.1, self.interval - (time.monotonic() - started)))


class SensorHost(QThread):
    """Runs helper/sensor-host.exe and consumes its JSON lines.

    The helper reads GPU sensors through LibreHardwareMonitorLib (NVAPI/ADL/IGCL
    - user mode, no kernel driver, no admin), prints one JSON line per sample
    and is owned by us: it starts when the vendor tool is missing and dies with
    the app. No window, no tray icon, no elevation.
    """

    def __init__(self, interval: float = 1.0, parent=None) -> None:
        super().__init__(parent)
        self.interval = max(0.1, float(interval))
        self.latest: dict = {}
        self.gpus: list = []
        self.adapters_payload: list = []
        self.proc_rows: dict = {}
        self.adapter_memory: dict = {}
        self.proc_memory_source: str | None = None
        self.error: str | None = None
        self._stop = threading.Event()
        self._proc = None

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(1000)
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    @staticmethod
    def _pick(gpus: list) -> dict:
        """Best single GPU for legacy callers (discrete before integrated)."""
        def rank(gpu: dict) -> int:
            prefix = gpu.get("prefix") or ""
            if prefix.startswith("/gpu-amd"):
                return 0
            if prefix.startswith("/gpu-nvidia"):
                return 1
            return 2
        return dict(sorted(gpus, key=rank)[0]) if gpus else {}

    def _spawn(self):
        exe = helper_exe()
        if not exe:
            raise RuntimeError("sensor helper is missing (helper/sensor-host.exe)")
        proc = subprocess.Popen(
            [exe, str(int(self.interval * 1000))],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, text=True, bufsize=1,
            creationflags=NO_WINDOW,
        )
        # Job object with KILL_ON_JOB_CLOSE: even os._exit / a crash takes the
        # helper with us, so a hard-exited test run cannot orphan it.
        assign_to_kill_job(proc)
        return proc

    def run(self) -> None:
        restarts = 0
        while not self._stop.is_set():
            try:
                self._proc = self._spawn()
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                return

            try:
                for line in self._proc.stdout:
                    if self._stop.is_set():
                        break
                    line = line.strip()
                    if not line.startswith("DATA "):
                        continue
                    try:
                        payload = json.loads(line[5:])
                    except Exception:
                        continue
                    if payload.get("error"):
                        self.error = str(payload["error"])
                        continue
                    parsed = map_host_payload(payload)
                    if parsed:
                        self.gpus = parsed
                        self.latest = self._pick(parsed)
                        self.error = None
                    if payload.get("adapters"):
                        self.adapters_payload = payload["adapters"]
                    if payload.get("processes") is not None:
                        self.proc_rows = payload["processes"]
                    if payload.get("adapter_memory") is not None:
                        self.adapter_memory = payload["adapter_memory"]
                    if payload.get("proc_memory_source"):
                        self.proc_memory_source = payload["proc_memory_source"]
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"

            try:
                self._proc.kill()
            except Exception:
                pass

            if self._stop.is_set() or restarts >= 2:
                self.error = self.error or "sensor helper exited"
                return
            restarts += 1
            self.error = "sensor helper exited — retrying"
            self._stop.wait(8.0)


class SystemSampler:
    """CPU / RAM / swap via psutil."""

    def __init__(self) -> None:
        self.psutil = None
        try:
            import psutil
            psutil.cpu_percent(interval=None)  # prime the rate
            self.psutil = psutil
        except Exception:
            self.psutil = None

    def sample(self) -> dict:
        if self.psutil is None:
            return {}
        try:
            vm = self.psutil.virtual_memory()
            sw = self.psutil.swap_memory()
            return {
                "cpu": self.psutil.cpu_percent(interval=None),
                "ram_used": vm.total - vm.available,
                "ram_total": vm.total,
                "swap_used": sw.used,
                "swap_total": sw.total,
            }
        except Exception:
            return {}


# ---------------------------------------------------------------------------
# Sampling thread
# ---------------------------------------------------------------------------

class MonitorWorker(QThread):
    """Samples *every* adapter off the UI thread and emits one payload per tick.

    Fast values (helper sensors) follow the requested interval; the expensive
    bits keep their own cadence: nvidia-smi subprocesses ~2/s, the helper's
    process counters 2/s, so even a 0.1 s interval stays cheap.
    """

    data_ready = pyqtSignal(object)
    status = pyqtSignal(str)

    SNAP_INTERVAL = 0.5
    SMI_INTERVAL = 0.4
    INVENTORY_INTERVAL = 3.0

    def __init__(self, adapters=None, interval: float = DEFAULT_INTERVAL,
                 parent=None) -> None:
        super().__init__(parent)
        self.adapters = [dict(adapter) for adapter in (adapters or [])]
        self.interval = max(0.1, float(interval))
        self._stop = threading.Event()
        self._paused = False
        self.helper = None
        self._proc_cache: dict = {}
        self._row_errors: set = set()
        self._driver_cache: dict = {}
        self._tooling_logged = False
        self._memory_source_logged = False
        self._sampler_cache: dict = {}
        self._inventory_ts = 0.0

    # -- lifecycle ---------------------------------------------------------
    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused

    @property
    def paused(self) -> bool:
        return self._paused

    def set_interval(self, value: float) -> None:
        self.interval = max(0.1, float(value))

    def stop_helper(self) -> None:
        """Stop the sensor helper directly; collector teardown can be slow."""
        helper = getattr(self, "helper", None)
        if helper is not None:
            helper.stop()
            helper.wait(3000)
            self.helper = None

    # -- sampling helpers --------------------------------------------------
    def _sampler_query(self, sampler, adapter: dict, now: float) -> dict:
        """Cached vendor-CLI read for one adapter (the sampler picks its index).

        A sampler may be rate-limited or time out; reuse the last good sample
        instead of blanking driver/source labels for a single tick.
        """
        if sampler is None:
            return {}
        key = (id(sampler), adapter.get("index"))
        cached = self._sampler_cache.get(key)
        if cached is not None and now - cached[0] < self.SMI_INTERVAL:
            return cached[1]
        values = sampler.query_for(adapter)
        if values:
            self._sampler_cache[key] = (now, values)
            return values
        return cached[1] if cached is not None else {}

    @staticmethod
    def _merge_sensors(smi_values: dict, helper_gpu: dict,
                       tool: str = "nvidia-smi") -> dict:
        """The vendor CLI for driver/limits/link, the helper for live sensors."""
        if not helper_gpu:
            return dict(smi_values or {})
        sensors = dict(smi_values or {})
        for key, value in helper_gpu.items():
            if value is None or (isinstance(value, str) and not value):
                continue
            sensors[key] = value
        if smi_values:
            vendor = helper_gpu.get("sensor_source") or "vendor sensors"
            sensors["sensor_source"] = f"{tool} + {vendor}"
        return sensors

    @staticmethod
    def _llm_target(cards: list):
        """Busiest LLM server across all adapters - LLM metrics are server-wide.

        Returns ``(urls, pid)`` with the command line's port first and then
        whatever the process is listening on, so a server that never passes
        ``--port`` (Ollama's runner) is still probed.
        """
        target, best = None, -1
        for card in cards:
            for proc in (card.get("snap") or {}).get("processes") or []:
                server = (proc.get("llm") or {}).get("server") or {}
                host = server.get("host") or "127.0.0.1"
                urls = []
                if server.get("port"):
                    urls.append("http://" + host + ":" + str(server["port"]))
                for extra in proc.get("ports") or []:
                    url = "http://" + host + ":" + str(extra)
                    if url not in urls:
                        urls.append(url)
                if not urls:
                    continue
                weight = proc.get("vram_bytes") or 0
                if weight > best:
                    target, best = (urls, proc.get("pid")), weight
        return target

    # -- snapshots from the helper ----------------------------------------
    def _adopt_adapters(self) -> None:
        """Take the adapter list (and LUIDs) from the helper's DXGI enumeration."""
        payload = getattr(self.helper, "adapters_payload", []) if self.helper else []
        if not payload:
            return
        fresh = []
        for position, entry in enumerate(payload):
            fresh.append({
                "index": position,
                "name": entry.get("name") or "GPU",
                "vendor": adapter_vendor(int(entry.get("vendor_id") or 0)),
                "luid": (entry.get("luid") or "").lower(),
                "vram": entry.get("vram"),
                "pci": None,
            })
        fresh.sort(key=lambda item: (item["vendor"] == "intel", -(item.get("vram") or 0)))
        for position, adapter in enumerate(fresh):
            adapter["index"] = position
        if [a.get("luid") for a in fresh] != [a.get("luid") for a in self.adapters]:
            self.adapters = fresh

    POLLER_NAMES = {"nvidia-smi.exe", "sensor-host.exe", "gpu-observe.exe",
                    "gputaskman.exe", "conhost.exe"}

    def _process_row(self, pid: int, dedicated: int, shared: int, gpu_pct: float) -> dict:
        info = self._proc_cache.get(pid)
        now = time.monotonic()
        if info is None or now - info[0] > 5.0:
            try:
                name = psutil.Process(pid).name()
            except Exception:
                name = ""
            llm = llm_process_info(pid) if name else {}
            ports = listening_ports(pid) if llm else []
            info = (now, name, process_kind(pid, name), llm, ports)
            self._proc_cache[pid] = info
        _stamp, name, kind, llm, ports = info
        if not name or name.lower() in self.POLLER_NAMES:
            return {}
        row = {"pid": pid, "name": name, "kind": kind,
               "vram_bytes": max(0, int(dedicated)), "shared_bytes": max(0, int(shared)),
               "gpu_pct": float(gpu_pct or 0.0)}
        if ports:
            row["ports"] = ports
        if llm:
            row["kind"] = "llm"
            row["llm"] = self._describe_llm(llm, row["vram_bytes"], row["shared_bytes"])
        return row

    @staticmethod
    def _describe_llm(llm: dict, vram: int, shared: int = 0) -> dict:
        """Attach placement-aware segments (see `llm_segments`)."""
        out = dict(llm)
        out["segments"] = llm_segments(out, vram, shared)
        return out

    def _snap_for(self, adapter: dict, rows: list, sensors: dict, driver,
                  used) -> dict:
        if not driver:
            # AMD/Intel have no nvidia-smi: read the installed driver from the
            # display class registry instead of showing "Driver --".
            name = adapter.get("name") or ""
            if name not in self._driver_cache:
                self._driver_cache[name] = windows_driver_version(name)
            driver = self._driver_cache[name]
        processes = []
        for row in rows:
            if (row.get("pid") or 0) <= 0:
                continue
            try:
                entry = self._process_row(row.get("pid") or 0,
                                          row.get("dedicated") or 0,
                                          row.get("shared") or 0,
                                          row.get("gpu_pct") or 0.0)
            except Exception as exc:
                # one unreadable process (a model server mid-load, a vanished
                # pid) must never stop the whole sampler
                self._row_error(f"{type(exc).__name__}: {exc}")
                continue
            if not entry:
                continue
            # a row with no memory and no engine time is noise (or our own probe)
            if not (entry["vram_bytes"] or entry["shared_bytes"] or entry["gpu_pct"]):
                continue
            processes.append(entry)
        # the driver cannot out-vote the card it is running on
        processes, corrected = normalize_process_vram(processes, used)
        if corrected:
            for entry in processes:
                if entry.get("llm"):
                    # segments were cut from the raw figure; cut them again
                    # from the one the card can vouch for
                    entry["llm"]["segments"] = llm_segments(
                        entry["llm"], entry["vram_bytes"], entry["shared_bytes"])
        processes.sort(key=lambda item: item["vram_bytes"], reverse=True)
        return {
            "gpu": adapter.get("name"),
            "backend": "wddm",
            "driver": driver or "",
            "adapter": {"name": adapter.get("name"), "pci": adapter.get("pci")},
            "vram_used": used if used else sum(p["vram_bytes"] for p in processes),
            "vram_total": sensors.get("mem_total") or adapter.get("vram"),
            "processes": processes,
            "attributed": sum(p["vram_bytes"] for p in processes),
            "memory_note": None,
        }

    def _ensure_pcie(self, pcies: dict, sampler, adapter: dict):
        """Start (once) the adapter's PCIe byte stream, if its sampler has one."""
        if sampler is None or adapter["index"] in pcies:
            return pcies.get(adapter["index"])
        handle = sampler.start_pcie(adapter)
        if handle is not None:
            handle.start()
            pcies[adapter["index"]] = handle
        return handle

    def _log_vendor_tools(self) -> None:
        """Once per session on AMD/Intel: note which vendor CLIs exist.

        AMD's Windows story is murky (HIP SDK ships `hipInfo`, not `rocm-smi`;
        `amd-smi` is Linux-first), so a tester's log should tell us what was
        actually installed rather than us guessing from the web.
        """
        if self._tooling_logged or not self.adapters:
            return                       # wait for the helper's adapter list
        self._tooling_logged = True
        if not any(adapter.get("vendor") in ("amd", "intel") for adapter in self.adapters):
            return
        names = modules.cli_tools()
        found = ", ".join(f"{name}={'yes' if shutil.which(name) else 'no'}"
                          for name in names)
        log_event(f"vendor tools: {found}")

    def _log_memory_source(self) -> None:
        """Once per session: which per-process counters the helper settled on.

        ``local`` is the resident pair (Windows 10 1903+); ``committed`` means
        the old Dedicated/Shared counters, which Microsoft documents as
        over-reporting and which ``normalize_process_vram`` has to reconcile.
        """
        if self._memory_source_logged or self.helper is None:
            return
        source = getattr(self.helper, "proc_memory_source", None)
        if not source:
            return
        self._memory_source_logged = True
        log_event(f"per-process memory counters: {source}")

    def _row_error(self, text: str) -> None:
        """Log a per-process read failure once (the table retries twice a second)."""
        if text in self._row_errors:
            return
        self._row_errors.add(text)
        log_event(f"skipping a process row: {text}")

    # -- main loop ---------------------------------------------------------
    def run(self) -> None:
        # one sampler per vendor that ships one (NvidiaSmi/AmdSmi/IntelIgpu),
        # pulled from the registry so this loop never names a brand
        samplers = {key: cls(log=log_event)
                    for key, cls in modules.samplers().items()}
        host = SystemSampler()
        probe = None
        pcies = {}
        inventories = {}

        try:
            self.status.emit("Live")
            while not self._stop.is_set():
                if self._paused:
                    self._stop.wait(0.1)
                    continue

                started = time.perf_counter()
                now = time.monotonic()

                # the helper is the collector now: sensors, adapters, processes
                if (self.helper is None and not self._stop.is_set()
                        and helper_exe() is not None):
                    self.helper = SensorHost(self.interval)
                    self.helper.start()
                    self.status.emit("Starting the sensor helper…")

                self._adopt_adapters()
                self._log_vendor_tools()
                self._log_memory_source()
                if now - self._inventory_ts >= self.INVENTORY_INTERVAL or not inventories:
                    for key, sampler in samplers.items():
                        fresh = sampler.inventory()
                        if fresh:        # keep the last good list on a failed call
                            inventories[key] = fresh
                    self._inventory_ts = now
                    # re-map here, before this tick samples: popping the index
                    # for one tick used to flash the driver/source labels
                    for adapter in self.adapters:
                        vendor = adapter.get("vendor") or ""
                        sampler = samplers.get(vendor)
                        if sampler is not None:
                            adapter["smi_index"] = sampler.index_for(
                                adapter, inventories.get(vendor, []))

                helper_gpus = list(self.helper.gpus) if self.helper is not None else []
                proc_rows = getattr(self.helper, "proc_rows", {}) if self.helper else {}
                adapter_memory = getattr(self.helper, "adapter_memory", {}) if self.helper else {}
                taken = set()

                cards = []
                for adapter in self.adapters or [{"index": 0, "name": "GPU", "vendor": "",
                                                  "luid": "", "vram": 0, "pci": None}]:
                    helper_gpu = match_helper_gpu(adapter, helper_gpus, taken)
                    vendor = adapter.get("vendor") or ""
                    sampler = samplers.get(vendor)
                    smi_values = self._sampler_query(sampler, adapter, now)
                    tool = sampler.tool_name if sampler is not None else "vendor sensors"
                    pcie = self._ensure_pcie(pcies, sampler, adapter)
                    sensors = self._merge_sensors(smi_values, helper_gpu, tool)
                    luid = (adapter.get("luid") or "").lower()
                    snap = self._snap_for(adapter, proc_rows.get(luid, []) if luid else [],
                                          sensors, smi_values.get("driver"),
                                          adapter_memory.get(luid))
                    cards.append({
                        "index": adapter["index"],
                        "name": (helper_gpu.get("name") or smi_values.get("name")
                                 or adapter.get("name") or "GPU"),
                        "vendor": vendor,
                        "pci": adapter.get("pci"),
                        "sensors": sensors,
                        "pcie": dict(pcie.latest) if pcie is not None else {},
                        "snap": snap,
                        "error": None,
                    })

                target = self._llm_target(cards)
                if target is None:
                    if probe is not None:
                        probe.stop()
                        probe.wait(1200)
                        probe = None
                else:
                    urls, pid = target
                    if probe is None or probe.bases != urls or not probe.isRunning():
                        if probe is not None:
                            probe.stop()
                            probe.wait(1200)
                        probe = LlmProbe(urls, find_api_key(pid))
                        probe.start()

                self.data_ready.emit({
                    "when": time.time(),
                    "interval": self.interval,
                    "adapters": cards,
                    "system": host.sample(),
                    "llm_live": dict(probe.latest) if probe is not None else {},
                    "error": None,
                })
                elapsed = time.perf_counter() - started
                self._stop.wait(max(0.02, self.interval - elapsed))
        except Exception as exc:
            self.status.emit(f"Sampler stopped: {type(exc).__name__}: {exc}")
            log_event("sampler stopped:\n" + traceback.format_exc())
            try:
                traceback.print_exc()      # no console in the packaged build
            except Exception:
                pass
        finally:
            for pcie in pcies.values():
                pcie.stop()
                pcie.wait(1500)
            if probe is not None:
                probe.stop()
                probe.wait(1500)
            self.status.emit("Stopped")


class SensorCard(QFrame):
    """Compact readout: small caption, one big value, a muted sub-line."""

    def __init__(self, caption: str, accent: str = "#e6edf3", parent=None) -> None:
        super().__init__(parent)
        self._accent = accent
        self.setObjectName("SensorCard")
        self.setMinimumHeight(74)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(1)

        self.caption = QLabel(caption.upper())
        self.caption.setObjectName("CardCaption")
        self.value = QLabel("--")
        self.value.setObjectName("CardValue")
        self.value.setStyleSheet(f"color: {accent};")
        self.sub = QLabel("")
        self.sub.setObjectName("CardSub")

        lay.addWidget(self.caption)
        lay.addWidget(self.value)
        lay.addWidget(self.sub)

    def set(self, value: str, sub: str = "") -> None:
        if self.value.text() != value:
            self.value.setText(value)
        if self.sub.text() != sub:
            self.sub.setText(sub)

    def set_accent(self, colour: str) -> None:
        """Recolour the big value (brand tint); no-op when unchanged."""
        if colour == self._accent:
            return
        self._accent = colour
        self.value.setStyleSheet(f"color: {colour};")


def grid_columns(count: int, width: int, height: int, *, min_height: int = 104,
                 min_width: int = 250, max_columns: int = 4, spacing: int = 8,
                 target_aspect: float = 2.0) -> int:
    """How many chart columns fit in ``width`` x ``height`` without scrolling.

    Two constraints, in order:

    1. *Hard*: a grid row may never be shorter than ``min_height`` - Qt happily
       paints a child outside its cell, so an over-tall layout overlaps charts.
       That fixes the minimum column count.
    2. *Soft*: among the column counts that fit, prefer the one whose cells are
       closest to ``target_aspect`` (charts read best wide), and don't go below
       ``min_width`` per chart unless the height budget demands it.
    """
    if count <= 1:
        return 1
    width = max(width, min_width)
    height = max(height, min_height + spacing)

    def rows_for(columns: int) -> int:
        return -(-count // columns)

    def fits(columns: int) -> bool:
        rows = rows_for(columns)
        return (height - (rows - 1) * spacing) / rows >= min_height

    needed = 1
    while not fits(needed):
        needed += 1

    widest = max(1, width // min_width)
    limit = max(needed, min(max_columns, widest, count))
    best, best_score = limit, None
    for columns in range(needed, limit + 1):
        rows = rows_for(columns)
        cell_w = (width - (columns - 1) * spacing) / columns
        cell_h = (height - (rows - 1) * spacing) / rows
        score = abs(cell_w / cell_h - target_aspect)
        if best_score is None or score < best_score:
            best, best_score = columns, score
    return best


class AdaptiveGrid(QWidget):
    """Grid of charts that re-flows so nothing falls below the fold.

    Different cards broadcast a different number of values (a laptop iGPU may
    post three charts, a discrete card a dozen), so a fixed 2-column grid either
    wastes half the window or forces scrolling. The column count is derived from
    the height we actually have: short windows get more, narrower columns, tall
    windows get fewer, taller charts. Hidden charts are skipped entirely.
    """

    MIN_HEIGHT = 104     # smallest height a chart stays readable at
    MIN_WIDTH = 250      # preferred minimum width per chart
    MAX_COLUMNS = 4
    SPACING = 8

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(self.SPACING)
        self._items: list[QWidget] = []
        self._flow = (0, 0)

    def set_items(self, items: list[QWidget]) -> None:
        self._items = [item for item in items if item is not None]
        for item in self._items:
            item.setParent(self)
        self._flow = (0, 0)
        self.refresh()

    def visible_items(self) -> list:
        """Charts currently being shown (hidden ones are skipped by the layout)."""
        return [item for item in self._items if not item.isHidden()]

    def refresh(self) -> None:
        """Re-flow the visible charts (call after showing/hiding one)."""
        visible = self.visible_items()
        columns = self._columns_for(len(visible))
        flow = (columns, len(visible))
        if flow == self._flow:
            return
        self._flow = flow
        while self._grid.count():
            self._grid.takeAt(0)
        for index, item in enumerate(visible):
            self._grid.addWidget(item, index // columns, index % columns)
        rows = -(-len(visible) // columns) if visible else 0
        for column in range(self.MAX_COLUMNS):
            self._grid.setColumnStretch(column, 1 if column < columns else 0)
        for row in range(max(rows, self._grid.rowCount())):
            self._grid.setRowStretch(row, 1 if row < rows else 0)

    def _columns_for(self, count: int) -> int:
        return grid_columns(count, self.width(), self.height(),
                            min_height=self.MIN_HEIGHT,
                            min_width=self.MIN_WIDTH,
                            max_columns=self.MAX_COLUMNS,
                            spacing=self.SPACING)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.refresh()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # keep the surrounding scroll area from reserving room for the tallest
        # possible single-column arrangement - we always fit ourselves
        return QSize(self.MIN_WIDTH, self.MIN_HEIGHT)


class HistoryChart(QWidget):
    """Hand-painted rolling line/area chart - flat style, no extra deps.

    Holds one or more series: a single series shows its current value in the
    header, several series share a colour-coded legend there instead.
    """

    WINDOW_SAMPLES = 180

    def __init__(self, title: str, color: str, suffix: str = "%",
                 fixed_max: float | None = None, decimals: int = 0,
                 parent=None, first_series: str | None = None,
                 min_top: float | None = None) -> None:
        super().__init__(parent)
        self.title = title
        self.suffix = suffix
        self.fixed_max = fixed_max
        self.min_top = min_top
        self.decimals = decimals
        self.interval = 1.0
        self._hover = None
        self.warning = ""          # drawn inside the plot, red, when set
        self.series: dict = {}
        self.colors: dict = {}
        self.add_series(first_series or title, color)
        self.setMinimumHeight(AdaptiveGrid.MIN_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setToolTip("Hover to read the value at any point in the last few minutes")

    # -- series ------------------------------------------------------------
    def add_series(self, name: str, color: str) -> None:
        self.series[name] = collections.deque(maxlen=self.WINDOW_SAMPLES)
        self.colors[name] = QColor(color)

    @property
    def values(self):
        """First series — kept for existing call sites."""
        return next(iter(self.series.values()))

    @property
    def count(self) -> int:
        return len(next(iter(self.series.values())))

    @property
    def live_series(self) -> list:
        return [name for name, data in self.series.items()
                if any(value == value for value in data)]

    def _last_valid(self, name: str):
        for value in reversed(self.series[name]):
            if value == value:
                return value
        return None

    def _top(self, live) -> float:
        if self.fixed_max:
            return float(self.fixed_max)
        peak = 0.0
        for name in live:
            numbers = [value for value in self.series[name] if value == value]
            if numbers:
                peak = max(peak, max(numbers))
        if self.min_top and peak <= self.min_top:
            return float(self.min_top)   # a percentage axis stays 0-100 if it fits
        top = max(peak * 1.2, self.min_top or 1.0)
        magnitude = 10 ** (len(str(int(top))) - 1)
        return float(int(top / magnitude + 0.999) * magnitude)

    def push(self, value) -> None:
        self.push_values({next(iter(self.series)): value})

    def push_values(self, mapping: dict) -> None:
        """Append one sample per series; a missing value leaves a gap (NaN)."""
        touched = False
        for name, data in self.series.items():
            value = mapping.get(name)
            if value is None:
                data.append(float("nan"))
            else:
                data.append(float(value))
                touched = True
        if touched:
            self.update()

    def set_warning(self, text: str) -> None:
        """A red chip inside the plot, used for the VRAM spill alarm.

        Solid while the condition lasts; an empty string clears it.
        """
        if text != self.warning:
            self.warning = text
            self.update()

    def set_series(self, spec) -> None:
        """Re-shape the chart: [(name, colour), ...]; matching deques survive."""
        keep = {}
        for name, color in spec:
            keep[name] = self.series.get(name, collections.deque(maxlen=self.WINDOW_SAMPLES))
            self.colors[name] = QColor(color)
        self.series = keep
        self._hover = None
        self.update()

    def clear(self) -> None:
        for data in self.series.values():
            data.clear()
        self._hover = None
        self.update()

    # -- hover -------------------------------------------------------------
    def _metrics(self, size: int, bold: bool = False):
        """Cached QFontMetrics - the header is measured on every paint."""
        cache = getattr(self, "_fm_cache", None)
        if cache is None:
            cache = self._fm_cache = {}
        key = (size, bold)
        if key not in cache:
            font = QFont("Segoe UI", size)
            if bold:
                font.setWeight(QFont.Weight.Bold)
            cache[key] = QFontMetrics(font)
        return cache[key]

    def _legend_text(self, name: str) -> str:
        last = self._last_valid(name)
        return f"{name} {'--' if last is None else self._format(last)}"

    def _legend_value(self, name: str) -> str:
        last = self._last_valid(name)
        return "--" if last is None else self._format(last)

    def _header_plan(self) -> tuple[bool, list]:
        """Work out how the value legend fits: one line, two lines, or values only.

        The adaptive grid can put four charts side by side, and a card that
        reports hot spot / memory junction / three engine loads leaves four
        coloured values per chart. Narrow charts therefore have to give up the
        series names before anything is painted over the title.
        """
        live = self.live_series
        if len(live) < 2:
            return False, []
        metrics = self._metrics(8)
        room = self.width() - 24
        title = self._metrics(9).horizontalAdvance(self.title)
        for labels in ([self._legend_text(name) for name in live],
                       [self._legend_value(name) for name in live]):
            width = sum(metrics.horizontalAdvance(label) + 14 for label in labels)
            if width + title + 16 <= room:
                return False, labels
            if width <= room:
                return True, labels
        return True, [self._legend_value(name) for name in live]

    def _header_two_lines(self) -> bool:
        return self._header_plan()[0]

    def _plot_rect(self):
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        header = 32 + (14 if self._header_two_lines() else 0)
        plot = QRectF(outer.left() + 40, outer.top() + header,
                      outer.width() - 52, outer.height() - header - 14)
        if plot.width() < 10 or plot.height() < 10:
            return None
        return plot

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        plot = self._plot_rect()
        count = self.count
        if plot is None or count < 2:
            return
        step = plot.width() / (count - 1)
        index = int(round((event.position().x() - plot.left()) / step))
        index = max(0, min(count - 1, index))
        if index != self._hover:
            self._hover = index
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover is not None:
            self._hover = None
            self.update()

    # -- painting ----------------------------------------------------------
    def _format(self, value) -> str:
        return f"{value:.{self.decimals}f}{self.suffix}"

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor("#2a2d35"), 1))
        p.setBrush(QColor("#16171b"))
        p.drawRoundedRect(outer, 9, 9)

        live = self.live_series
        used = self._paint_header(p, outer, live)

        # title last, clipped to whatever the value/legend left on line one
        p.setPen(QColor("#98a2b3"))
        p.setFont(QFont("Segoe UI", 9))
        room = outer.width() - 24 - used - 6
        if room > 20:
            text = p.fontMetrics().elidedText(self.title, Qt.TextElideMode.ElideRight,
                                              int(room))
            p.drawText(QRectF(outer.left() + 12, outer.top() + 7, room, 16),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)

        plot = self._plot_rect()
        if plot is None:
            return

        top = self._top(live)

        if self.warning:
            p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
            width = p.fontMetrics().horizontalAdvance(self.warning) + 14
            chip = QRectF(plot.right() - width, plot.top() + 3, width, 17)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(120, 22, 30, 235))
            p.drawRoundedRect(chip, 4, 4)
            p.setPen(QColor("#ffd7dc"))
            p.drawText(chip, Qt.AlignmentFlag.AlignCenter, self.warning)

        p.setFont(QFont("Segoe UI", 8))
        for frac in (0.0, 0.5, 1.0):
            y = plot.bottom() - frac * plot.height()
            p.setPen(QPen(QColor("#23262d"), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(QColor("#6b7280"))
            label = (f"{top * frac:.{self.decimals}f}" if self.decimals
                     else (f"{top * frac:.0f}" if top >= 10 else f"{top * frac:.1f}"))
            p.drawText(QRectF(outer.left() + 2, y - 7, 34, 14),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)

        count = self.count
        if not live or count < 2:
            p.setPen(QColor("#5b6270"))
            p.setFont(QFont("Segoe UI", 9))
            p.drawText(plot, Qt.AlignmentFlag.AlignCenter, "waiting for samples…")
            return

        step = plot.width() / max(1, count - 1)
        plotted = {}
        drawn: list[list] = []
        for name in live:
            points = []
            for index, value in enumerate(self.series[name]):
                if value != value:
                    points.append(None)
                else:
                    points.append((plot.left() + index * step,
                                   plot.bottom() - min(1.0, value / top) * plot.height()))
            ys = [None if point is None else point[1] for point in points]
            # Two series at the same value drew one exactly on top of the other,
            # and the later one won - a GPU temperature equal to the memory
            # temperature vanished under it. Nudge each later series down where
            # it lands on a line already drawn; the header keeps the real figure.
            ys = self._separate(ys, drawn)
            drawn.append(ys)
            points = [None if y is None else (point[0], y)
                      for point, y in zip(points, ys)]
            plotted[name] = (points, self._runs(points))

        # Every chart is filled, not only the single-line ones. With several
        # series the gradient is lighter, and all the fills are painted before
        # any line so one series' area cannot hide another series' line.
        alpha = 70 if len(live) == 1 else 34
        for name in live:
            runs = plotted[name][1]
            if runs:
                self._paint_area(p, max(runs, key=len), plot, self.colors[name], alpha)

        for name in live:
            color = self.colors[name]
            points, runs = plotted[name]
            for run in runs:
                if len(run) < 2:
                    continue
                path = QPainterPath()
                path.moveTo(*run[0])
                for point in run[1:]:
                    path.lineTo(*point)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(color, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPath(path)
            newest = next((point for point in reversed(points) if point is not None), None)
            if newest is not None:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(color)
                p.drawEllipse(QRectF(newest[0] - 2.6, newest[1] - 2.6, 5.2, 5.2))

        self._paint_hover(p, plot, live, count, step, top)

    @staticmethod
    def _separate(ys, drawn, gap: float = 2.2, shift: float = 2.0):
        """Move a series down where it would land on one already drawn.

        Only the drawn y moves, by a pixel or two, and only where the lines
        collide - the values are untouched and the header legend shows them
        exactly. Without it, coincident series (GPU and Memory temperatures are
        routinely identical) painted straight over each other and the earlier
        line disappeared.
        """
        if not drawn or not ys:
            return list(ys)
        out = []
        for index, y in enumerate(ys):
            if y is not None:
                offset = 0.0
                for series in drawn:
                    prev = series[index] if index < len(series) else None
                    if prev is not None and abs(y - prev) < gap:
                        offset += shift
                y += offset
            out.append(y)
        return out

    @staticmethod
    def _runs(points):
        """Split a point list (None = gap) into continuous runs."""
        runs, current = [], []
        for point in points:
            if point is None:
                if current:
                    runs.append(current)
                current = []
            else:
                current.append(point)
        if current:
            runs.append(current)
        return runs

    def _paint_area(self, p, valid, plot, color, alpha: int = 70) -> None:
        area = QPainterPath()
        area.moveTo(valid[0][0], plot.bottom())
        for x, y in valid:
            area.lineTo(x, y)
        area.lineTo(valid[-1][0], plot.bottom())
        area.closeSubpath()
        grad = QLinearGradient(0, plot.top(), 0, plot.bottom())
        fill = QColor(color)
        fill.setAlpha(alpha)
        grad.setColorAt(0.0, fill)
        fill.setAlpha(max(4, alpha // 10))
        grad.setColorAt(1.0, fill)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(grad))
        p.drawPath(area)

    def _paint_header(self, p, outer, live) -> float:
        """Paint the current value / legend; return the line-one width used."""
        if not live:
            return 0.0
        if len(live) == 1:
            name = live[0]
            last = self._last_valid(name)
            text = "--" if last is None else self._format(last)
            p.setPen(self.colors[name])
            p.setFont(QFont("Segoe UI", 11, QFont.Weight.Bold))
            p.drawText(QRectF(outer.left() + 12, outer.top() + 7, outer.width() - 24, 16),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
            return p.fontMetrics().horizontalAdvance(text) + 12
        p.setFont(QFont("Segoe UI", 8))
        two_lines, labels = self._header_plan()
        if two_lines:
            rect = QRectF(outer.left() + 12, outer.top() + 21, outer.width() - 24, 14)
        else:
            rect = QRectF(outer.left() + 12, outer.top() + 7, outer.width() - 24, 16)
        right = rect.right()
        for name, label in zip(reversed(live), reversed(labels)):
            width = p.fontMetrics().horizontalAdvance(label) + 14
            p.setPen(self.colors[name])
            p.drawText(QRectF(right - width, rect.top(), width, rect.height()),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)
            right -= width
        return 0.0 if two_lines else rect.right() - right + 6

    def _paint_hover(self, p, plot, live, count, step, top) -> None:
        if self._hover is None or not (0 <= self._hover < count):
            return
        hx = plot.left() + self._hover * step
        p.setPen(QPen(QColor("#55607a"), 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(hx, plot.top()), QPointF(hx, plot.bottom()))

        parts = []
        for name in live:
            value = self.series[name][self._hover]
            if value != value:
                continue
            y = plot.bottom() - min(1.0, value / top) * plot.height()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self.colors[name])
            p.drawEllipse(QRectF(hx - 3, y - 3, 6, 6))
            parts.append(self._format(value) if len(live) == 1
                         else f"{name} {self._format(value)}")
        if not parts:
            return

        ago = (count - 1 - self._hover) * self.interval
        text = "   ·   ".join(parts + [f"{ago:.0f}s ago"])
        p.setFont(QFont("Segoe UI", 8))
        width = p.fontMetrics().horizontalAdvance(text) + 14
        left = min(max(plot.left(), hx - width / 2.0), plot.right() - width)
        pill = QRectF(left, plot.top() + 2, width, 18)
        p.setBrush(QColor(18, 20, 24, 235))
        p.setPen(QPen(QColor("#3a3f4b"), 1))
        p.drawRoundedRect(pill, 4, 4)
        p.setPen(QColor("#e5e7eb"))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)


class MemoryMap(QWidget):
    """Two disk-usage bars: the card, and the machine's RAM.

    Row one is the card at its own capacity - the model (blue), Vision (green),
    the speculative draft model (magenta), the KV cache (red), free. Row two is
    system RAM at *its* capacity - the
    same entities when they spill, plus other apps and free. The colour follows
    the entity across both rows; the row, not the colour, says it spilled. Each
    row is scaled to its own total, so the gutter carries the capacity and the
    fill percentage.

    A tiles dict may instead carry ``vram_slices`` (see `owner_map_tiles`): the
    whole card broken up by owning process, which is what the VRAM tab draws
    when no model is loaded. Those slices name themselves in the bar and in the
    legend.
    """

    OTHER = "#59637a"

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.tiles: dict | None = None
        self.caption = ""
        self.layers = 0
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_map(self, tiles: dict | None, caption: str = "", layers: int = 0) -> None:
        signature = (caption, int(layers),
                     None if tiles is None else
                     tuple(sorted((key,
                                   round(value, 3) if isinstance(value, (int, float))
                                   else str(value))
                                  for key, value in tiles.items())))
        if signature == getattr(self, "_map_sig", None):
            return
        self._map_sig = signature
        self.tiles = tiles
        self.caption = caption
        self.layers = int(layers)
        self.update()

    def _row(self, p, rect: QRectF, segments, total: float) -> None:
        path = QPainterPath()
        path.addRoundedRect(rect, 5, 5)
        p.save()
        p.setClipPath(path)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#22252c"))
        p.drawRect(rect)
        if total > 0:
            scale = rect.width() / total
            x = rect.left()
            previous = None
            for width, colour, text, dark_text in segments:
                if width <= 0:
                    continue
                # A tiny but real spill must not vanish into the border.
                w = max(width * scale, 2.0)
                if previous == colour and x > rect.left():
                    # two adjacent slices of one hue (the per-process palette
                    # wraps past six owners) need a seam, or they read as one
                    p.setBrush(QColor("#22252c"))
                    p.drawRect(QRectF(x, rect.top(), 1.0, rect.height()))
                p.setBrush(QColor(colour))
                p.drawRect(QRectF(x, rect.top(), w, rect.height()))
                previous = colour
                if text:
                    p.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
                    if w >= p.fontMetrics().horizontalAdvance(text) + 10:
                        p.setPen(QColor("#10131a" if dark_text else "#e2e8f0"))
                        p.drawText(QRectF(x, rect.top(), w, rect.height()),
                                   Qt.AlignmentFlag.AlignCenter, text)
                x += w
        p.restore()
        p.setPen(QPen(QColor("#363c48"), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor("#2a2d35"), 1))
        p.setBrush(QColor("#16171b"))
        p.drawRoundedRect(outer, 9, 9)

        p.setPen(QColor("#98a2b3"))
        p.setFont(QFont("Segoe UI", 9))
        p.drawText(QRectF(outer.left() + 12, outer.top() + 7, 200, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "Memory map")

        tiles = self.tiles
        if not tiles or tiles.get("content", 0) <= 0:
            p.setPen(QColor("#5b6270"))
            p.setFont(QFont("Segoe UI", 9))
            p.drawText(QRectF(outer.left() + 12, outer.top() + 38, outer.width() - 24, 24),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       "waiting for processes on this GPU…")
            return

        kv_is_cache = tiles.get("spill_label") == "KV cache"
        kv_text = tiles.get("spill_legend") or tiles.get("spill_label", "KV")
        # Red is the KV cache's colour everywhere; the whole-adapter map's
        # "shared" block is host-visible memory, not the cache, so it wears the
        # amber SEG_CPU. The spill *alarm* is the caption and the MEMORY card,
        # not this slice's hue.
        kv_colour = SEG_KV if kv_is_cache else SEG_CPU
        # The VRAM remainder is one of two things: the subject process's own
        # runtime (single-process map) or other applications (whole-adapter
        # map). They share the grey slot only in the latter case.
        runtime_other = tiles.get("other_kind") == "runtime"
        other_text = "Runtime buffer" if runtime_other else "Other apps"
        other_colour = SEG_ACTIVATION if runtime_other else self.OTHER
        vram_slices = tiles.get("vram_slices") or []
        if vram_slices:
            # one entry per owner, so every hue in the bar is named even when
            # its in-bar label is too wide for the slice
            entries = [(s.get("name") or s.get("label", "process"),
                        s.get("colour", SEG_WEIGHTS)) for s in vram_slices]
        else:
            entries = [(tiles.get("main_legend", "Model"), SEG_WEIGHTS)]
        if tiles.get("vision_vram", 0) > 0 or tiles.get("ram_vision", 0) > 0:
            entries.append((tiles.get("vision_legend", "Vision engine"),
                            SEG_VISION))
        if tiles.get("draft_vram", 0) > 0 or tiles.get("ram_draft", 0) > 0:
            entries.append((tiles.get("draft_legend", "Draft model"), SEG_DRAFT))
        if tiles.get("kv_vram", 0) > 0 or tiles.get("ram_kv", 0) > 0:
            entries.append((kv_text, kv_colour))
        if tiles.get("ram_runtime", 0) > 0 or tiles.get("vram_runtime", 0) > 0:
            entries.append(("Runtime buffer", SEG_ACTIVATION))
        labels = set()
        if tiles.get("vram_other", 0) > 0:
            entries.append((other_text, other_colour))
            labels.add(other_text)
        if tiles.get("ram_other", 0) > 0 and "Other apps" not in labels:
            entries.append(("Other apps", self.OTHER))
        legend_x = outer.left() + 12 + p.fontMetrics().horizontalAdvance("Memory map") + 16
        p.setFont(QFont("Segoe UI", 8))
        for text, colour in entries:
            width = p.fontMetrics().horizontalAdvance(text)
            if legend_x + width > outer.right() - 16:
                break
            p.setPen(QColor(colour))
            p.drawText(QRectF(legend_x, outer.top() + 8, width + 4, 14),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            legend_x += width + 16

        gutter = outer.left() + 12
        x0 = outer.left() + 106
        x1 = outer.right() - 14
        row_h = 26.0
        row1 = outer.top() + 42.0
        row2 = row1 + row_h + 18.0
        if x1 - x0 < 60:
            return

        boundary = tiles.get("boundary")
        weights = tiles["weights_vram"]
        kv = tiles["kv_vram"]
        vram_used = tiles.get("vram_used") or (weights + kv)
        vram_total = boundary if boundary else vram_used
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.setPen(QColor("#c9d6e2"))
        p.drawText(QRectF(gutter, row1 - 1, 92, 12),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "VRAM")
        p.setFont(QFont("Segoe UI", 7))
        p.setPen(QColor("#6b7280"))
        share = f"{vram_used / vram_total * 100:.0f}% used" if vram_total else ""
        p.drawText(QRectF(gutter, row1 + 11, 92, 11),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"{gb(vram_total)} - {share}" if share else gb(vram_total))
        main_label = tiles.get("main_label", "model")
        text_vram = tiles.get("text_vram", weights)
        vision_vram = tiles.get("vision_vram", 0.0)
        vram_segments = []
        if vram_slices:
            # the whole-card map: one named block per owner, in measured order
            vram_segments = [(s["bytes"], s["colour"], s.get("label", ""), True)
                             for s in vram_slices]
        else:
            if text_vram > 0:
                vram_segments.append((text_vram, SEG_WEIGHTS,
                                      f"{main_label} {gb(text_vram)}", True))
            if vision_vram > 0:
                vram_segments.append((vision_vram, SEG_VISION,
                                      f"Vision {gb(vision_vram)}", True))
            draft_vram = tiles.get("draft_vram", 0.0)
            if draft_vram > 0:
                vram_segments.append((draft_vram, SEG_DRAFT,
                                      tiles.get("draft_label", "Draft model"), True))
            runtime_vram = tiles.get("vram_runtime", 0)
            if runtime_vram > 0:
                vram_segments.append((runtime_vram, SEG_ACTIVATION,
                                      f"Runtime buffer {gb(runtime_vram)}", True))
        # The KV-in-use total is a fact (from /slots); where it lives - VRAM vs
        # RAM - is derived, so the slice carries an estimate marker.
        vram_segments += [
            (kv, SEG_KV, f"\u2248 KV cache {gb(kv)}", True),
            (tiles.get("vram_other", 0), other_colour,
             f"{other_text} {gb(tiles.get('vram_other', 0))}", runtime_other),
            (tiles["free_vram"], "#22252c", f"free {gb(tiles['free_vram'])}", False),
        ]
        self._row(p, QRectF(x0, row1, x1 - x0, row_h), vram_segments, vram_total)

        used = tiles.get("ram_used") or 0.0
        ram_total = tiles.get("ram_total") or (tiles["ram_kv"] + tiles["ram_weights"]
                                               + tiles["ram_other"])
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.setPen(QColor("#c9d6e2"))
        p.drawText(QRectF(gutter, row2 - 1, 92, 12),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "SYSTEM RAM")
        p.setFont(QFont("Segoe UI", 7))
        p.setPen(QColor("#6b7280"))
        share = f"{used / ram_total * 100:.0f}% used" if ram_total else ""
        p.drawText(QRectF(gutter, row2 + 11, 92, 11),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"{gb(ram_total)} - {share}" if share else gb(ram_total))
        ram_vision = tiles.get("ram_vision", 0.0)
        ram_text = tiles.get("ram_text", tiles["ram_weights"])
        ram_segments = [
            (tiles["ram_kv"], kv_colour, f"\u2248 {kv_text} {gb(tiles['ram_kv'])}", True),
        ]
        if ram_vision > 0:
            ram_segments.append((ram_vision, SEG_VISION,
                                 f"Vision {gb(ram_vision)}", True))
        ram_draft = tiles.get("ram_draft", 0.0)
        if ram_draft > 0:
            ram_segments.append((ram_draft, SEG_DRAFT,
                                 tiles.get("draft_label", "Draft model"), True))
        if ram_text > 0:
            ram_segments.append((ram_text, SEG_WEIGHTS,
                                 f"{main_label} {gb(ram_text)}", True))
        ram_runtime = tiles.get("ram_runtime", 0)
        if ram_runtime > 0:
            # host-backed bytes the plan cannot explain: the process's own
            # staging heaps and command buffers, not the model and not the cache
            ram_segments.append((ram_runtime, SEG_ACTIVATION,
                                 f"Runtime buffer {gb(ram_runtime)}", True))
        ram_segments += [
            (tiles["ram_other"], self.OTHER, f"Other apps {gb(tiles['ram_other'])}", False),
            (tiles["ram_free"], "#22252c", f"free {gb(tiles['ram_free'])}", False),
        ]
        self._row(p, QRectF(x0, row2, x1 - x0, row_h), ram_segments, ram_total)

        if self.caption:
            p.setPen(QColor("#6e7686"))
            p.setFont(QFont("Segoe UI", 8))
            room = outer.width() - 24
            text = p.fontMetrics().elidedText(self.caption, Qt.TextElideMode.ElideRight,
                                              int(room))
            p.drawText(QRectF(outer.left() + 12, outer.bottom() - 20, room, 16),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)


class PCIeChart(QWidget):
    """PCIe bus traffic: RX and TX in MB/s, scaled to the session peak."""

    RX = "#38bdf8"
    TX = "#fb923c"

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.values_rx: collections.deque = collections.deque(maxlen=180)
        self.values_tx: collections.deque = collections.deque(maxlen=180)
        self.message = "waiting for nvidia-smi dmon…"
        self.interval = 1.0
        self._hover = None
        self.setMinimumHeight(AdaptiveGrid.MIN_HEIGHT)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setToolTip("Hover to read PCIe RX/TX at any moment")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def _plot_rect(self):
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        plot = QRectF(outer.left() + 46, outer.top() + 32,
                      outer.width() - 58, outer.height() - 46)
        if plot.height() < 8:
            return None
        return plot

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        plot = self._plot_rect()
        count = max(len(self.values_rx), len(self.values_tx))
        if plot is None or count < 2:
            return
        step = plot.width() / (count - 1)
        index = int(round((event.position().x() - plot.left()) / step))
        index = max(0, min(count - 1, index))
        if index != self._hover:
            self._hover = index
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover is not None:
            self._hover = None
            self.update()

    def push(self, tx_mbps, rx_mbps) -> None:
        if rx_mbps is not None:
            self.values_rx.append(float(rx_mbps))
        if tx_mbps is not None:
            self.values_tx.append(float(tx_mbps))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)

        p.setPen(QPen(QColor("#2a2d35"), 1))
        p.setBrush(QColor("#16171b"))
        p.drawRoundedRect(outer, 9, 9)

        last_rx = self.values_rx[-1] if self.values_rx else None
        last_tx = self.values_tx[-1] if self.values_tx else None
        values = f"TX {mbps(last_tx)}     RX {mbps(last_rx)}"
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        room = outer.width() - 24 - p.fontMetrics().horizontalAdvance(values) - 10
        if room > 24:
            p.setPen(QColor("#98a2b3"))
            p.setFont(QFont("Segoe UI", 9))
            title = p.fontMetrics().elidedText("PCIe traffic", Qt.TextElideMode.ElideRight,
                                               int(room))
            p.drawText(QRectF(outer.left() + 12, outer.top() + 7, room, 16),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.setPen(QColor(self.TX))
        p.drawText(QRectF(outer.left(), outer.top() + 7, outer.width() - 12, 16),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, values)

        if not self.values_rx and not self.values_tx:
            p.setPen(QColor("#5b6270"))
            p.setFont(QFont("Segoe UI", 9))
            p.drawText(outer, Qt.AlignmentFlag.AlignCenter, self.message)
            return

        plot = self._plot_rect()
        if plot is None:
            return

        peak = max(list(self.values_rx) + list(self.values_tx) + [1.0])
        top = peak * 1.15

        p.setFont(QFont("Segoe UI", 8))
        for frac in (0.0, 0.5, 1.0):
            y = plot.bottom() - frac * plot.height()
            p.setPen(QPen(QColor("#23262d"), 1, Qt.PenStyle.DashLine))
            p.drawLine(QRectF(plot.left(), y, plot.width(), 0).topLeft(),
                       QRectF(plot.left(), y, plot.width(), 0).topRight())
            p.setPen(QColor("#6b7280"))
            label = f"{top * frac:.1f}" if top < 10 else f"{top * frac:.0f}"
            p.drawText(QRectF(outer.left() + 2, y - 7, 40, 14),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)

        for series, color in ((self.values_rx, self.RX), (self.values_tx, self.TX)):
            if len(series) < 1:
                continue
            step = plot.width() / max(1, len(series) - 1)
            points = [(plot.left() + i * step,
                       plot.bottom() - min(1.0, value / top) * plot.height())
                      for i, value in enumerate(series)]
            area = QPainterPath()
            area.moveTo(points[0][0], plot.bottom())
            for x, y in points:
                area.lineTo(x, y)
            area.lineTo(points[-1][0], plot.bottom())
            area.closeSubpath()
            fill = QColor(color)
            fill.setAlpha(40)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fill)
            p.drawPath(area)
            line = QPainterPath()
            line.moveTo(*points[0])
            for point in points[1:]:
                line.lineTo(*point)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(color), 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(line)

        p.setPen(QColor("#6b7280"))
        p.setFont(QFont("Segoe UI", 8))
        p.drawText(QRectF(plot.right() - 60, plot.bottom() - 14, 60, 12),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "MB/s")

        if self._hover is not None:
            count = max(len(self.values_rx), len(self.values_tx))
            if 0 <= self._hover < count:
                step = plot.width() / max(1, count - 1)
                hx = plot.left() + self._hover * step
                p.setPen(QPen(QColor("#55607a"), 1, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(hx, plot.top()), QPointF(hx, plot.bottom()))
                rx = self.values_rx[self._hover] if self._hover < len(self.values_rx) else None
                tx = self.values_tx[self._hover] if self._hover < len(self.values_tx) else None
                ago = (count - 1 - self._hover) * self.interval
                text = f"RX {mbps(rx)}   TX {mbps(tx)}   ·   {ago:.0f}s ago"
                p.setFont(QFont("Segoe UI", 8))
                width = p.fontMetrics().horizontalAdvance(text) + 14
                left = min(max(plot.left(), hx - width / 2.0), plot.right() - width)
                pill = QRectF(left, plot.top() + 2, width, 18)
                p.setBrush(QColor(18, 20, 24, 235))
                p.setPen(QPen(QColor("#3a3f4b"), 1))
                p.drawRoundedRect(pill, 4, 4)
                p.setPen(QColor("#e5e7eb"))
                p.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)


APP_QSS = """

QMainWindow, QWidget#Root { background: #101114; }
QLabel { color: #d7dce5; background: transparent; }

QFrame#Header {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                stop:0 #1a1c22, stop:1 #15171c);
    border: 1px solid #2a2d35;
    border-radius: 12px;
}
QLabel#GpuName { font-size: 22px; font-weight: 700; color: #f4f7fb; }
QLabel#HeaderMeta { color: #8b93a3; font-size: 11px; }
QLabel#Badge {
    background: #17321f; color: #6ee7a0; border: 1px solid #23543a;
    border-radius: 9px; padding: 2px 9px; font-size: 10px; font-weight: 700;
}

QFrame#SensorCard {
    background: #16171b; border: 1px solid #2a2d35; border-radius: 10px;
}
QLabel#CardCaption { color: #7d8697; font-size: 9px; font-weight: 700; letter-spacing: 1px; }
QLabel#CardValue { font-size: 21px; font-weight: 700; }
QLabel#CardSub { color: #6e7686; font-size: 10px; }

QTabWidget::pane { border: 1px solid #2a2d35; border-radius: 10px; background: #131418; top: -1px; }
QTabBar::tab {
    background: #15171c; color: #98a2b3; padding: 9px 22px; margin-right: 3px;
    border: 1px solid #2a2d35; border-bottom: none;
    border-top-left-radius: 8px; border-top-right-radius: 8px;
    font-size: 12px; font-weight: 600;
}
QTabBar::tab:selected {
    color: #ffffff; background: #1f2530;
    border-color: #3d5a7a; border-top: 2px solid #5b9bd5;
}
QTabBar::tab:hover:!selected { color: #e2e8f0; background: #1b1e25; }

QTableWidget {
    background: #131418; alternate-background-color: #171a1f;
    border: none; gridline-color: transparent; color: #d7dce5;
    selection-background-color: #24303f; selection-color: #ffffff;
    font-size: 11px;
}
QHeaderView::section {
    background: #1a1c22; color: #8b93a3; border: none;
    border-bottom: 1px solid #2a2d35; padding: 6px 8px;
    font-size: 10px; font-weight: 700;
}
QTableWidget::item { padding: 2px 8px; }

QPushButton {
    background: #23262e; color: #d7dce5; border: 1px solid #333744;
    border-radius: 7px; padding: 5px 12px; font-size: 11px; font-weight: 600;
}
QPushButton:hover { background: #2b2f39; border-color: #3f4552; }
QPushButton:checked { background: #2b3a2f; border-color: #3d6b4b; color: #86efac; }

QComboBox {
    background: #23262e; color: #d7dce5; border: 1px solid #333744;
    border-radius: 7px; padding: 4px 8px; font-size: 11px;
}
QComboBox QAbstractItemView {
    background: #1a1c22; color: #d7dce5; selection-background-color: #24303f;
    border: 1px solid #333744;
}

QStatusBar { background: #0d0e11; color: #7d8697; font-size: 10px; }
QStatusBar::item { border: none; }

QScrollArea { background: transparent; border: none; }

QScrollBar:vertical { background: #131418; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #333744; border-radius: 5px; min-height: 24px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar:horizontal { background: #131418; height: 10px; }
QScrollBar::handle:horizontal { background: #333744; border-radius: 5px; }

QGroupBox { font-size: 11px; font-weight: 600; color: #98a2b3; padding-top: 8px; margin-top: 8px;
            border-bottom: 1px solid #2a2d35; }
"""


class MainWindow(QMainWindow):
    def __init__(self, view=None, interval: float | None = None,
                 quiet: bool = False) -> None:
        if not acquire_single_instance():
            if not quiet:
                QMessageBox.information(
                    None, APP_NAME,
                    "GPU-Observe is already running. Close the existing window "
                    "before opening another one.")
            raise SingleInstanceError()
        super().__init__()
        self.view = view                 # None = every GPU combined
        # Until the first real adapter list arrives, view=None only means "not
        # chosen yet": default_view() then picks the discrete card (see on_data).
        self._view_chosen = view is not None
        # --interval wins; otherwise restore whatever the user last picked
        chosen = (interval if interval is not None
                  else (load_saved_interval() or DEFAULT_INTERVAL))
        self.interval = max(0.1, float(chosen))
        self.adapters = list_adapters()
        self.groups: list = []
        self._gpu_sig = None
        self._series_sig = None
        self._mem_spill = False
        self._view_snap: dict = {}
        self._view_sensors: dict = {}
        self.last_payload: dict = {}
        self._llm_procs: list[dict] = []
        self._llm_pin_pid = None
        # one map computation per payload, projected onto both tabs
        self._vram_map_tiles: dict | None = None
        self._vram_map_caption = ""
        self._ever_processes = False
        self._llm_map_tiles: dict | None = None
        self._llm_map_caption = ""
        # the summed resident block of the top LLM server across every adapter
        self._llm_resident_total = 0.0

        self.setWindowTitle("GPU Observe")
        self._place_window()
        self.setStyleSheet(APP_QSS)

        self.headless = False
        self._build_ui()
        self._start_worker(self.interval)
        # one quiet check a few seconds in; --shot runs are marked headless, and
        # GPU_OBSERVE_NO_UPDATE=1 keeps a smoke test from ever updating itself.
        if getattr(sys, "frozen", False) and not os.environ.get("GPU_OBSERVE_NO_UPDATE"):
            QTimer.singleShot(5000, self._check_updates)

    def _place_window(self) -> None:
        """Open at a sensible size on *this* screen, or where it was left.

        A saved geometry wins while it still fits the desktop it is opening on -
        a window resized on a 4K display must not open taller than a laptop's
        available area, which is why a restore that does not fit is discarded
        rather than clamped (a clamped restore would keep a silly position).
        Otherwise `window_size()` gives 86% of the available desktop, capped at
        1500x980 and centred. The old default was 94% up to 1640x1080, i.e. a
        wall of panels that looked like it had taken the screen.
        """
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(1400, 920)
            self.setMinimumSize(*WINDOW_FLOOR)
            return
        avail = screen.availableGeometry()
        self.setMinimumSize(min(WINDOW_FLOOR[0], avail.width()),
                            min(WINDOW_FLOOR[1], avail.height()))

        saved = load_window_geometry()
        if saved is not None and self.restoreGeometry(saved):
            frame = self.frameGeometry()
            fits = (self.width() >= self.minimumWidth()
                    and self.height() >= self.minimumHeight()
                    and frame.width() <= avail.width()
                    and frame.height() <= avail.height()
                    and avail.intersects(frame))
            if fits:
                return
        width, height = window_size(avail.width(), avail.height())
        self.resize(width, height)
        frame = self.frameGeometry()
        frame.moveCenter(avail.center())
        self.move(frame.topLeft())

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QWidget(objectName="Root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 12, 14, 6)
        outer.setSpacing(10)

        outer.addWidget(self._build_header())
        self.card_strip = QWidget()
        strip = QHBoxLayout(self.card_strip)
        strip.setContentsMargins(0, 0, 0, 0)
        strip.addLayout(self._build_cards())
        outer.addWidget(self.card_strip)

        self.tabs = QTabWidget()
        self.info_page = self._build_info_tab()
        self.processes_page = self._build_processes_tab()
        self.model_page = self._build_model_tab()
        self.vram_page = self._build_vram_insights_tab()
        self.llm_page = self._build_llm_insights_tab()
        self.tabs.addTab(self.info_page, "Info")
        self.tabs.addTab(self.vram_page, "VRAM Insights")
        self.tabs.addTab(self.llm_page, "LLM Insights")

        tips = (
            "Every value this GPU broadcasts, one chart each — hover for exact numbers",
            "Where the VRAM went: the memory map, the loaded model, every process",
            "Inside the model server — KV pool, throughput, per-layer memory",
        )
        for index, tip in enumerate(tips):
            self.tabs.setTabToolTip(index, tip)
        self.tabs.tabBar().setCursor(Qt.CursorShape.PointingHandCursor)
        for index in range(3):
            shortcut = QShortcut(QKeySequence(f"Alt+{index + 1}"), self)
            shortcut.activated.connect(lambda i=index: self.tabs.setCurrentIndex(i))
        self.tabs.currentChanged.connect(self._on_tab_changed)

        outer.addWidget(self.tabs, 1)
        self._on_tab_changed(self.tabs.currentIndex())

        bar = QStatusBar()
        self.setStatusBar(bar)
        self.status_left = QLabel("Connecting…")
        self.status_right = QLabel("")
        bar.addWidget(self.status_left, 1)
        bar.addPermanentWidget(self.status_right)

    def _build_header(self) -> QWidget:
        header = QFrame(objectName="Header")
        lay = QHBoxLayout(header)
        lay.setContentsMargins(18, 12, 18, 12)
        lay.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(3)
        name_row = QHBoxLayout()
        name_row.setSpacing(10)
        self.gpu_name = QLabel("Detecting GPU…", objectName="GpuName")
        self.vendor_badge = QLabel("GPU", objectName="Badge")
        name_row.addWidget(self.gpu_name)
        name_row.addWidget(self.vendor_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        name_row.addStretch(1)
        left.addLayout(name_row)

        self.header_meta = QLabel("", objectName="HeaderMeta")
        left.addWidget(self.header_meta)
        lay.addLayout(left, 1)

        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.gpu_box = QComboBox()
        self.gpu_box.setMinimumWidth(160)
        self.gpu_box.setToolTip("Which GPU the tabs describe — 'All GPUs' combines "
                                "every adapter into the same charts")
        self.gpu_box.currentIndexChanged.connect(self._on_gpu_view)
        controls.addWidget(self.gpu_box)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self._on_pause)
        controls.addWidget(self.pause_btn)

        self.interval_box = QComboBox()
        options = {0.1, 0.25, 0.5, 1.0, 2.0, 5.0, round(self.interval, 3)}
        for value in sorted(options):
            self.interval_box.addItem(f"{value:g} s", value)
        fallback = next((index for index in range(self.interval_box.count())
                         if abs(float(self.interval_box.itemData(index))
                                - DEFAULT_INTERVAL) < 1e-6), 0)
        default = next((index for index in range(self.interval_box.count())
                        if abs(float(self.interval_box.itemData(index)) - self.interval) < 1e-6),
                       fallback)
        self.interval_box.setCurrentIndex(default)
        self.interval_box.currentIndexChanged.connect(self._on_interval)
        controls.addWidget(self.interval_box)

        self.version_btn = QPushButton(f"v{VERSION_FULL}")
        self.version_btn.setFlat(True)
        self.version_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        tip = "Check GitHub for a newer release"
        if BUILD_NUMBER:              # which build is this? testers need to know
            tip += f"\nBuild {VERSION_FULL} ({BUILD_CHANNEL}, {BUILD_TIME})"
        self.version_btn.setToolTip(tip)
        self.version_btn.clicked.connect(lambda: self._check_updates(manual=True))
        controls.addWidget(self.version_btn)
        lay.addLayout(controls)
        return header

    def _build_cards(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        self.card_load = SensorCard("GPU load", "#4ade80")
        self.card_mem = SensorCard("Memory", "#60a5fa")
        self.card_temp = SensorCard("Temperature", "#f97316")
        self.card_power = SensorCard("Board power", "#facc15")
        self.card_sm = SensorCard("SM clock", "#f59e0b")
        self.card_memclk = SensorCard("Memory clock", "#a78bfa")
        self.card_pcie = SensorCard("PCIe bandwidth", "#fb923c")
        for card in (self.card_load, self.card_mem, self.card_temp,
                     self.card_power, self.card_sm, self.card_memclk, self.card_pcie):
            row.addWidget(card)
        return row

    def _build_info_tab(self) -> QWidget:
        """Info: every value the GPU broadcasts, one chart per metric."""
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(6)

        self.sensor_caption = QLabel("Waiting for the first sample…")
        self.sensor_caption.setObjectName("HeaderMeta")
        lay.addWidget(self.sensor_caption)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }"
                             "QScrollArea > QWidget > QWidget { background: #131418; }")
        scroll.viewport().setStyleSheet("background: #131418;")
        self.info_grid = AdaptiveGrid()
        self.info_grid.setStyleSheet("background: #131418;")

        self.chart_load = HistoryChart("GPU utilisation", "#4ade80", "%", fixed_max=100)
        self.chart_mem = HistoryChart("VRAM usage", "#60a5fa", " GB", decimals=2)

        self.chart_temp = HistoryChart("Temperatures", TEMP_GPU, " °C",
                                       decimals=1, first_series="GPU")
        self.chart_temp.add_series("Hot Spot", TEMP_HOT)
        self.chart_temp.add_series("Memory", TEMP_MEM)

        self.chart_sm = HistoryChart("GPU clock", "#f59e0b", " MHz")
        self.chart_memclk = HistoryChart("Memory clock", "#a78bfa", " MHz")

        self.chart_engine = HistoryChart("Engine loads", "#2dd4bf", "%",
                                         fixed_max=100, first_series="Memory controller")
        self.chart_engine.add_series("Video engine", "#38bdf8")
        self.chart_engine.add_series("Bus interface", "#818cf8")

        # CUDA / compute queues and DMA copy engines, from the D3D counters.
        # No fixed_max: per-engine counters sum every queue, so a busy card can
        # read >100% (144% was measured during a llama.cpp generation).
        self.chart_compute = HistoryChart("Compute activity", "#22d3ee", "%",
                                          first_series="Compute", min_top=100)
        self.chart_compute.add_series("Copy", "#94a3b8")

        self.chart_power = HistoryChart("Board power draw", "#f472b6", " W", decimals=1)
        self.chart_voltage = HistoryChart("GPU voltage", "#e879f9", " V", decimals=3)
        self.chart_fan = HistoryChart("Fan speed", "#94a3b8", " RPM")
        self.chart_ram = HistoryChart("System memory used", "#22d3ee", " GB", decimals=1)
        self.chart_pcie = PCIeChart()

        self.info_grid.set_items([
            self.chart_load, self.chart_mem, self.chart_temp, self.chart_engine,
            self.chart_compute, self.chart_sm, self.chart_memclk,
            self.chart_power, self.chart_voltage, self.chart_pcie,
            self.chart_ram, self.chart_fan,
        ])

        scroll.setWidget(self.info_grid)
        lay.addWidget(scroll, 1)
        return page

    def _build_processes_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(6)

        self.proc_caption = QLabel("")
        self.proc_caption.setObjectName("HeaderMeta")
        lay.addWidget(self.proc_caption)

        self.table = QTableWidget(0, 7)
        self._proc_headers = ["PID", "Process", "Kind", "VRAM", "Shared", "GPU",
                              "Models / contents"]
        # Sorting is manual: the table is live-updated in place, and Qt's
        # built-in sorting re-sorts on every setText, which scrambles the
        # row-index writes the updater relies on. We sort the data list and
        # draw the arrow in the header label ourselves.
        self._sort_col = 3            # VRAM - the old fixed default
        self._sort_desc = True
        self.table.setHorizontalHeaderLabels(self._proc_headers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setDefaultSectionSize(26)
        head = self.table.horizontalHeader()
        for col in (0, 2, 3, 4, 5):
            head.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        head.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        # Qt 6 no longer scales the default section width, which elided every
        # process name; give the name column a readable width up front.
        self.table.setColumnWidth(1, 220)
        head.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        head.setHighlightSections(False)
        head.sectionClicked.connect(self._on_proc_header_clicked)
        self.table.itemSelectionChanged.connect(self._on_proc_selected)
        self.table.cellDoubleClicked.connect(self._on_proc_activated)
        lay.addWidget(self.table, 1)
        self._update_sort_indicator()

        self.proc_detail = QLabel(
            "Click a row for its full breakdown · double-click an LLM row to open its model")
        self.proc_detail.setObjectName("HeaderMeta")
        self.proc_detail.setWordWrap(True)
        self.proc_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.proc_detail.setMinimumHeight(32)
        lay.addWidget(self.proc_detail)
        return page

    def _build_model_tab(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(10, 8, 10, 10)
        outer.setSpacing(8)

        inner = QWidget()
        inner.setStyleSheet("background-color: #131418;")
        self.model_body = QVBoxLayout(inner)
        self.model_body.setContentsMargins(4, 4, 4, 4)
        self.model_body.setSpacing(10)
        outer.addWidget(inner, 1)

        self.model_title = QLabel("No model detected")
        self.model_title.setStyleSheet("font-size: 17px; font-weight: 700; color: #f4f7fb;")
        self.model_title.setWordWrap(True)
        self.model_sub = QLabel("")
        self.model_sub.setObjectName("HeaderMeta")
        self.model_sub.setWordWrap(True)
        self.model_body.addWidget(self.model_title)
        self.model_body.addWidget(self.model_sub)

        self.model_grid = QGridLayout()
        self.model_grid.setHorizontalSpacing(18)
        self.model_grid.setVerticalSpacing(6)
        self.model_body.addLayout(self.model_grid)
        self._model_cells: dict[str, QLabel] = {}

        for idx, key in enumerate(("Architecture", "Quantisation", "Text weights",
                                   "Vision", "Draft", "Parameters", "Layers",
                                   "Context", "KV per token", "Server", "Evidence")):
            cap = QLabel(key.upper())
            cap.setObjectName("CardCaption")
            val = QLabel("--")
            val.setStyleSheet("font-size: 12px; color: #d7dce5;")
            row, col = divmod(idx, 4)
            self.model_grid.addWidget(cap, row * 2, col)
            self.model_grid.addWidget(val, row * 2 + 1, col)
            self._model_cells[key] = val

        self.model_notes = QLabel("")
        self.model_notes.setObjectName("HeaderMeta")
        self.model_notes.setWordWrap(True)
        self.model_body.addWidget(self.model_notes)
        self.model_body.addStretch(1)
        return page

    def _build_vram_insights_tab(self) -> QWidget:
        """Where the VRAM went: the always-on memory map, then every process.

        The map needs no model, so a game spilling into system RAM reads exactly
        like an LLM whose KV cache does not fit; the model details live at the
        bottom of the LLM Insights tab instead.
        """
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(10, 8, 10, 0)
        lay.setSpacing(6)

        self.vram_map = MemoryMap()
        self.vram_map.setMaximumHeight(172)
        lay.addWidget(self.vram_map)
        lay.addWidget(self.processes_page, 1)
        return page

    def _build_llm_insights_tab(self) -> QWidget:
        """Live metrics from *inside* the model server that owns the GPU.

        Fed by the server probe (llama.cpp / LM Studio gauges) plus
        estimates derived from the GGUF metadata it parses.
        """
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        self.llm_caption = QLabel("Looking for an LLM server on this GPU…")
        self.llm_caption.setObjectName("HeaderMeta")
        self.llm_caption.setWordWrap(True)
        outer.addWidget(self.llm_caption)

        cards = QHBoxLayout()
        cards.setSpacing(8)
        self.llm_card_kv = SensorCard("KV cache occupied", SEG_KV)
        self.llm_card_tokens = SensorCard("Tokens cached", "#38bdf8")
        self.llm_card_gen = SensorCard("Generation", "#4ade80")
        self.llm_card_prompt = SensorCard("Prompt", "#facc15")
        self.llm_card_slots = SensorCard("Slots", "#fb923c")
        for card in (self.llm_card_kv, self.llm_card_tokens, self.llm_card_gen,
                     self.llm_card_prompt, self.llm_card_slots):
            cards.addWidget(card)
        outer.addLayout(cards)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.kv_util_chart = HistoryChart("KV-cache pool usage", SEG_KV, "%",
                                          fixed_max=100, decimals=1)
        self.gen_tok_chart = HistoryChart("Generation speed", "#4ade80", " tok/s")
        self.prompt_tok_chart = HistoryChart("Prompt processing", "#facc15", " tok/s")
        grid.addWidget(self.kv_util_chart, 0, 0)
        grid.addWidget(self.gen_tok_chart, 0, 1)
        grid.addWidget(self.prompt_tok_chart, 0, 2)

        self.memory_map = MemoryMap()
        self.memory_map.setMinimumHeight(150)
        grid.setRowStretch(0, 1)

        charts = QWidget()
        chart_lay = QVBoxLayout(charts)
        chart_lay.setContentsMargins(0, 0, 0, 0)
        chart_lay.setSpacing(8)
        chart_lay.addLayout(grid, 3)
        chart_lay.addWidget(self.memory_map, 2)

        # The model details moved here from their own tab; a splitter lets the
        # charts give up room without collapsing below their minimum height.
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(charts)
        split.addWidget(self.model_page)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 2)
        split.setSizes([430, 320])
        outer.addWidget(split, 1)

        self.llm_notes = QLabel("")
        self.llm_notes.setObjectName("HeaderMeta")
        self.llm_notes.setWordWrap(True)
        outer.addWidget(self.llm_notes)
        return page

    # -------------------------------------------------------------- worker
    def _start_worker(self, interval: float) -> None:
        self.worker = MonitorWorker(self.adapters, interval, self)
        self.worker.data_ready.connect(self.on_data)
        self.worker.status.connect(self.on_status)
        self.worker.start()

    PALETTE = ("#4ade80", "#60a5fa", "#f59e0b", "#a78bfa",
               "#f472b6", "#22d3ee", "#fb923c", "#facc15")

    def _populate_gpu_box(self) -> None:
        """Dropdown entries: All GPUs, then one per card (SLI pairs as one card)."""
        signature = [(group["id"], group["label"]) for group in self.groups]
        if signature == self._gpu_sig:
            return
        self._gpu_sig = signature
        blocked = self.gpu_box.blockSignals(True)
        self.gpu_box.clear()
        if self.groups:
            label = ("All GPUs" if len(self.groups) == 1
                     else f"All GPUs ({len(self.groups)} cards)")
            self.gpu_box.addItem(label, None)
            for group in self.groups:
                self.gpu_box.addItem(group["label"], group["id"])
            position = 0
            if self.view is not None:
                for index in range(self.gpu_box.count()):
                    if self.gpu_box.itemData(index) == self.view:
                        position = index
            self.gpu_box.setCurrentIndex(position)
        self.gpu_box.blockSignals(blocked)
        self.gpu_box.setVisible(self.gpu_box.count() > 1)

    def _on_gpu_view(self, _index: int) -> None:
        self.view = self.gpu_box.itemData(self.gpu_box.currentIndex())
        self._view_chosen = True         # the user picked; never re-apply the default
        self._series_sig = None
        set_label_text(self.status_left, "View changed — updating…")

    def _configure_chart_series(self, entries: list, mode: str) -> None:
        """One series per card in combined mode, the rich breakdown for one card."""
        brand = getattr(self, "_brand_colour", "#4ade80")
        signature = (mode, tuple(entry["label"] for entry in entries), brand)
        if signature == self._series_sig:
            return
        self._series_sig = signature
        if mode == "single":
            # the utilisation line wears the card maker's colour
            self.chart_load.set_series([("utilisation", brand)])
            # The line keeps its colour; the alarm lives in the MEMORY card's
            # number and the warning chip (see _update_metrics).
            # The second series is the part of the GPU's working set that lives
            # in system RAM (WDDM shared), *not* how much of the machine's RAM
            # is in use - the System memory chart next to it answers that, and
            # two different numbers under one name read as a lie.
            self.chart_mem.set_series([("VRAM used", "#60a5fa"),
                                       (SHARED_SERIES, SEG_CPU)])
            self.chart_temp.set_series([("GPU", TEMP_GPU), ("Hot Spot", TEMP_HOT),
                                        ("Memory", TEMP_MEM)])
            self.chart_sm.set_series([("clock", "#f59e0b")])
            self.chart_memclk.set_series([("clock", "#a78bfa")])
            self.chart_engine.set_series([("Memory controller", "#2dd4bf"),
                                          ("Video engine", "#38bdf8"),
                                          ("Bus interface", "#818cf8")])
            self.chart_compute.set_series([("Compute", "#22d3ee"),
                                           ("Copy", "#94a3b8")])
            self.chart_power.set_series([("power", "#f472b6")])
            self.chart_voltage.set_series([("volts", "#e879f9")])
            self.chart_fan.set_series([("fan", "#94a3b8")])
            self.chart_ram.set_series([("used", "#22d3ee")])
            return
        spec = [(entry["label"], self.PALETTE[index % len(self.PALETTE)])
                for index, entry in enumerate(entries)]
        for chart in (self.chart_load, self.chart_temp, self.chart_sm,
                      self.chart_memclk, self.chart_engine, self.chart_compute,
                      self.chart_power, self.chart_voltage, self.chart_fan):
            chart.set_series(spec)
        self.chart_mem.set_series(spec + [(SHARED_SERIES, SEG_CPU)])
        self.chart_ram.set_series([("used", "#22d3ee")])

    # ---------------------------------------------------------------- updates
    def _check_updates(self, manual: bool = False) -> None:
        if self.headless:
            return
        if not getattr(sys, "frozen", False):
            if manual:
                QMessageBox.information(
                    self, "Updates",
                    "Update checks run in the installed build.\n"
                    "This is a source run, so just pull the repository.")
            return
        if getattr(self, "_update_check", None) is not None and self._update_check.isRunning():
            return
        self._update_manual = manual
        self._update_check = UpdateCheck(self)
        self._update_check.found.connect(self._offer_update)
        self._update_check.nothing.connect(self._no_update)
        self._update_check.start()

    def _no_update(self, tag: str) -> None:
        if getattr(self, "_update_manual", False):
            latest = tag or VERSION_FULL
            QMessageBox.information(self, "Updates",
                                    f"GPU Observe {latest} is the latest version.")

    def _offer_update(self, release: dict) -> None:
        tag = str(release.get("tag_name") or "a new version")
        if tag == load_skipped_update() and not getattr(self, "_update_manual", False):
            return
        asset = pick_update_asset(release)
        if asset is None:
            QMessageBox.information(
                self, "Update available",
                f"{tag} is available, but that release has no portable "
                "GPU-Observe EXE. See the release page on GitHub.")
            return

        box = QMessageBox(self)
        box.setWindowTitle("Update available")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(f"GPU Observe {tag} is available (you have {VERSION_FULL}).")
        box.setInformativeText("Download it now? The app restarts when the "
                               "download finishes.")
        box.setStandardButtons(QMessageBox.StandardButton.Yes
                               | QMessageBox.StandardButton.No)
        skip = box.addButton("Skip this version", QMessageBox.ButtonRole.DestructiveRole)
        box.exec()
        if box.clickedButton() is skip:
            save_skipped_update(tag)
            log_event(f"update: {tag} skipped until a newer release")
            return
        if box.clickedButton() is not box.button(QMessageBox.StandardButton.Yes):
            return
        self._start_download(tag, asset)

    def _start_download(self, tag: str, asset: dict) -> None:
        self._update_dialog = QProgressDialog(
            f"Downloading GPU Observe {tag}…", "Cancel", 0, 100, self)
        self._update_dialog.setWindowTitle("Update")
        self._update_dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self._update_dialog.setMinimumDuration(0)
        self._update_dialog.setAutoClose(False)
        self._update_dialog.setAutoReset(False)
        self._update_dialog.setValue(0)
        self._update_dialog.canceled.connect(self._cancel_download)
        self._update_dialog.show()

        self._update_download = UpdateDownload(asset.get("browser_download_url"), self)
        self._update_download.progress.connect(self._update_progress)
        self._update_download.done.connect(self._apply_update)
        self._update_download.failed.connect(self._update_failed)
        self._update_download.cancelled.connect(self._download_cancelled)
        self._update_download.start()

    def _close_update_dialog(self) -> None:
        dialog = getattr(self, "_update_dialog", None)
        if dialog is not None:
            dialog.close()
            self._update_dialog = None

    def _update_progress(self, percent: int) -> None:
        dialog = getattr(self, "_update_dialog", None)
        if dialog is not None:
            dialog.setValue(int(percent))
        set_label_text(self.status_left, f"Downloading update… {percent}%")

    def _cancel_download(self) -> None:
        download = getattr(self, "_update_download", None)
        if download is not None and download.isRunning():
            download.cancel()
        self._close_update_dialog()

    def _download_cancelled(self) -> None:
        self._close_update_dialog()
        set_label_text(self.status_left, "Update cancelled")

    def _update_failed(self, message: str) -> None:
        self._close_update_dialog()
        QMessageBox.warning(self, "Update failed",
                            "Could not download the update:\n" + message)

    def _apply_update(self, path: str) -> None:
        self._close_update_dialog()
        if not install_update(path):
            QMessageBox.information(self, "Update downloaded",
                                    "The new build is at:\n" + path)
            return
        log_event("update: restarting to apply")
        self.close()
        QApplication.quit()

    def _on_pause(self, paused: bool) -> None:
        self.worker.set_paused(paused)
        self.pause_btn.setText("Resume" if paused else "Pause")

    def _on_tab_changed(self, _index: int) -> None:
        """The Info tab charts every value, so the summary strip would duplicate it."""
        self.card_strip.setVisible(self.tabs.currentWidget() is not self.info_page)

    def _on_interval(self, _index: int) -> None:
        value = float(self.interval_box.currentData() or 1.0)
        self.interval = value
        save_interval(value)
        self.worker.set_interval(value)
        for name in ("chart_load", "chart_mem", "chart_temp", "chart_sm",
                     "chart_memclk", "chart_engine", "chart_compute", "chart_power",
                     "chart_voltage", "chart_fan", "chart_ram", "chart_pcie",
                     "kv_util_chart", "gen_tok_chart", "prompt_tok_chart"):
            chart = getattr(self, name, None)
            if chart is not None:
                chart.interval = value

    def on_status(self, text: str) -> None:
        set_label_text(self.status_left, text)

    # ---------------------------------------------------------------- data
    def on_data(self, payload: dict) -> None:
        self.last_payload = payload
        system = payload.get("system") or {}
        adapters = payload.get("adapters") or []

        self.groups = group_adapters(adapters)
        if not self._view_chosen and len(self.groups) >= 2:
            self._view_chosen = True
            chosen = default_view(self.groups)
            if chosen is not None:
                self.view = chosen
                label = next(g["label"] for g in self.groups if g["id"] == chosen)
                log_event(f"default view: {label}")
        self._populate_gpu_box()

        view_groups = self.groups
        if self.view is not None:
            view_groups = [g for g in self.groups if g["id"] == self.view] or self.groups
        combined = merge_cards([card for group in view_groups for card in group["cards"]])

        snap, sensors, pcie = combined["snap"], combined["sensors"], combined["pcie"]
        self._view_snap, self._view_sensors = snap, sensors
        self._llm_resident_total = self._server_llm_resident(adapters)

        self._update_header(snap, sensors)
        if self.view is None and len(self.groups) > 1:
            set_label_text(self.gpu_name, f"All GPUs ({len(self.groups)} cards)")
            vendors = {group["vendor"] for group in self.groups if group["vendor"]}
            set_label_text(self.vendor_badge,
                           vendors.pop().upper() if len(vendors) == 1 else "MIXED")
            set_label_text(self.header_meta,
                           "   ·   ".join(group["label"] for group in self.groups))

        self._apply_brand()
        self._update_cards(snap, sensors, pcie)
        self._update_charts(view_groups, system)
        self._compute_memory_map(snap)
        self._update_model(snap)
        self._update_llm_insights(snap)
        self._update_processes(snap)
        self._update_info_caption(snap, sensors, pcie, system)

        stamp = time.strftime("%H:%M:%S", time.localtime(payload.get("when") or time.time()))
        backend = snap.get("backend") or "?"
        bits = [f"backend {backend}", f"updated {stamp}",
                f"{payload.get('interval', self.interval):g} s"]
        if system.get("ram_total"):
            bits.append(f"RAM {gb(system.get('ram_used'))} / {gb(system.get('ram_total'), 0)}")
        if system.get("cpu") is not None:
            bits.append(f"CPU {system['cpu']:.0f}%")
        if payload.get("error"):
            bits.append(f"⚠ {payload['error']}")
        elif self.worker.paused:
            bits.append("paused")
        set_label_text(self.status_left, "  ·  ".join(bits))

        source = sensors.get("sensor_source") or (
            "no vendor sensors" if not sensors else "vendor sensors")
        sources = ["wddm counters", source]
        if len(self.groups) > 1:
            sources.insert(1, f"{len(self.groups)} cards")
        sources.append("psutil")
        set_label_text(self.status_right, "  ·  ".join(sources))

    def _update_info_caption(self, snap: dict, sensors: dict, pcie: dict,
                             system: dict) -> None:
        """Caption above the charts; hide the cards this GPU does not report."""
        source = sensors.get("sensor_source") or "no vendor sensors"
        name = sensors.get("name") or snap.get("gpu") or "GPU"
        if self.view is None and len(self.groups) > 1:
            name = f"All GPUs ({len(self.groups)} cards)"
        live = self.info_grid.visible_items()   # one source of truth with the layout
        set_label_text(
            self.sensor_caption,
            f"{name}   ·   {len(live)} live charts   ·   source: {source}")

        tx = pcie.get("tx_mbps")
        if tx is None:
            tx = sensors.get("pcie_tx_mbps")
        rx = pcie.get("rx_mbps")
        if rx is None:
            rx = sensors.get("pcie_rx_mbps")

        now = time.monotonic()
        self._card_last = getattr(self, "_card_last", {})
        availability = {
            "load": sensors.get("gpu_util") is not None,
            "mem": True,
            "temp": sensors.get("temp") is not None,
            "power": sensors.get("power") is not None,
            "sm": sensors.get("sm_clock") is not None,
            "memclk": sensors.get("mem_clock") is not None,
            "pcie": tx is not None or rx is not None,
        }
        cards = {
            "load": self.card_load, "mem": self.card_mem, "temp": self.card_temp,
            "power": self.card_power, "sm": self.card_sm,
            "memclk": self.card_memclk, "pcie": self.card_pcie,
        }
        if not self._card_last:
            for key in cards:
                self._card_last[key] = now
        for key, card in cards.items():
            if availability[key]:
                self._card_last[key] = now
            card.setVisible(now - self._card_last.get(key, 0.0) < 6.0)

    def _apply_brand(self) -> None:
        """Tint the vendor badge and the GPU-load card with the maker's colour.

        Runs after the header text is final (so the combined "MIXED" badge gets a
        neutral tint) and only touches the stylesheet when the colour changes.
        """
        key = self.vendor_badge.text().strip().lower()
        colour = BRAND_COLORS.get(key, BRAND_NEUTRAL)
        if getattr(self, "_brand_colour", None) == colour:
            return
        self._brand_colour = colour
        self.vendor_badge.setStyleSheet(
            "QLabel#Badge { "
            f"color: {colour}; background: {hex_rgba(colour)}; "
            f"border: 1px solid {colour}; border-radius: 9px; "
            "padding: 2px 9px; font-size: 10px; font-weight: 700; }")
        self.card_load.set_accent(colour)

    def _update_header(self, snap: dict, sensors: dict) -> None:
        adapter = snap.get("adapter") or {}
        name = sensors.get("name") or snap.get("gpu") or adapter.get("name") or "GPU"
        set_label_text(self.gpu_name, name)

        set_label_text(self.vendor_badge, brand_of(name).upper())

        driver = sensors.get("driver") or snap.get("driver") or "--"
        parts = [f"Driver {driver}", f"Backend {snap.get('backend') or '?'}"]
        if snap.get("cuda"):
            parts.append(f"CUDA {snap['cuda']}")
        bus = adapter.get("pci_address")
        if isinstance(bus, (list, tuple)) and len(bus) == 3:
            parts.append(f"PCI {bus[0]:02x}:{bus[1]:02x}.{bus[2]:x}")
        link = self._pcie_link_label(sensors)
        if link:
            parts.append(f"PCIe {link}")
        set_label_text(self.header_meta, "   ·   ".join(parts))

    def _memory_totals(self, snap: dict, sensors: dict) -> tuple[float | None, float | None]:
        used = snap.get("vram_used")
        total = sensors.get("mem_total") or snap.get("vram_total")
        if used and total and used > total:
            total = max(total, used)
        return used, total

    def _update_cards(self, snap: dict, sensors: dict, pcie: dict) -> None:
        used, total = self._memory_totals(snap, sensors)
        share = (used / total * 100.0) if (used and total) else None

        load = sensors.get("gpu_util")
        mem_util = sensors.get("mem_util")
        self.card_load.set(pct(load), "" if mem_util is None else f"memory controller {mem_util:.0f}%")

        shared = sum(float(p.get("shared_bytes") or 0)
                     for p in (snap.get("processes") or []))
        sub = f"of {gb(total)}" + (f"  ·  {share:.0f}%" if share is not None else "")
        if shared > 64 * MIB:
            sub += f"  ·  +{gb(shared)} shared GPU memory"
        self.card_mem.set(gb(used), sub)

        fan = sensors.get("fan")
        fan_rpm = sensors.get("fan_rpm")
        if fan_rpm is not None:
            fan_text = f"fan {fan_rpm:.0f} RPM"
        elif fan is not None:
            fan_text = f"fan {fan:.0f}%"
        else:
            fan_text = ""
        self.card_temp.set(celsius(sensors.get("temp")), fan_text)

        limit = sensors.get("power_limit")
        self.card_power.set(f"{watts(sensors.get('power'))} W",
                            "" if not limit else f"limit {limit:.0f} W")

        self.card_sm.set(f"{mhz(sensors.get('sm_clock'))} MHz", "graphics")
        self.card_memclk.set(f"{mhz(sensors.get('mem_clock'))} MHz", "memory")

        tx_mbps = pcie.get("tx_mbps")
        rx_mbps = pcie.get("rx_mbps")
        if tx_mbps is None and rx_mbps is None:
            # LibreHardwareMonitor reports PCIe throughput too (AMD/Intel)
            tx_mbps = sensors.get("pcie_tx_mbps")
            rx_mbps = sensors.get("pcie_rx_mbps")
        link = self._pcie_link_label(sensors)
        if tx_mbps is None and rx_mbps is None:
            self.card_pcie.set("--", link or "no traffic counters")
        else:
            self.card_pcie.set(f"{mbps(rx_mbps)} RX / {mbps(tx_mbps)} TX", link)

    @staticmethod
    def _pcie_link_label(sensors: dict) -> str:
        gen = sensors.get("pcie_gen")
        width = sensors.get("pcie_width")
        gen_max = sensors.get("pcie_gen_max")
        if not gen or not width:
            return ""
        label = f"Gen{gen:.0f} ×{width:.0f}"
        if gen_max and gen_max > gen:
            label += f" (max Gen{gen_max:.0f})"
        return label

    CHART_KEYS = ("load", "mem", "temp", "sm", "memclk", "engine",
                  "compute", "power", "voltage", "fan", "ram", "pcie")

    def _show_chart(self, key: str, chart, live: bool) -> None:
        """Hide charts for values this card does not broadcast (6 s hysteresis)."""
        seen = getattr(self, "_chart_seen", None)
        if seen is None:
            seen = {name: time.monotonic() for name in self.CHART_KEYS}
            self._chart_seen = seen
        if live:
            seen[key] = time.monotonic()
        want = time.monotonic() - seen.get(key, 0.0) < 6.0
        if chart.isHidden() == want:      # about to change state
            chart.setVisible(want)
            grid = getattr(self, "info_grid", None)
            if grid is not None:
                grid.refresh()

    def _update_charts(self, groups: list, system: dict) -> None:
        """Combined view: one series per card. Single view: the rich breakdown."""
        entries = []
        for group in groups:
            merged = merge_cards(group["cards"])
            entries.append({
                "label": group["label"],
                "sensors": merged["sensors"],
                "pcie": merged["pcie"],
                "snap": merged["snap"],
            })
        live = [entry for entry in entries
                if any(isinstance(value, (int, float))
                       for value in entry["sensors"].values())]
        entries = live or entries
        mode = "fleet" if len(entries) > 1 else "single"
        # system-backed GPU memory (WDDM shared) across the cards on screen
        shared_total = sum(float(p.get("shared_bytes") or 0)
                           for entry in entries
                           for p in (entry["snap"].get("processes") or []))
        used_total = 0.0
        capacity = 0.0
        card_capacity = 0.0      # the largest single card, for the chart axis
        for entry in entries:
            entry_used, entry_total = self._memory_totals(entry["snap"],
                                                         entry["sensors"])
            used_total += float(entry_used or 0)
            capacity += float(entry_total or 0)
            card_capacity = max(card_capacity, float(entry_total or 0))
        # a spill needs a sizeable host-backed block *and* a card with no room
        self._mem_spill = spill_state(
            shared_total,
            (capacity - used_total) if capacity and used_total else None,
            capacity or None)
        # the graph stays blue; the MEMORY value is what turns red
        self.card_mem.set_accent("#ef4444" if self._mem_spill else "#60a5fa")
        self._configure_chart_series(entries, mode)

        ram_used, ram_total = system.get("ram_used"), system.get("ram_total")
        self.chart_ram.push(ram_used / GIB if ram_used else None)
        if ram_total:
            self.chart_ram.fixed_max = max(1.0, ram_total / GIB)

        if mode == "single":
            sensors = entries[0]["sensors"]
            pcie = entries[0]["pcie"]
            used, total = self._memory_totals(entries[0]["snap"], sensors)
            shared = sum(float(p.get("shared_bytes") or 0)
                         for p in (entries[0]["snap"].get("processes") or []))
            self.chart_load.push(sensors.get("gpu_util"))
            self.chart_mem.push_values({"VRAM used": used / GIB if used else None,
                                        SHARED_SERIES: shared / GIB if shared else None})
            # a spill can exceed the card size; keep the line on the chart
            self.chart_mem.fixed_max = max(1.0, max(total or 0, shared) / GIB)
            self.chart_mem.set_warning("⚠ Warning: VRAM capacity exceeded"
                                       if self._mem_spill else "")
            self.chart_temp.push_values({"GPU": sensors.get("temp"),
                                         "Hot Spot": sensors.get("hot_spot"),
                                         "Memory": sensors.get("mem_temp")})
            self.chart_sm.push(sensors.get("sm_clock"))
            self.chart_memclk.push(sensors.get("mem_clock"))
            self.chart_engine.push_values({
                "Memory controller": sensors.get("mem_util"),
                "Video engine": sensors.get("video_load"),
                "Bus interface": sensors.get("bus_load"),
            })
            self.chart_compute.push_values({
                "Compute": sensors.get("compute_load"),
                "Copy": sensors.get("copy_load"),
            })
            self.chart_power.push(sensors.get("power"))
            self.chart_voltage.push(sensors.get("voltage"))
            fan_rpm, fan_pct = sensors.get("fan_rpm"), sensors.get("fan")
            if fan_rpm is not None:
                self.chart_fan.suffix = " RPM"
                self.chart_fan.push(fan_rpm)
            elif fan_pct is not None:
                self.chart_fan.suffix = " %"
                self.chart_fan.push(fan_pct)
            else:
                self.chart_fan.push(None)

            tx = pcie.get("tx_mbps")
            if tx is None:
                tx = sensors.get("pcie_tx_mbps")
            rx = pcie.get("rx_mbps")
            if rx is None:
                rx = sensors.get("pcie_rx_mbps")
            self.chart_pcie.push(tx, rx)
            if not self.chart_pcie.values_rx and not self.chart_pcie.values_tx:
                if sensors.get("sensor_source") == "nvidia-smi":
                    self.chart_pcie.message = "waiting for nvidia-smi dmon…"
                elif sensors:
                    self.chart_pcie.message = "this adapter exposes no PCIe byte counters"
                else:
                    self.chart_pcie.message = "no vendor sensor source detected"
        else:
            def push_map(chart, getter) -> None:
                chart.push_values({entry["label"]: getter(entry) for entry in entries})

            push_map(self.chart_load, lambda e: e["sensors"].get("gpu_util"))
            push_map(self.chart_temp, lambda e: e["sensors"].get("temp"))
            push_map(self.chart_sm, lambda e: e["sensors"].get("sm_clock"))
            push_map(self.chart_memclk, lambda e: e["sensors"].get("mem_clock"))
            push_map(self.chart_engine, lambda e: e["sensors"].get("mem_util"))
            push_map(self.chart_compute, lambda e: e["sensors"].get("compute_load"))
            push_map(self.chart_power, lambda e: e["sensors"].get("power"))
            push_map(self.chart_voltage, lambda e: e["sensors"].get("voltage"))
            push_map(self.chart_fan,
                     lambda e: (e["sensors"].get("fan_rpm")
                                if e["sensors"].get("fan_rpm") is not None
                                else e["sensors"].get("fan")))

            memory_values = {}
            for entry in entries:
                used, _total = self._memory_totals(entry["snap"], entry["sensors"])
                memory_values[entry["label"]] = (used / GIB) if used else None
            memory_values[SHARED_SERIES] = (shared_total / GIB) if shared_total else None
            self.chart_mem.push_values(memory_values)   # one call: all series aligned
            # Each series is one card, so the axis is that card's capacity - not
            # the sum. Summing it left both cards' lines at half height on a
            # fully loaded pair. The shared series (summed across cards) still
            # gets room if it exceeds one card.
            self.chart_mem.fixed_max = max(1.0, max(card_capacity, shared_total) / GIB)
            self.chart_mem.set_warning("⚠ Warning: VRAM capacity exceeded"
                                       if self._mem_spill else "")

            tx_values, rx_values = [], []
            for entry in entries:
                tx = entry["pcie"].get("tx_mbps")
                if tx is None:
                    tx = entry["sensors"].get("pcie_tx_mbps")
                rx = entry["pcie"].get("rx_mbps")
                if rx is None:
                    rx = entry["sensors"].get("pcie_rx_mbps")
                tx_values.append(tx)
                rx_values.append(rx)
            total_tx = [value for value in tx_values if value is not None]
            total_rx = [value for value in rx_values if value is not None]
            self.chart_pcie.push(sum(total_tx) if total_tx else None,
                                 sum(total_rx) if total_rx else None)
            self.chart_fan.suffix = (" RPM" if any(entry["sensors"].get("fan_rpm") is not None
                                                   for entry in entries) else " %")

        every = [entry["sensors"] for entry in entries]

        def any_value(*keys) -> bool:
            return any(sensor.get(key) is not None for sensor in every for key in keys)

        self._show_chart("load", self.chart_load, any_value("gpu_util"))
        self._show_chart("mem", self.chart_mem, True)
        self._show_chart("temp", self.chart_temp, any_value("temp", "hot_spot", "mem_temp"))
        self._show_chart("sm", self.chart_sm, any_value("sm_clock"))
        self._show_chart("memclk", self.chart_memclk, any_value("mem_clock"))
        self._show_chart("engine", self.chart_engine,
                         any_value("mem_util", "video_load", "bus_load"))
        self._show_chart("compute", self.chart_compute,
                         any_value("compute_load", "copy_load"))
        self._show_chart("power", self.chart_power, any_value("power"))
        self._show_chart("voltage", self.chart_voltage, any_value("voltage"))
        self._show_chart("fan", self.chart_fan, any_value("fan_rpm", "fan"))
        self._show_chart("ram", self.chart_ram, bool(ram_used))
        self._show_chart("pcie", self.chart_pcie,
                         any_value("pcie_tx_mbps", "pcie_rx_mbps")
                         or any(entry["pcie"].get("tx_mbps") is not None
                                or entry["pcie"].get("rx_mbps") is not None
                                for entry in entries))

    def _llm_model_inputs(self, proc: dict) -> dict:
        """Everything the map, the details and the notes read about one server.

        Both tabs call this, so the KV pool, the occupancy and the ``-ngl``
        split are computed once and cannot drift apart between them.
        """
        llm = proc.get("llm") or {}
        server = llm.get("server") or {}
        model = (llm.get("models") or [{}])[0]
        flags = llm.get("flags") or {}
        live = self.last_payload.get("llm_live") or {}
        n_ctx = llm.get("n_ctx") or server.get("n_ctx") or 0
        kv_per_token = llm.get("kv_bytes_per_token")
        layers = model.get("layers") or 0
        vision = llm.get("vision") or {}
        text_bytes = float(vision.get("text_bytes")
                           or model.get("size_bytes")
                           or model.get("gpu_weight_bytes") or 0)
        vision_bytes = (0.0 if flags.get("mmproj_disabled")
                        else max(0.0, float(vision.get("bytes") or 0)))
        draft = llm.get("draft") or {}
        draft_bytes = max(0.0, float(draft.get("size_bytes") or 0))
        weights_bytes = text_bytes + vision_bytes + draft_bytes
        kv_pool = kv_per_token * n_ctx if (kv_per_token and n_ctx) else None

        # KV occupancy: the live /slots probe wins, then any server gauge
        kv_usage = live.get("kv_usage_pct")
        if kv_usage is None:
            kv_usage = server.get("kv_cache_usage")
            if isinstance(kv_usage, (int, float)) and kv_usage <= 1.0:
                kv_usage = kv_usage * 100.0
        kv_usage = float(kv_usage) if isinstance(kv_usage, (int, float)) else None
        tokens_cached = live.get("tokens_cached")
        if tokens_cached is None and kv_usage is not None and n_ctx:
            tokens_cached = int(round(n_ctx * kv_usage / 100.0))
        kv_used = (kv_per_token * tokens_cached
                   if (kv_per_token and tokens_cached) else None)

        # Only KV that is actually resident competes with the weights for VRAM,
        # so the auto-fit estimate must not subtract the whole (reserved) pool.
        split = offload_split(flags, layers, weights_bytes=weights_bytes,
                              vram_bytes=proc.get("vram_bytes"),
                              overhead_bytes=min(kv_pool or 0, kv_used or 0),
                              ready=bool(live.get("source")))
        share_cpu = (split["cpu"] / split["total"]
                     if split["known"] and split["total"] else 0.0)
        text_cpu = text_bytes * share_cpu
        vision_cpu = (vision_bytes if flags.get("no_mmproj_offload")
                      else vision_bytes * share_cpu)
        weights_cpu_ngl = text_cpu + vision_cpu
        # --n-cpu-moe forces N layers' expert tensors to the CPU on top of
        # -ngl's split. The GGUF tensor table says exactly how many bytes that
        # moves (expert bytes per MoE layer), which is what turns a vague
        # "layers" setting into a byte-accurate CPU share for a 35B MoE.
        n_moe = flags.get("n_cpu_moe")
        if flags.get("cpu_moe") and not n_moe:
            n_moe = model.get("moe_layers")     # -cmoe: every MoE layer
        extra_cpu = expert_cpu_bytes(
            n_moe, model.get("expert_bytes"),
            model.get("moe_layers"),
            max(0.0, text_bytes + vision_bytes - weights_cpu_ngl))
        weights_cpu = weights_cpu_ngl + extra_cpu
        # llama.cpp prints its own per-device buffer report at load; read it so
        # the map names the real split instead of approximating it from -ngl.
        report = placement_mod.find_load_report(
            str(model.get("path") or ""), proc.get("pid"))
        # No report in this machine's log (the current LM Studio backend writes
        # none): fall back to the loader's arithmetic on the tensor table.
        plan = None if report else placement_mod.plan_from_gguf(
            model, split["gpu"] if split.get("known") else layers,
            int(n_moe or 0))
        return {"model_name": str(model.get("name") or ""),
                "report": report,
                "plan": plan,
                "model_size": float(model.get("size_bytes") or 0),
                "text_bytes": text_bytes,
                "vision_bytes": vision_bytes,
                "draft_bytes": draft_bytes,
                "draft_name": (llm.get("draft") or {}).get("name") or "Draft model",
                "vision": vision,
                "draft": llm.get("draft") or {},
                "weights_bytes": weights_bytes,
                "kv_pool": kv_pool,
                "kv_used": kv_used,
                "kv_usage": kv_usage,
                "tokens_cached": tokens_cached,
                "llm": llm,
                "kv_offload": flags.get("kv_offload", True),
                "layers": layers,
                "n_ctx": n_ctx,
                "kv_per_token": kv_per_token,
                "split": split,
                "weights_cpu": weights_cpu,
                "weights_cpu_ngl": weights_cpu_ngl,
                "vision_cpu": vision_cpu,
                "expert_cpu": extra_cpu,
                "flags": flags,
                "server": server,
                "model": model}

    def _view_card_index(self) -> int | None:
        """The llama.cpp device index for the selected view (None = all cards).

        llama.cpp numbers its backends (Vulkan0/1, CUDA0/1, ROCm0/1); the view
        picks one adapter, so a single-card view asks the report for that
        index. The combined view and an SLI/NVLink group ask for the sum -
        one card's bar would otherwise claim another card's buffers.
        """
        if self.view is None or len(self.groups) <= 1:
            return None
        for group in self.groups:
            if group.get("id") != self.view:
                continue
            cards = group.get("cards") or []
            if len(cards) == 1:
                index = cards[0].get("index")
                return index if isinstance(index, int) else None
            return None
        return None

    def _compute_memory_map(self, snap: dict) -> None:
        """Build both tabs' maps once per payload, from the same builders.

        Every total is a measurement: the subject's resident block (Local
        Usage), its host-backed block (Non Local Usage), the card's own usage,
        the machine's RAM. A model's file size and loader flags only decide what
        the resident bytes are *called* - which slice is weights, which is the
        KV cache - never how much of the card they take. Both tabs draw the map
        for the selected view: a single card shows that card's share of the
        model, and All GPUs shows the merged frame.
        """
        if snap.get("processes"):
            self._ever_processes = True
        self._vram_map_tiles, self._vram_map_caption = self._top_holder_map(snap)
        if self._vram_map_tiles is None:
            # no per-process rows yet (or nothing holds VRAM): the card's own
            # usage is measured and on screen within ~2 s, so show it instead of
            # a blank panel while the counters warm up
            sensors = self._view_sensors or {}
            self._vram_map_tiles, self._vram_map_caption = self._pending_map(
                sensors.get("mem_used"), sensors.get("mem_total"), snap.get("gpu"))
        # The LLM tab draws the model on the selected view's frame, exactly like
        # the VRAM tab: picking a card shows its share, All GPUs shows the merge.
        llm_procs = [p for p in (snap.get("processes") or []) if p.get("llm")]
        if llm_procs:
            proc = max(llm_procs, key=lambda p: (p.get("vram_bytes") or 0)
                       + (p.get("shared_bytes") or 0))
            inputs = self._llm_model_inputs(proc)
            if inputs["layers"] and (inputs["weights_bytes"] or inputs["kv_pool"]):
                self._llm_map_tiles, self._llm_map_caption = self._model_map(proc, snap)
                return
        self._llm_map_tiles, self._llm_map_caption = None, ""

    def _pending_map(self, used, total, name: str) -> tuple[dict | None, str]:
        """The card's own usage while per-process counters are still collecting.

        A cold PDH session needs tens of seconds to enumerate a game's
        per-process instances, and the map is driven by them - but the card's
        own usage is measured and on screen in ~2 s, so show it unattributed and
        say what is missing instead of sitting on the "waiting" panel.
        """
        system = self.last_payload.get("system") or {}
        tiles = pending_tiles(used, total, system.get("ram_used") or 0,
                              system.get("ram_total"))
        if not tiles:
            return None, ""
        pending = not getattr(self, "_ever_processes", False)
        caption = (f"{name or 'This card'}: {gb(used)} of {gb(total) if total else '?'}"
                   " VRAM in use"
                   + ("  ·  per-process counters still collecting…" if pending
                      else "  ·  no process holds VRAM right now"))
        return tiles, caption

    def _server_llm_resident(self, adapters: list) -> float:
        """The summed resident block of the top LLM server across every adapter.

        One process's VRAM spans every card the model is on, so a single card's
        map would otherwise claim the whole file as "weights" and hide the
        server's real footprint. This is that server-wide total: each card's
        model block becomes its measured share of it.
        """
        totals: dict = {}
        for adapter in adapters:
            for proc in (adapter.get("snap") or {}).get("processes") or []:
                if proc.get("llm"):
                    totals[proc.get("pid")] = totals.get(proc.get("pid"), 0) + \
                        (proc.get("vram_bytes") or 0)
        return float(max(totals.values())) if totals else 0.0

    def _top_holder_map(self, snap: dict) -> tuple[dict | None, str]:
        """Tiles for whatever holds the most GPU memory in this frame."""
        procs = [p for p in (snap.get("processes") or [])
                 if p.get("vram_bytes") or p.get("shared_bytes")]
        if not procs:
            return None, ""
        self._ever_processes = True
        top = max(procs, key=lambda p: (p.get("vram_bytes") or 0)
                  + (p.get("shared_bytes") or 0))
        if top.get("llm"):
            return self._model_map(top, snap)
        return self._owner_map(snap)

    def _model_map(self, proc: dict, snap: dict) -> tuple[dict, str]:
        """The model's two bars, anchored to the card's measurements.

        The loader's plan (file size, ``-ngl``, KV pool) supplies the names and
        the shares; `measured_model_tiles` takes the totals from the driver. The
        KV cache in use is resident first, the weights take what is left, and
        whatever did not fit is host-backed - named after the model, not buried
        in an anonymous "shared" block.
        """
        inputs = self._llm_model_inputs(proc)
        # The load report is the loader's own account of this card: use it when
        # we have it, so neither slice of the bar is a guess.
        buffers = placement_mod.gpu_buffers(inputs.get("report"),
                                             self._view_card_index())
        kv_on_card = (min(inputs["kv_used"] or 0.0, buffers["kv"])
                      if buffers.get("kv") is not None else None)
        weights_on_card = buffers.get("model")
        if weights_on_card is None and inputs.get("plan"):
            # Exact allocation from the tensor table; the measured per-card
            # resident block still distributes it when the model spans cards.
            plan = inputs["plan"]
            share = 1.0
            total_resident = self._llm_resident_total or 0
            if total_resident and len(self.groups) > 1:
                share = min(1.0, (proc.get("vram_bytes") or 0) / total_resident)
            weights_on_card = plan["gpu"] * share
            if kv_on_card is None and inputs["kv_offload"]:
                kv_on_card = inputs["kv_used"] or 0.0
        tiles = measured_model_tiles(
            weights_total=inputs["weights_bytes"],
            vision_total=inputs["vision_bytes"],
            draft_total=inputs["draft_bytes"],
            weights_cpu=inputs["weights_cpu"],
            vision_cpu=inputs["vision_cpu"],
            kv_used=inputs["kv_used"],
            kv_in_vram=inputs["kv_offload"],
            kv_pool=inputs["kv_pool"] or 0,
            vram_bytes=proc.get("vram_bytes") or 0,
            shared_bytes=proc.get("shared_bytes") or 0,
            weights_card_total=self._llm_resident_total or None,
            weights_gpu=weights_on_card,
            kv_gpu=kv_on_card,
            compute_gpu=buffers.get("compute"),
            vram_used=snap.get("vram_used") or 0,
            vram_total=snap.get("vram_total"),
            ram_used=(self.last_payload.get("system") or {}).get("ram_used") or 0,
            ram_total=(self.last_payload.get("system") or {}).get("ram_total"),
            main_label=inputs["model_name"], main_legend="Model",
            draft_label=inputs["draft_name"], draft_legend="Draft model",
            spill_label="KV cache", spill_legend="KV cache",
            other_kind="apps")

        name = proc.get("name") or f"PID {proc.get('pid')}"
        resident = float(proc.get("vram_bytes") or 0)
        host = float(proc.get("shared_bytes") or 0)
        caption = f"{name}: {gb(resident)} VRAM"
        if inputs["model_name"]:
            caption += f" of {inputs['model_name']} {gb(inputs['model_size'])}"
        if inputs["vision_bytes"] > 0:
            caption += f"  ·  {gb(inputs['vision_bytes'])} vision"
        if inputs["kv_pool"]:
            caption += (f"  ·  KV cache {gb(inputs['kv_used'])} of "
                        f"{gb(inputs['kv_pool'])} in use")
        if inputs["kv_offload"] is False:
            caption += "  ·  KV cache on CPU"
        if inputs["weights_cpu"] > 512 * MIB:
            caption += (f"  ·  {gb(inputs['weights_cpu'])} of {inputs['model_name']}"
                        " in system RAM (loader plan)")
        if host > 64 * MIB:
            caption += f"  ·  {gb(host)} in system RAM"
        if tiles["kv_host"] > 512 * MIB:
            caption += f"  ·  {gb(tiles['kv_host'])} of the KV cache in system RAM"
        total_vram = float(snap.get("vram_total") or 0)
        used_vram = float(snap.get("vram_used") or 0)
        shared_total = sum(float(p.get("shared_bytes") or 0)
                           for p in (snap.get("processes") or []))
        free = (total_vram - used_vram) if total_vram and used_vram else None
        if spill_state(shared_total, free, total_vram or None):
            caption += "  ·  ⚠ spilling out of VRAM"
        return tiles, caption

    def _owner_map(self, snap: dict) -> tuple[dict | None, str]:
        """The card broken up by owner when no model holds it.

        Every process over 500 MB is named in its own slice; the long tail
        is one grey "Other apps" block, so the row never ends in an anonymous
        remainder that reads as a second, unexplained category.
        """
        procs = [p for p in (snap.get("processes") or [])
                 if p.get("vram_bytes") or p.get("shared_bytes")]
        if not procs:
            return None, ""
        total_vram = float(snap.get("vram_total") or 0)
        system = self.last_payload.get("system") or {}
        tiles = owner_map_tiles(
            procs, vram_total=snap.get("vram_total"),
            vram_used=snap.get("vram_used"),
            ram_used=system.get("ram_used") or 0,
            ram_total=system.get("ram_total"))
        if not tiles:
            return None, ""
        used_vram = float(tiles.get("vram_used") or 0)
        caption = (f"{snap.get('gpu') or 'This card'}: {gb(used_vram)} of "
                   f"{gb(total_vram) if total_vram else '?'} VRAM in use")
        owners = [(p.get("name") or f"pid {p.get('pid')}",
                   float(p.get("vram_bytes") or 0)) for p in procs
                  if (p.get("vram_bytes") or 0) > 0]
        owners.sort(key=lambda item: item[1], reverse=True)
        shown = [item for item in owners if item[1] >= PROCESS_SLICE_FLOOR]
        if not shown and owners:
            shown = owners[:1]
        if shown:
            caption += "  ·  " + ", ".join(f"{name} {gb(size)}"
                                           for name, size in shown[:3])
            if len(shown) > 3:
                caption += f" +{len(shown) - 3} more"
        shared_total = sum(float(p.get("shared_bytes") or 0) for p in procs)
        if shared_total > 64 * MIB:
            caption += f"  ·  {gb(shared_total)} shared GPU memory"
        free = (total_vram - used_vram) if total_vram and used_vram else None
        if spill_state(shared_total, free, total_vram or None):
            caption += "  ·  ⚠ spilling out of VRAM"
        return tiles, caption

    def _update_vram_map(self) -> None:
        """Project the shared computation: one map, drawn the same on both tabs."""
        self.vram_map.set_map(self._vram_map_tiles, self._vram_map_caption)

    # -- process-table sorting ---------------------------------------------
    def _on_proc_header_clicked(self, col: int) -> None:
        """Sort the process table by ``col``; re-clicking a column flips it."""
        if col == self._sort_col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col
            # numeric columns open biggest-first; text columns A-Z
            self._sort_desc = col in (0, 3, 4, 5)
        self._update_sort_indicator()
        self._table_pids = None          # force a rebuild on the next update
        if getattr(self, "_view_snap", None) is not None:
            self._update_processes(self._view_snap)

    def _update_sort_indicator(self) -> None:
        """Show the sort column + direction in the header label."""
        arrow = " ▼" if self._sort_desc else " ▲"
        for i, base in enumerate(self._proc_headers):
            item = self.table.horizontalHeaderItem(i)
            if item is not None:
                item.setText(base + (arrow if i == self._sort_col else ""))

    def _proc_sort_key(self, proc: dict):
        """The value the table sorts by for the current sort column."""
        if self._sort_col == 6:
            return self._proc_detail(proc).lower()
        return proc_sort_key(proc, self._sort_col)

    def _update_processes(self, snap: dict) -> None:
        procs = list(snap.get("processes") or [])
        procs.sort(key=self._proc_sort_key, reverse=self._sort_desc)
        self._update_vram_map()
        used, total = self._memory_totals(snap, self._view_sensors)

        rows = procs[:40]
        pids = [proc.get("pid") for proc in rows]
        # the Windows process counters only refresh 2/s; repainting 40x7 cells at
        # 10 Hz bought nothing and made the table feel jittery
        now = time.monotonic()
        if (pids == getattr(self, "_table_pids", None)
                and now - getattr(self, "_table_ts", 0.0) < 0.35):
            return
        self._table_ts = now

        attributed = snap.get("attributed") or 0
        estimated = sum(1 for proc in procs if proc.get("vram_estimated"))
        rejected = sum(1 for proc in procs if proc.get("vram_unreliable"))
        note = ""
        if estimated:
            note += "   ·   per-process VRAM estimated from the card"
        if rejected:
            note += (f"   ·   {rejected} row{'s' if rejected != 1 else ''} rejected:"
                     " the driver reported more than the card holds")
        if not procs and used:
            note += "   ·   collecting per-process counters…"
        set_label_text(
            self.proc_caption,
            f"{len(procs)} process{'es' if len(procs) != 1 else ''} on this GPU   ·   "
            f"attributed {gb(attributed)} of {gb(used)} used"
            + (f"   ·   {min(len(procs), 40)} shown" if len(procs) > 40 else "")
            + note)

        selected = self._selected_proc()
        selected_pid = selected.get("pid") if selected else None
        rebuilt = pids != getattr(self, "_table_pids", None)
        self.table.blockSignals(True)
        self.table.setUpdatesEnabled(False)
        if rebuilt:
            self.table.setRowCount(len(rows))
        for row, proc in enumerate(rows):
            vram = proc.get("vram_bytes") or 0
            if proc.get("vram_unreliable"):
                # the driver's figure contradicted the card; a blank beats a lie
                vram_text = "--"
            elif proc.get("vram_estimated"):
                vram_text = "~" + human_mem(vram)
            else:
                vram_text = human_mem(vram)
            cells = [
                str(proc.get("pid", "")),
                proc.get("name") or "",
                proc.get("kind") or "",
                vram_text,
                human_mem(proc.get("shared_bytes")),
                pct(proc.get("gpu_pct"), 0) if proc.get("gpu_pct") is not None else "--",
                self._proc_detail(proc),
            ]
            for col, text in enumerate(cells):
                # same rows: mutate the existing items instead of recreating them
                # on every tick (that flickered badly above ~5 Hz)
                item = self.table.item(row, col)
                if item is None:
                    item = QTableWidgetItem(text)
                    if col in (0, 2, 3, 4, 5):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    if col in (0, 2):
                        item.setForeground(QColor(
                            kind_color(proc.get("kind")) if col == 2 else "#98a2b3"))
                    self.table.setItem(row, col, item)
                elif item.text() != text:
                    item.setText(text)
                if col == 1:
                    tip = [f"PID {proc.get('pid')}", proc.get("name") or ""]
                    if proc.get("committed_bytes"):
                        tip.append(f"committed {gb(proc.get('committed_bytes'))}")
                    if proc.get("paged_out_bytes"):
                        tip.append(f"paged out {gb(proc.get('paged_out_bytes'))}")
                    if proc.get("ports"):
                        tip.append("ports " + ", ".join(str(p) for p in proc["ports"]))
                    item.setToolTip("\n".join(tip))
                elif col == 3:
                    # reused cells keep their old tooltip, so clear it too
                    item.setToolTip(
                        "This driver reports more VRAM for this process than the\n"
                        "whole card holds, so the figure is not residency and is\n"
                        "left out of the totals."
                        if proc.get("vram_unreliable") else "")
                elif col == 6 and text:
                    item.setToolTip(text)
        self.table.setUpdatesEnabled(True)
        self._table_pids = pids
        self._rows = rows
        if selected_pid is not None and (rebuilt or not self.table.selectedItems()):
            for index, proc in enumerate(rows):
                if proc.get("pid") == selected_pid:
                    self.table.selectRow(index)
                    break
        self.table.blockSignals(False)
        self._on_proc_selected()

    def _selected_proc(self):
        model = self.table.selectionModel()
        if model is None:
            return None
        selected = model.selectedRows()
        if not selected:
            return None
        row = selected[0].row()
        rows_cache = getattr(self, "_rows", [])
        if 0 <= row < len(rows_cache):
            return rows_cache[row]
        return None

    def _on_proc_selected(self) -> None:
        proc = self._selected_proc()
        if not proc:
            set_label_text(
                self.proc_detail,
                "Click a row for its full breakdown · double-click an LLM row to open its model")
            return
        bits = [f"PID {proc.get('pid')}", proc.get("name") or "", f"{proc.get('kind')}"]
        if proc.get("vram_unreliable"):
            bits.append("dedicated unknown (the driver reports more than the card holds)")
        else:
            bits.append(f"dedicated {human_mem(proc.get('vram_bytes'))}")
        bits.append(f"shared GPU memory {human_mem(proc.get('shared_bytes'))}")
        if proc.get("committed_bytes"):
            bits.append(f"committed {human_mem(proc['committed_bytes'])}")
        if proc.get("paged_out_bytes"):
            bits.append(f"paged out {human_mem(proc['paged_out_bytes'])}")
        if proc.get("ports"):
            bits.append("ports " + ", ".join(str(port) for port in proc["ports"]))
        inside = (proc.get("inside") or "").strip()
        if inside:
            bits.append(inside)
        files = [os.path.basename(f.get("path") or "")
                 for f in (proc.get("model_files") or [])]
        files = [name for name in files if name]
        if files:
            bits.append(", ".join(files[:2]))
        set_label_text(self.proc_detail, "   ·   ".join(str(bit) for bit in bits if bit))

    def _on_proc_activated(self, row: int, _column: int) -> None:
        rows_cache = getattr(self, "_rows", [])
        if not (0 <= row < len(rows_cache)):
            return
        pid = rows_cache[row].get("pid")
        for proc in self._llm_procs:
            if proc.get("pid") == pid:
                self._llm_pin_pid = pid
                self._render_model(proc, self._view_snap)
                self.tabs.setCurrentWidget(self.model_page)
                return
        set_label_text(
            self.status_left,
            f"PID {pid} ({rows_cache[row].get('name')}) has no model attribution — "
            "Model and LLM Insights only apply to LLM processes")

    @staticmethod
    def _proc_detail(proc: dict) -> str:
        inside = (proc.get("inside") or "").strip()
        if inside:
            return inside
        files = proc.get("model_files") or []
        if files:
            names = [os.path.basename(f.get("path") or "") for f in files[:2]]
            return ", ".join(n for n in names if n)
        runtimes = proc.get("runtimes") or []
        return ", ".join(runtimes)

    # --------------------------------------------------------------- model
    def _update_model(self, snap: dict) -> None:
        procs = [p for p in (snap.get("processes") or []) if p.get("llm")]
        procs.sort(key=lambda p: (p.get("vram_bytes") or 0), reverse=True)

        signature = [(p.get("pid"), (p.get("llm") or {}).get("n_ctx")) for p in procs]
        if signature != getattr(self, "_llm_sig", None):
            self._llm_sig = signature
            log_event("llm view: " + (", ".join(f"{p.get('name')}({p.get('pid')})"
                                                for p in procs) or "none"))

        self._llm_procs = procs
        if not procs:
            self._llm_pin_pid = None
            set_label_text(self.model_title, "No model detected")
            set_label_text(
                self.model_sub,
                "GPU-Observe reads the command line, the loaded GGUF header and the LLM "
                "server's API to attribute VRAM to weights, KV cache and runtime. Start an "
                "LLM (LM Studio, llama.cpp, vLLM, …) and this tab fills in automatically.")
            for cell in self._model_cells.values():
                set_label_text(cell, "--")
            set_label_text(self.model_notes, "")
            return

        # The picker is gone: default to the process holding the most VRAM.
        # Double-clicking an LLM row in VRAM Insights pins that process until
        # it disappears.
        chosen = None
        if self._llm_pin_pid is not None:
            chosen = next((p for p in procs if p.get("pid") == self._llm_pin_pid), None)
            if chosen is None:
                self._llm_pin_pid = None
        self._render_model(chosen or procs[0], snap)

    def _render_model(self, proc: dict, snap: dict) -> None:
        llm = proc.get("llm") or {}
        models = llm.get("models") or []
        model = models[0] if models else {}
        model_name = model.get("name") or "Model"

        title = model.get("name") or self._proc_detail(proc) or proc.get("name") or "Model"
        if model.get("quant"):
            title = f"{title}  ·  {model['quant']}"
        set_label_text(self.model_title, title)

        sub_bits = []
        if model.get("label"):
            sub_bits.append(model["label"])
        sub_bits.append(f"PID {proc.get('pid')} · {proc.get('name')}")
        if proc.get("vram_bytes"):
            sub_bits.append(f"{gb(proc['vram_bytes'])} VRAM")
        if proc.get("shared_bytes"):
            sub_bits.append(f"{gb(proc['shared_bytes'])} shared GPU memory")
        set_label_text(self.model_sub, "   ·   ".join(sub_bits))

        # Placement needs the live occupancy, which the worker payload does not
        # carry: without it the whole reserved pool would count as used.
        live = self.last_payload.get("llm_live") or {}
        kv_per_token = llm.get("kv_bytes_per_token")
        tokens = live.get("tokens_cached")
        kv_used = (kv_per_token * tokens) if (kv_per_token and tokens) else None
        segments = llm_segments(llm, proc.get("vram_bytes"), proc.get("shared_bytes"),
                                kv_used_bytes=kv_used)
        vision = llm.get("vision") or {}
        vision_bytes = float(vision.get("bytes") or 0)
        text_bytes = float(vision.get("text_bytes") or model.get("size_bytes") or 0)
        draft = llm.get("draft") or {}
        draft_bytes = float(draft.get("size_bytes") or 0)
        draft_name = draft.get("name") or "Draft model"
        params = model.get("params")
        params_txt = f"{params / 1e9:.2f} B" if params else "--"
        kv = llm.get("kv_bytes_per_token")
        kv_txt = f"{kv / 1024:.1f} KiB/token" if kv else "--"
        server = llm.get("server") or {}
        server_port = server.get("port") if isinstance(server, dict) else None
        if server_port is None and proc.get("ports"):
            server_port = proc["ports"][0]
        ctx = llm.get("n_ctx")
        evidence = llm.get("server_source") or llm.get("log_source") or "process scan"

        cells = {
            "Architecture": model.get("arch") or "--",
            "Quantisation": model.get("quant") or "--",
            "Text weights": gb(text_bytes) if text_bytes else "--",
            "Vision": gb(vision_bytes) if vision_bytes else "--",
            "Draft": gb(draft_bytes) if draft_bytes else "--",
            "Parameters": params_txt,
            "Layers": str(model.get("layers") or "--"),
            "Context": f"{ctx:,}" if ctx else "--",
            "KV per token": kv_txt,
            "Server": f"port {server_port}" if server_port else "--",
            "Evidence": str(evidence),
        }
        for key, value in cells.items():
            set_label_text(self._model_cells[key], value)
        vision_cell = self._model_cells.get("Vision")
        if vision_cell is not None:
            vision_cell.setToolTip(
                (f"{vision.get('mmproj_name') or 'vision tensors'} · "
                 f"{vision.get('source')} · {gb(vision_bytes)}")
                if vision_bytes else "No vision encoder detected")
        draft_cell = self._model_cells.get("Draft")
        if draft_cell is not None:
            draft_cell.setToolTip(
                (f"{draft_name} · {draft.get('quant') or '?'} · "
                 f"{gb(draft_bytes)}")
                if draft_bytes else "No speculative draft model")

        notes = []
        if draft_bytes > 0:
            notes.append(f"draft {draft_name} {gb(draft_bytes)}"
                         + (f" ({draft.get('quant')})" if draft.get("quant") else ""))
        if vision_bytes > 0:
            source = vision.get("source")
            where = ("separate mmproj" if source == "mmproj"
                     else "inside the model")
            notes.append(f"vision encoder {gb(vision_bytes)} ({where})")
            if (llm.get("flags") or {}).get("no_mmproj_offload"):
                notes.append("vision encoder on the CPU "
                            f"({_mmproj_flag_name(llm.get('flags'))})")
        cpu_weights = sum(s["bytes"] for s in segments
                          if s.get("kind") in ("weights_cpu", "weights_host",
                                               "vision_cpu"))
        host_kv = sum(s["bytes"] for s in segments if s.get("kind") == "kv_host")
        if cpu_weights > 512 * MIB:
            notes.append(f"⚠ {gb(cpu_weights)} of {model_name} in system RAM")
        if host_kv > 512 * MIB:
            notes.append(f"⚠ {gb(host_kv)} of the KV cache is in system RAM")
        flags = llm.get("flags") or {}
        if flags.get("kv_offload") is False:
            notes.append("KV cache in system RAM (--no-kv-offload)")
        if flags.get("n_cpu_moe"):
            notes.append(f"{flags['n_cpu_moe']} MoE layers on CPU")
        for key in ("ctx", "ctk", "ctv", "n_gpu_layers", "n_batch",
                    "flash_attn", "tensor_split"):
            if flags.get(key) is not None:
                notes.append(f"{key}={flags[key]}")
        if llm.get("n_ctx") and model.get("ctx_train"):
            notes.append(f"trained ctx {model['ctx_train']:,}")
        notes.extend(str(note) for note in (llm.get("notes") or []))
        if proc.get("engine_unavailable_reason"):
            notes.append(proc["engine_unavailable_reason"])
        if snap.get("memory_note"):
            notes.append(str(snap["memory_note"]))
        set_label_text(self.model_notes, "   ·   ".join(notes))

    # --------------------------------------------------------------- LLM insights
    def _update_llm_insights(self, snap: dict) -> None:
        """Render live server state (probed from /slots) and the per-layer estimate."""
        procs = [p for p in (snap.get("processes") or []) if p.get("llm")]
        procs.sort(key=lambda p: (p.get("vram_bytes") or 0), reverse=True)

        if not procs:
            set_label_text(
                self.llm_caption,
                "No LLM process found on any GPU. Start a model (LM Studio, llama.cpp, vLLM) and "
                "this tab shows its KV-cache pool, token throughput and per-layer footprint.")
            for card in (self.llm_card_kv, self.llm_card_tokens, self.llm_card_gen,
                         self.llm_card_prompt, self.llm_card_slots):
                card.set("--", "")
            self.memory_map.set_map(None, "")
            self._llm_tiles = None
            self._llm_tiles_pid = None
            self._llm_tiles_caption = ""
            set_label_text(self.llm_notes, "")
            return

        proc = procs[0]
        inputs = self._llm_model_inputs(proc)
        live = self.last_payload.get("llm_live") or {}
        model_name = inputs["model_name"] or "Model"
        server = inputs["server"]
        flags = inputs["flags"]
        n_ctx = inputs["n_ctx"]
        kv_per_token = inputs["kv_per_token"]
        layers = inputs["layers"]
        vision = inputs["vision"]
        text_bytes = inputs["text_bytes"]
        vision_bytes = inputs["vision_bytes"]
        weights_bytes = inputs["weights_bytes"]
        kv_pool_bytes = inputs["kv_pool"]
        split = inputs["split"]
        kv_usage = inputs["kv_usage"]
        tokens_cached = inputs["tokens_cached"]
        llm = inputs["llm"]

        gen = live.get("gen_tok_s") or server.get("gen_tok_s")
        prompt = live.get("prompt_tok_s") or server.get("prompt_tok_s")
        slots_busy = live.get("slots_busy")
        if slots_busy is None:
            slots_busy = server.get("slots_busy")
        slots_total = live.get("slots_total") or server.get("slots_total")
        running = live.get("requests_running")
        if running is None:
            running = server.get("requests_running")
        prefix = live.get("prefix_cache_pct")

        bits = []
        if server.get("kind"):
            bits.append(str(server["kind"]))
        if server.get("url"):
            bits.append(str(server["url"]))
        if inputs["model_name"]:
            bits.append(inputs["model_name"])
        if n_ctx:
            bits.append(f"ctx {n_ctx:,}")
        if kv_per_token:
            dtype = flags.get("ctk") or flags.get("ctv")
            bits.append(f"KV {kv_per_token / 1024:.0f} KiB/token" + (f" ({dtype})" if dtype else ""))
        if layers:
            bits.append(f"{layers} layers")
        bits.append("live via /slots" if live.get("source") else "server reports no live gauges")
        set_label_text(self.llm_caption, "   ·   ".join(bits))

        kv_sub = f"of {gb(kv_pool_bytes)} pool" if kv_pool_bytes else "pool size unknown"
        if prefix is not None:
            kv_sub += f"   ·   prefix cache {prefix:.0f}%"
        self.llm_card_kv.set(pct(kv_usage, 1), kv_sub)

        self.llm_card_tokens.set(
            f"{int(tokens_cached):,}" if tokens_cached is not None else "--",
            f"of {n_ctx:,} tokens" if n_ctx else "not reported",
        )
        reachable = bool(live.get("source"))
        if gen:
            self.llm_card_gen.set(f"{gen:.1f} tok/s", "decode phase")
        else:
            self.llm_card_gen.set("idle" if reachable else "--",
                                  "decode phase" if reachable else "no live gauges")
        if prompt:
            self.llm_card_prompt.set(f"{prompt:.0f} tok/s", "prefill phase")
        else:
            self.llm_card_prompt.set("idle" if reachable else "--",
                                     "prefill phase" if reachable else "no live gauges")
        busy_txt = "--" if slots_busy is None else f"{slots_busy:g}"
        total_txt = "--" if not slots_total else f"{slots_total:g}"
        slot_sub = "busy / total"
        if running is not None:
            slot_sub += f"   ·   {running:g} running"
        self.llm_card_slots.set(f"{busy_txt} / {total_txt}", slot_sub)

        # when the server is live but idle, record 0 so the timeline stays continuous
        idle_zero = 0.0 if reachable else None
        self.kv_util_chart.push(kv_usage)
        self.gen_tok_chart.push(gen if gen is not None else idle_zero)
        self.prompt_tok_chart.push(prompt if prompt is not None else idle_zero)

        kv_offload = flags.get("kv_offload", True)
        tiles = None

        if layers and (weights_bytes or kv_pool_bytes):
            # One computation, projected: this tab draws the same tiles and the
            # same caption as VRAM Insights whenever the model is that map's
            # subject. When it is not (a game outgrew the model), the model's
            # own map is built here from the same builder - not from a second
            # placement model that can drift from the first.
            tiles, caption = self._llm_map_tiles, self._llm_map_caption
            if not tiles:
                tiles, caption = self._model_map(proc, snap)
            self.memory_map.set_map(tiles, caption, layers=int(layers))
        else:
            self.memory_map.set_map(None, "")

        notes = []
        if live.get("error"):
            notes.append("⚠ " + str(live["error"]))
        if kv_offload is False:
            notes.append("KV cache on CPU (--no-kv-offload)")
        if vision_bytes > 0:
            source = vision.get("source")
            where = ("separate mmproj" if source == "mmproj"
                     else "inside the model")
            notes.append(f"vision encoder {gb(vision_bytes)} ({where})")
            if flags.get("no_mmproj_offload"):
                notes.append("vision encoder runs on the CPU "
                            f"({_mmproj_flag_name(flags)})")
        if flags.get("cpu_moe"):
            notes.append("all MoE expert weights on the CPU (--cpu-moe)")
        if flags.get("n_cpu_ffn"):
            notes.append(f"dense FFN of the first {flags['n_cpu_ffn']} layers "
                         "on the CPU (--n-cpu-ffn)")
        if flags.get("override_tensor"):
            notes.append(f"tensor overrides: {flags['override_tensor']} "
                         "(--override-tensor)")
        evidence = placement_mod.describe(inputs.get("report"),
                                          self._view_card_index())
        if evidence:
            notes.append("llama.cpp load report: " + evidence)
        elif inputs.get("plan"):
            plan = inputs["plan"]
            notes.append(f"GGUF layer plan: {plan['layers_gpu']}/"
                         f"{plan['layers_total']} layers, "
                         f"{gb(plan['gpu'])} of weights on the card")
        if split["known"] and split["cpu"] and text_bytes and layers:
            spilled = (text_bytes / layers) * split["cpu"]
            if split.get("estimated"):
                notes.append(f"⚠ ≈{split['cpu']} of {split['total']} layers run on the CPU "
                             f"(estimated from VRAM) — ~{gb(spilled)} of {model_name} "
                             "live in system memory")
            else:
                notes.append(f"⚠ {split['cpu']} of {split['total']} layers run on the CPU "
                             f"— ~{gb(spilled)} of {model_name} live in system memory")
        shared = proc.get("shared_bytes") or 0
        measured_kv_host = float((tiles or {}).get("kv_host") or 0)
        if shared > 512 * MIB:
            note = f"⚠ {gb(shared)} of GPU memory is backed by system RAM"
            if measured_kv_host > 512 * MIB:
                note += f" ({gb(measured_kv_host)} of it is the KV cache)"
            notes.append(note)
        # Do not warn from the theoretical 'KV pool does not fit' overflow:
        # untouched pool pages cost no RAM, and the driver's shared counter is
        # the fact. The map already draws any measured host-backed cache.
        notes.extend(str(note) for note in (llm.get("notes") or []))
        set_label_text(self.llm_notes, "   ·   ".join(notes))

    # ------------------------------------------------------------- closing
    def closeEvent(self, event) -> None:  # noqa: N802
        """Stop threads *and* the sensor helper: the collector's teardown can
        take seconds, so the helper is stopped directly, not via the worker."""
        log_event("window closing")
        save_window_geometry(self)      # a resize survives the next launch
        download = getattr(self, "_update_download", None)
        if download is not None and download.isRunning():
            download.cancel()
            download.wait(3000)
        try:
            self.worker.stop()
            self.worker.stop_helper()
            self.worker.wait(8000)
        finally:
            super().closeEvent(event)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="GPU-Observe — live GPU observability.")
    ap.add_argument("--gpu", type=int, default=None,
                    help="show only this adapter (default: every GPU combined)")
    ap.add_argument("-i", "--interval", type=float, default=None,
                    help="sampling interval in seconds (default: last used, else "
                         f"{DEFAULT_INTERVAL:g}; minimum 0.1)")
    ap.add_argument("--once", action="store_true", help="print one sample as JSON and exit (no window)")
    ap.add_argument("--shot", metavar="PATH",
                    help="save a PNG of the window to PATH after a few seconds, then exit")
    ap.add_argument("--tab", type=int, default=0,
                    help="tab to show with --shot: 0 info, 1 vram insights, 2 llm insights")
    ap.add_argument("--shot-delay", type=float, default=4.0,
                    help="seconds to wait before --shot (default 4)")
    ap.add_argument("--out", metavar="PATH",
                    help="with --once: write the JSON snapshot to PATH")
    ap.add_argument("--no-nvidia", action="store_true",
                    help="ignore nvidia-smi and use the bundled sensor helper "
                         "(AMD/Intel machines, or support diagnostics)")
    return ap.parse_args(argv)


def print_once(gpu_index: int = 0, out_path: str | None = None) -> int:
    """Headless sanity check: one helper sample plus the vendor CLI, no GUI."""
    nvidia = modules.sampler_for("nvidia")
    smi = nvidia() if nvidia is not None else None
    host = SystemSampler()
    collector = SensorHost(DEFAULT_INTERVAL)
    collector.start()

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and not (collector.gpus and collector.proc_rows
                                               and collector.adapters_payload):
        time.sleep(0.2)

    live = {}
    for rows in (collector.proc_rows or {}).values():
        for row in rows:
            info = llm_process_info(row.get("pid") or 0)
            url = (info.get("server") or {}).get("url")
            if not url:
                ports = listening_ports(row.get("pid") or 0)
                url = "http://127.0.0.1:" + str(ports[0]) if ports else None
            if not url:
                continue
            probe = LlmProbe(url, find_api_key(row["pid"]))
            probe.start()
            wait_until = time.monotonic() + 3.0
            while time.monotonic() < wait_until and probe.source is None:
                time.sleep(0.2)
            probe.stop()
            probe.wait(1500)
            live = dict(probe.latest)
            break
        if live:
            break

    payload = {
        "gpus": collector.gpus,
        "adapters": collector.adapters_payload,
        "adapter_memory": collector.adapter_memory,
        "processes": collector.proc_rows,
        "sensors": smi.query(gpu_index) if smi is not None else {},
        "system": host.sample(),
        "llm_live": live,
    }
    collector.stop()
    collector.wait(3000)

    text = json.dumps(payload, indent=2, default=str)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as handle:
            handle.write(text)
        print("wrote " + out_path)
    else:
        print(text)
    return 0


def require_64bit(show_dialog: bool = True) -> bool:
    """The shipped app is x64-only: the helper's LibreHardwareMonitor build is
    PE32+ and cannot load in a 32-bit process.

    Source runs are only warned (a 32-bit interpreter just gets no sensors); a
    packaged build that ends up 32-bit is a packaging bug and refuses to start.
    """
    if struct.calcsize("P") == 8:
        return True
    text = (f"{APP_NAME} requires 64-bit Python: the sensor helper and its "
            "LibreHardwareMonitor build are x64-only.")
    log_event(f"32-bit interpreter detected ({sys.version.split()[0]})")
    if not getattr(sys, "frozen", False):
        try:
            sys.stderr.write("warning: " + text + "\n")
        except Exception:
            pass
        return True
    if not show_dialog:            # --once: fail fast instead of blocking
        return False
    try:
        from PyQt6.QtWidgets import QMessageBox
        if QApplication.instance() is None:
            QApplication([])
        QMessageBox.critical(None, APP_NAME, text)
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Updates (GitHub Releases)
# ---------------------------------------------------------------------------

def version_tuple(text: str) -> tuple:
    """'v0.3.1' / '0.3.1-beta' -> (0, 3, 1); anything unusable -> (0,)."""
    numbers = re.findall(r"\d+", str(text or ""))
    return tuple(int(part) for part in numbers[:3]) or (0,)


def is_newer(latest: str, current: str = VERSION_FULL) -> bool:
    return version_tuple(latest) > version_tuple(current)


def pick_update_asset(release: dict) -> dict | None:
    """The portable app the release attached, if there is one.

    New releases name it with the version (`GPU-Observe-1.1.28.exe`); the old
    unversioned `GPU-Observe.exe` is only a fallback for earlier releases. The
    installer (`...-Setup.exe`) is never an update: copying an installer over
    the running app would leave nothing to launch.
    """
    assets = [asset for asset in (release or {}).get("assets") or []
              if isinstance(asset, dict)]
    for asset in assets:
        name = str(asset.get("name") or "")
        if (name.startswith(UPDATE_ASSET_PREFIX) and name.endswith(".exe")
                and "-Setup" not in name):
            return asset
    for asset in assets:
        if asset.get("name") == UPDATE_ASSET:
            return asset
    return None


def fetch_latest_release(repo: str = GITHUB_REPO, timeout: float = 6.0) -> dict:
    request = urllib.request.Request(
        UPDATE_API.format(repo=repo),
        headers={"User-Agent": f"{APP_NAME}/{VERSION_FULL}",
                 "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


class UpdateCancelled(Exception):
    """Raised when the user cancels a download."""


def download_asset(url: str, target: str, progress=None, timeout: float = 30.0,
                   cancelled=None) -> None:
    """Stream a release asset to *target*; refuses anything that is not the app.

    ``cancelled`` is polled between chunks so the progress dialog's Cancel
    button can stop a slow download instead of waiting it out.
    """
    request = urllib.request.Request(
        url, headers={"User-Agent": f"{APP_NAME}/{VERSION_FULL}"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with open(target, "wb") as handle:
            while True:
                if cancelled is not None and cancelled():
                    raise UpdateCancelled()
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if progress is not None and total:
                    progress(min(100, done * 100 // total))
    if os.path.getsize(target) < 5 * 1024 * 1024:
        raise ValueError("downloaded file is too small to be the app")


class UpdateCheck(QThread):
    """One GitHub API call, off the UI thread."""

    found = pyqtSignal(dict)
    nothing = pyqtSignal(str)

    def run(self) -> None:  # noqa: D401
        log_event(f"update: checking {GITHUB_REPO}")
        try:
            release = fetch_latest_release()
        except Exception as exc:
            log_event(f"update: check failed ({type(exc).__name__}: {exc})")
            self.nothing.emit("")
            return
        tag = str(release.get("tag_name") or "")
        if is_newer(tag):
            log_event(f"update: {tag} available (running {VERSION_FULL})")
            self.found.emit(release)
        else:
            log_event(f"update: up to date (latest {tag or '?'})")
            self.nothing.emit(tag)


class UpdateDownload(QThread):
    """Download the release EXE into %TEMP% and report where it landed."""

    progress = pyqtSignal(int)
    done = pyqtSignal(str)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, url: str, parent=None) -> None:
        super().__init__(parent)
        self.url = url
        self._stop = threading.Event()

    def cancel(self) -> None:
        self._stop.set()

    def run(self) -> None:  # noqa: D401
        target = os.path.join(tempfile.gettempdir(), "GPU-Observe-update.exe")
        try:
            download_asset(self.url, target, self.progress.emit,
                           cancelled=self._stop.is_set)
        except UpdateCancelled:
            try:
                os.remove(target)
            except OSError:
                pass
            log_event("update: download cancelled")
            self.cancelled.emit()
            return
        except Exception as exc:
            log_event(f"update: download failed ({type(exc).__name__}: {exc})")
            self.failed.emit(str(exc))
            return
        log_event(f"update: downloaded to {target}")
        self.done.emit(target)


SWAP_SCRIPT = r"""param([int]$ProcessId, [string]$Source, [string]$Target)
# Never let the new process inherit the old PyInstaller extraction folder:
# a one-file build reuses `_PYI_APPLICATION_HOME_DIR`/`_MEIPASS2`, then the
# old bootloader deletes it.
Remove-Item Env:_MEIPASS2 -ErrorAction SilentlyContinue
Remove-Item Env:_PYI_APPLICATION_HOME_DIR -ErrorAction SilentlyContinue
Remove-Item Env:_PYI_PARENT_PROCESS_LEVEL -ErrorAction SilentlyContinue
Remove-Item Env:_PYI_ARCHIVE_FILE -ErrorAction SilentlyContinue
# Windows locks a running exe: show an "updating" window first, then wait for
# the old process to exit, swap the binary, relaunch it and close the window.
# ASCII only: Windows PowerShell 5.1 reads this UTF-8 file as ANSI.
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$form = New-Object System.Windows.Forms.Form
$form.Text = 'GPU Observe'
$form.ClientSize = New-Object System.Drawing.Size -ArgumentList 400, 118
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.ShowInTaskbar = $true
$form.TopMost = $true
try { $form.Icon = [System.Drawing.Icon]::ExtractAssociatedIcon($Target) } catch {}

$title = New-Object System.Windows.Forms.Label
$title.Text = 'Installing GPU Observe update...'
$title.Font = New-Object System.Drawing.Font -ArgumentList 'Segoe UI', 10, ([System.Drawing.FontStyle]::Bold)
$title.TextAlign = 'MiddleCenter'
$title.SetBounds(12, 14, 376, 24)

$status = New-Object System.Windows.Forms.Label
$status.Text = 'Waiting for GPU Observe to close...'
$status.Font = New-Object System.Drawing.Font -ArgumentList 'Segoe UI', 9
$status.TextAlign = 'MiddleCenter'
$status.SetBounds(12, 44, 376, 20)

$bar = New-Object System.Windows.Forms.ProgressBar
$bar.Style = [System.Windows.Forms.ProgressBarStyle]::Continuous
$bar.Minimum = 0
$bar.Maximum = 100
$bar.Value = 5
$bar.SetBounds(12, 74, 376, 18)

$form.Controls.Add($title)
$form.Controls.Add($status)
$form.Controls.Add($bar)
$form.Show()
[System.Windows.Forms.Application]::DoEvents()
$started = Get-Date

function Pump([int]$Milliseconds) {
    $end = (Get-Date).AddMilliseconds($Milliseconds)
    while ((Get-Date) -lt $end) {
        Start-Sleep -Milliseconds 25
        [System.Windows.Forms.Application]::DoEvents()
    }
}

function Step([int]$Value, [string]$Text) {
    $bar.Value = [Math]::Max(0, [Math]::Min(100, $Value))
    $status.Text = $Text
    [System.Windows.Forms.Application]::DoEvents()
}

$log = Join-Path $env:TEMP 'gpu-observe-update.log'
Add-Content -LiteralPath $log -Value ("{0} update: waiting for process {1}" -f (Get-Date -Format o), $ProcessId)
$deadline = (Get-Date).AddSeconds(30)
$value = 5
while ((Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) {
    Start-Sleep -Milliseconds 100
    if ($value -lt 45) {
        $value += 1
        $bar.Value = $value
    }
    [System.Windows.Forms.Application]::DoEvents()
}
Step 55 'Copying the new build...'
Pump 250
try {
    Copy-Item -LiteralPath $Source -Destination $Target -Force
    Add-Content -LiteralPath $log -Value ("{0} update: copied new build" -f (Get-Date -Format o))
    Step 90 'Restarting GPU Observe...'
    Pump 250
    Start-Process -FilePath $Target
    Add-Content -LiteralPath $log -Value ("{0} update: relaunched" -f (Get-Date -Format o))
    Step 100 'Done - GPU Observe is reopening...'
    Pump 300
} catch {
    Add-Content -LiteralPath $log -Value ("{0} update failed: {1}" -f (Get-Date -Format o), $_.Exception.Message)
    Step 100 'Update failed'
    [System.Windows.Forms.MessageBox]::Show(
        "The update could not be installed.`n`n" + $_.Exception.Message + "`n`nLog: " + $log,
        'GPU Observe',
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Error) | Out-Null
} finally {
    # Keep the window up long enough that the stages are actually visible.
    $elapsed = ((Get-Date) - $started).TotalMilliseconds
    if ($elapsed -lt 1200) {
        Pump ([int](1200 - $elapsed))
    }
    $form.Close()
}
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""


UPDATE_ENV_DROP = frozenset({"_MEIPASS2"})


def clean_update_env(environ=None) -> dict:
    """Drop PyInstaller's extraction variables before relaunching the new build.

    A one-file build exports ``_PYI_APPLICATION_HOME_DIR`` (the ``_MEI…``
    folder it extracted to), ``_PYI_PARENT_PROCESS_LEVEL`` and, on older
    bootloaders, ``_MEIPASS2`` to its children. If the updater passes them on,
    the new bootloader reuses the old process's folder instead of extracting;
    the old bootloader then deletes that folder and the new app dies with
    "Failed to load Python DLL ... python313.dll".
    """
    source = os.environ if environ is None else environ
    return {key: value for key, value in source.items()
            if key.upper() not in UPDATE_ENV_DROP
            and not key.upper().startswith("_PYI_")}


def install_update(new_exe: str) -> bool:
    """Swap the running EXE for *new_exe* once this process exits.

    The replacement cannot happen in-process (the binary is locked), so a
    detached PowerShell script shows a small "installing update" window, waits
    for our PID, copies the new build over the old one, relaunches it and
    deletes itself. Returns False for a source run.
    """
    if not getattr(sys, "frozen", False):
        return False
    script_path = os.path.join(tempfile.gettempdir(), "gpu-observe-update.ps1")
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(SWAP_SCRIPT)
    subprocess.Popen(
        ["powershell", "-NoProfile", "-Sta", "-ExecutionPolicy", "Bypass",
         "-File", script_path,
         "-ProcessId", str(os.getpid()),
         "-Source", new_exe, "-Target", sys.executable],
        creationflags=NO_WINDOW, close_fds=True, env=clean_update_env())
    return True


def main(argv: list[str] | None = None) -> int:
    install_crash_handler()
    install_qt_logging()
    args = parse_args(argv)
    log_event(f"start {APP_NAME} {VERSION_FULL} python={sys.version.split()[0]} "
              f"frozen={getattr(sys, 'frozen', False)} build={build_stamp()}")
    if not require_64bit(show_dialog=not args.once):
        return 2
    if args.no_nvidia:
        # force the AMD/Intel fallback path (support diagnostics on NVIDIA boxes)
        os.environ["GPUTASKMAN_GUI_NO_NVIDIA"] = "1"
    if args.once:
        return print_once(args.gpu or 0, args.out)

    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    icon = icon_path()
    if icon:
        app.setWindowIcon(QIcon(icon))
    app.setFont(QFont("Segoe UI", 9))
    try:
        window = MainWindow(args.gpu, args.interval, quiet=bool(args.shot))
    except SingleInstanceError:
        if args.shot:
            print("GPU-Observe is already running; close it before --shot.",
                  file=sys.stderr)
        return 0
    window.headless = bool(args.shot)      # no update prompt in screenshot runs
    app.aboutToQuit.connect(lambda: log_event("event loop finished"))
    window.show()

    if args.shot:
        def grab() -> None:
            if 0 <= args.tab < window.tabs.count():
                window.tabs.setCurrentIndex(args.tab)
                QApplication.processEvents()

            def save() -> None:
                window.grab().save(args.shot)
                print(f"saved {args.shot}")
                window.close()
                QApplication.quit()

            QTimer.singleShot(700, save)

        QTimer.singleShot(int(max(0.5, args.shot_delay) * 1000), grab)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
