"""GGUF file parsing: the header, the tensor table, and what they mean.

One pass over the file answers every question the app has about a model file:
architecture, layer count, context length, quant, the per-layer byte sums that
turn ``-ngl N`` into exact GPU bytes (modules/placement.plan_from_gguf), the
vision-tensor share, and the MoE expert share. Tensor *data* is never read -
only shapes and metadata - and parses are memoised per (path, mtime, size)
because the live poller re-inspects processes every few seconds.

The MoE/vision predicates live here rather than in a separate module: they are
name filters applied to the same tensor iteration, not a second parser. The
policy layer (what those bytes mean for GPU vs RAM placement) is
``modules/placement.py`` and the memory map; this module only reports facts
about the file.
"""

from __future__ import annotations

import os
import struct

GGML_TYPE_NAMES = {
    0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 6: "Q5_0", 7: "Q5_1", 8: "Q8_0",
    9: "Q8_1", 10: "Q2_K", 11: "Q3_K", 12: "Q4_K", 13: "Q5_K", 14: "Q6_K",
    15: "Q8_K", 16: "IQ2_XXS", 17: "IQ2_XS", 18: "IQ3_XXS", 19: "IQ1_S",
    20: "IQ4_NL", 21: "IQ3_S", 22: "IQ2_S", 23: "IQ4_XS", 24: "I8",
    25: "I16", 26: "I32", 27: "I64", 28: "F64", 29: "IQ1_M", 30: "BF16",
}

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


def _layer_list(value) -> list:
    """A GGUF metadata value as a flat per-layer list (scalars stay 1-element).

    ``head_count_kv``, ``sliding_window_pattern``, ``recurrent_layers`` and
    friends are legal *arrays* on hybrid architectures - gemma4 stores them per
    layer, qwen4exp too. The KV estimate needs every layer's own geometry, so
    these are kept intact; a plain scalar becomes a 1-element list.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [int(item) for item in value
                if isinstance(item, (int, float, bool))]
    try:
        return [int(value)]
    except (TypeError, ValueError):
        return []


def read_gguf(path: str) -> dict:
    """Read a GGUF header (metadata + tensor shapes, not the weights).

    The metadata block is walked in full: tokenizer vocabularies and merge
    tables hold hundreds of thousands of entries, and every byte has to be
    consumed or the following fields desynchronise. Only the first elements
    of a huge array are kept. Results are memoised per (path, mtime, size)
    because the live poller re-inspects processes every few seconds.
    """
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
        # Per-layer geometry, kept as lists: hybrid architectures mix
        # full-attention / sliding-window / recurrent layers, and the KV
        # estimate needs each layer's own numbers, not the max of an array.
        "head_count_kv_per_layer": _layer_list(
            meta.get(prefix + "attention.head_count_kv")),
        "sliding_window": _layer_list(
            meta.get(prefix + "attention.sliding_window")),
        "sliding_window_pattern": _layer_list(
            meta.get(prefix + "attention.sliding_window_pattern")),
        "recurrent_layers": _layer_list(
            meta.get(prefix + "attention.recurrent_layers")),
        "compress_ratios": _layer_list(
            meta.get(prefix + "attention.compress_ratios")),
        "key_length_swa": _layer_list(
            meta.get(prefix + "attention.key_length_swa")),
        "value_length_swa": _layer_list(
            meta.get(prefix + "attention.value_length_swa")),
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



_GGML_ELEMENT_BYTES = {
    "f32": 4.0, "f16": 2.0, "bf16": 2.0,
    "q8_0": 34 / 32, "q5_1": 24 / 32, "q5_0": 22 / 32,
    "q4_1": 20 / 32, "q4_0": 18 / 32, "iq4_nl": 18 / 32,
}


def _kv_element_bytes(cache_type) -> float:
    """Bytes per KV element for a llama.cpp cache type (f16 when unknown)."""
    return _GGML_ELEMENT_BYTES.get(str(cache_type or "f16").lower(), 2.0)


def estimate_kv_bytes_per_token(model: dict, flags: dict) -> float | None:
    """KV-cache bytes per token from GGUF geometry and the cache dtype flags.

    Sums each layer's own cache rather than one flat figure: hybrid
    architectures mix full-attention, sliding-window and recurrent layers, and
    a flat ``layers x max(heads)`` formula over-counted a big MoE by up to
    23x (gemma4: 480 KiB/token claimed, ~20 real). Per-layer arrays are read
    from ``read_gguf`` (head_count_kv, sliding_window_pattern,
    recurrent_layers, compress_ratios, *_swa); a scalar metadata value still
    applies to every layer, so plain models keep the old formula exactly.
    """
    heads = _scalar_int(model.get("heads"))
    embedding = _scalar_int(model.get("embedding"))
    layers = _scalar_int(model.get("layers"))
    if not (heads and layers and embedding):
        return None
    head_dim = embedding // heads
    key_dim = _scalar_int(model.get("key_length")) or head_dim
    value_dim = _scalar_int(model.get("value_length")) or head_dim
    ctk = _kv_element_bytes(flags.get("ctk"))
    ctv = _kv_element_bytes(flags.get("ctv"))
    kv_heads_arr = _layer_list(model.get("head_count_kv_per_layer")) \
        or _layer_list(model.get("kv_heads"))
    # A sliding window is one scalar per model (gemma4); the pattern says which
    # layers honour it. A recurrent layer carries no attention cache at all.
    window = _scalar_int(model.get("sliding_window"))
    pattern = _layer_list(model.get("sliding_window_pattern"))
    recurrent = _layer_list(model.get("recurrent_layers"))
    compress = _layer_list(model.get("compress_ratios"))
    key_swa = _scalar_int(model.get("key_length_swa"))
    value_swa = _scalar_int(model.get("value_length_swa"))

    def entry(arr, index: int):
        """This layer's value: its own entry, or the scalar for all layers."""
        if not arr:
            return None
        if len(arr) == 1:
            return arr[0]
        return arr[index % len(arr)] if index < len(arr) else arr[-1]

    total = 0.0
    for index in range(layers):
        # A recurrent layer carries no attention cache at all (qwen4exp: 30 of
        # 41 layers are linear-attention); charging them inflated the pool ~8x.
        if entry(recurrent, index):
            continue
        heads_i = entry(kv_heads_arr, index)
        if not heads_i:
            heads_i = heads
        # A windowed layer's cache stops growing past its window; the per-token
        # figure is charged at the window size, the caller clamps the tokens.
        windowed = bool(pattern) and bool(entry(pattern, index)) and window > 0
        key_i = key_swa or key_dim if windowed else key_dim
        value_i = value_swa or value_dim if windowed else value_dim
        layer_bytes = heads_i * (key_i * ctk + value_i * ctv)
        # A compress ratio divides the cache of the layers that carry one.
        ratio = entry(compress, index)
        if ratio and ratio > 1:
            layer_bytes = layer_bytes / ratio
        total += layer_bytes
    return total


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
