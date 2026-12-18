"""The memory map: what runs where, in VRAM and in system RAM.

This is the module behind the two capacity bars (LLM Insights / VRAM Insights):
it takes the facts about a model - the GGUF header (``modules.gguf``), the
server's command line (``modules.servers``), llama.cpp's own load report
(``modules.placement``) - and the *measured* counters (the driver's per-process
Local/Non-Local Usage, the card's own usage, the machine's RAM), and turns them
into the tile dictionaries the UI draws: the model's split across the card and
the machine, the whole-card map broken up by owner process, and the spill
alarm.

The split itself is **one rule with no priority** (see AGENTS.md, *Placement:
the rules*): the KV cache in use is resident at its in-use size and the weights
take the rest; a cache at least as large as the whole card shares it in
proportion. ``tests/test_placement_invariants.py`` sweeps the input space
against the six invariants - if a change makes one fail, the change is wrong.
"""

from __future__ import annotations

from .base import MIB

# Display unit (the charts divide by this); MIB - the unit the vendor CLIs
# report memory in - lives in modules/base.py, shared with the samplers.
GIB = float(1 << 30)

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

def frame_share(resident, server_total) -> float:
    """This card's measured share of a server-wide total (1.0 = the whole thing).

    One process's VRAM spans every card the model is on. ``/slots`` reports the
    KV cache in use for the *server*, and the GGUF layer plan is the server's
    too, while a process row's ``vram_bytes`` / ``shared_bytes`` are one
    adapter's. Every server-wide figure must go through this before it can be
    drawn on a single card's map.

    Skipping it on the cache alone is what put the *other* card's KV on this
    card's SYSTEM RAM row: ``kv_host = kv_used - kv_vram`` mixed a server-wide
    total with a card-local slice, and the leftover - a resident allocation on
    the other GPU - was capped only by this card's measured host block, which
    the model and the mmproj were actually using.
    """
    resident = max(0.0, float(resident or 0.0))
    server_total = max(0.0, float(server_total or 0.0))
    if server_total <= 0.0 or resident >= server_total:
        return 1.0
    return resident / server_total


def frame_kv(kv_used, resident, server_total, kv_buffer=None):
    """The KV cache in use on one card, and the cache plan for its map.

    ``kv_used`` (from ``/slots``) and ``kv_buffer`` (the load report's per-device
    KV buffer size) describe the server. ``resident`` is this card's measured
    block and ``server_total`` the process's resident total across every card.
    Both outputs are this frame's, ready for ``measured_model_tiles``.
    """
    share = frame_share(resident, server_total)
    used = max(0.0, float(kv_used or 0.0)) * share
    if kv_buffer is None:
        return used, used
    return used, min(used, max(0.0, float(kv_buffer)))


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

def gb(value, digits: int = 2) -> str:
    if value is None:
        return "--"
    return f"{value / GIB:.{digits}f} GB"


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

