"""Tests for GPU-Observe's pure logic.

Everything here runs without a GPU, a driver, or a running LLM server:
formatting, name normalisation, the GGUF header reader, KV-cache maths and
the sensor-source labels.

    python -m pytest tests -q
"""

from __future__ import annotations

import collections
import re
import struct
from pathlib import Path

import pytest

import gpu_observe
import modules
import modules.gguf as gguf_mod
import modules.servers as servers_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# GGUF helpers - build real v3 headers in memory
# ---------------------------------------------------------------------------

def _s(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _kv(key: str, kind: int, payload: bytes) -> bytes:
    return _s(key) + struct.pack("<I", kind) + payload


def _kv_str(key: str, value: str) -> bytes:
    return _kv(key, 8, _s(value))


def _kv_u32(key: str, value: int) -> bytes:
    return _kv(key, 4, struct.pack("<I", value))


def _kv_arr_str(key: str, values: list[str]) -> bytes:
    payload = struct.pack("<I", 8) + struct.pack("<Q", len(values))
    payload += b"".join(_s(value) for value in values)
    return _kv(key, 9, payload)


def _gguf(entries: list[bytes], tensors=()) -> bytes:
    data = b"GGUF" + struct.pack("<I", 3)
    data += struct.pack("<Q", len(tensors)) + struct.pack("<Q", len(entries))
    data += b"".join(entries)
    for name, dims, tensor_type in tensors:
        data += _s(name) + struct.pack("<I", len(dims))
        data += b"".join(struct.pack("<Q", dim) for dim in dims)
        data += struct.pack("<I", tensor_type) + struct.pack("<Q", 0)
    return data


def _write(tmp_path, content: bytes):
    path = tmp_path / "model.gguf"
    path.write_bytes(content)
    return str(path)


def _base_entries() -> list[bytes]:
    return [
        _kv_str("general.architecture", "llama"),
        _kv_str("general.name", "Test Model"),
        _kv_u32("llama.block_count", 4),
        _kv_u32("llama.context_length", 8192),
        _kv_u32("llama.embedding_length", 256),
        _kv_u32("llama.attention.head_count", 8),
        _kv_u32("llama.attention.head_count_kv", 2),
    ]


# ---------------------------------------------------------------------------
# CLI + formatting
# ---------------------------------------------------------------------------

def test_cli_parsing():
    args = gpu_observe.parse_args(["--gpu", "1", "--interval", "0.25"])
    assert args.gpu == 1 and args.interval == 0.25

    args = gpu_observe.parse_args(["--once", "--out", "snap.json"])
    assert args.once is True and args.out == "snap.json"

    args = gpu_observe.parse_args(["--shot", "t.png", "--tab", "2"])
    assert args.shot == "t.png" and args.tab == 2

    args = gpu_observe.parse_args([])
    assert args.gpu is None and args.interval is None and args.once is False


def test_interval_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_observe, "app_dir", lambda: str(tmp_path))
    monkeypatch.setattr(gpu_observe, "_SETTINGS", None)
    assert gpu_observe.load_saved_interval() is None
    gpu_observe.save_interval(0.25)
    assert gpu_observe.load_saved_interval() == 0.25


def test_default_interval_is_a_quarter_second():
    # The dropdown offers 0.1 / 0.25 / 0.5 / 1 / 2 / 5 s; 0.25 is the start.
    assert gpu_observe.DEFAULT_INTERVAL == 0.25
    assert 0.1 <= gpu_observe.DEFAULT_INTERVAL <= 5.0


def test_formatting():
    assert gpu_observe.gb(1 << 30) == "1.00 GB"
    assert gpu_observe.gb(None) == "--"
    assert gpu_observe.mib(1 << 20) == "1.0 MB"
    assert gpu_observe.pct(75.0) == "75%"
    assert gpu_observe.pct(None) == "--"
    assert gpu_observe.mbps(9_600) == "9.38 GB/s"
    assert gpu_observe.mbps(100) == "100 MB/s"
    assert gpu_observe.human_mem(1 << 30) == "1.00 GB"
    assert gpu_observe.mhz(1500.0) == "1500"
    assert gpu_observe.watts(150.5) == "150.5"
    assert gpu_observe.celsius(78) == "78 °C"
    assert gpu_observe.celsius(None) == "--"


def test_norm_name():
    assert gpu_observe.norm_name("NVIDIA GeForce RTX 4090") == "rtx4090"
    assert gpu_observe.norm_name("GeForce RTX 4090") == "rtx4090"
    assert gpu_observe.norm_name("NVIDIA GeForce RTX 4080") != "rtx4090"


def test_adapter_vendor():
    assert gpu_observe.adapter_vendor(0x10DE) == "nvidia"
    assert gpu_observe.adapter_vendor(0x1002) == "amd"
    assert gpu_observe.adapter_vendor(0x8086) == "intel"
    assert gpu_observe.adapter_vendor(9999) == ""


def test_short_label():
    assert gpu_observe.short_label("NVIDIA GeForce RTX 4090") == "RTX 4090"
    assert gpu_observe.short_label("AMD Radeon RX 7900 XTX") == "RX 7900 XTX"
    assert gpu_observe.short_label("Intel(R) Arc A770 Graphics") == "Arc A770"


def test_helper_source_name():
    assert gpu_observe.helper_source_name({"prefix": "/gpu-nvidia/0"}) == "NVAPI"
    assert gpu_observe.helper_source_name({"prefix": "/gpu-amd/0"}) == "ADL"
    assert gpu_observe.helper_source_name({"prefix": "/gpu-intel/0"}) == "IGCL"
    assert gpu_observe.helper_source_name({"name": "Radeon RX 7800"}) == "ADL"
    assert gpu_observe.helper_source_name({}) == "vendor driver"


# ---------------------------------------------------------------------------
# GGUF parsing
# ---------------------------------------------------------------------------

def test_read_gguf_metadata(tmp_path):
    model = gguf_mod.read_gguf(_write(tmp_path, _gguf(_base_entries())))
    assert model["arch"] == "llama"
    assert model["name"] == "Test Model"
    assert model["layers"] == 4
    assert model["ctx_train"] == 8192
    assert model["embedding"] == 256
    assert model["heads"] == 8
    assert model["kv_heads"] == 2


def test_read_gguf_params_and_quant(tmp_path):
    tensors = [
        ("blk.0.attn_q.weight", [256, 64], 12),   # Q4_K
        ("blk.0.attn_k.weight", [256, 64], 12),   # Q4_K
        ("output_norm.weight", [256], 1),          # F16
    ]
    model = gguf_mod.read_gguf(_write(tmp_path, _gguf(_base_entries(), tensors)))
    assert model["params"] == 256 * 64 + 256 * 64 + 256
    assert model["quant"] == "Q4_K"


def test_read_gguf_vision_tensors(tmp_path):
    tensors = [
        ("blk.0.attn_q.weight", [256, 64], 12),       # Q4_K, text
        ("v.blk.0.attn_q.weight", [256, 64], 12),     # Q4_K, vision tower
        ("mm.0.weight", [256], 1),                    # F16, projector
    ]
    model = gguf_mod.read_gguf(_write(tmp_path, _gguf(_base_entries(), tensors)))
    assert model["tensor_bytes"] == 9216 + 9216 + 512
    assert model["vision_bytes"] == 9216 + 512
    assert model["text_bytes"] == 9216
    assert gguf_mod._is_vision_tensor("model.vision_tower.conv1.weight")
    assert not gguf_mod._is_vision_tensor("blk.3.attn_q.weight")


def test_read_gguf_large_token_array(tmp_path):
    """Regression: big tokenizer arrays must be consumed, not truncated at 64."""
    entries = _base_entries()
    tokens = [f"tok{i}" for i in range(5000)]
    # the array sits *before* the remaining metadata that we care about
    entries.insert(2, _kv_arr_str("tokenizer.ggml.tokens", tokens))
    entries.append(_kv_u32("llama.attention.key_length", 32))

    model = gguf_mod.read_gguf(_write(tmp_path, _gguf(entries)))
    assert model["arch"] == "llama"
    assert model["key_length"] == 32


def test_read_gguf_missing_file():
    assert gguf_mod.read_gguf("does-not-exist.gguf") == {}


def test_read_gguf_not_gguf(tmp_path):
    assert gguf_mod.read_gguf(_write(tmp_path, b"NOPE" + b"\x00" * 32)) == {}


def test_read_gguf_is_cached(tmp_path):
    path = _write(tmp_path, _gguf(_base_entries()))
    first = gguf_mod.read_gguf(path)
    second = gguf_mod.read_gguf(path)
    assert first == second
    # mutating the returned dict must not poison the cache
    second["arch"] = "mutated"
    assert gguf_mod.read_gguf(path)["arch"] == "llama"


# ---------------------------------------------------------------------------
# KV-cache estimate
# ---------------------------------------------------------------------------

def _model(layers=33, kv_heads=4, embedding=4096, heads=16, key_len=256, value_len=256):
    return {"layers": layers, "kv_heads": kv_heads, "embedding": embedding,
            "heads": heads, "key_length": key_len, "value_length": value_len}


def test_kv_element_bytes():
    assert gguf_mod._kv_element_bytes(None) == 2.0
    assert gguf_mod._kv_element_bytes("f16") == 2.0
    assert gguf_mod._kv_element_bytes("q8_0") == 34 / 32
    assert gguf_mod._kv_element_bytes("q4_0") == 18 / 32


def test_estimate_kv_fp16():
    # K+V, one element each: 33 layers * 4 heads * 2 * 256 * 2 bytes
    assert gguf_mod.estimate_kv_bytes_per_token(_model(), {}) == 33 * 4 * 512 * 2


def test_estimate_kv_q8():
    flags = {"ctk": "q8_0", "ctv": "q8_0"}
    expected = 33 * 4 * 512 * (34 / 32)
    assert gguf_mod.estimate_kv_bytes_per_token(_model(), flags) == pytest.approx(expected)


def test_estimate_kv_needs_geometry():
    assert gguf_mod.estimate_kv_bytes_per_token({}, {}) is None


def test_estimate_kv_hybrid_per_layer_gemma():
    """gemma4-style: per-layer kv heads + a sliding window.

    The old flat formula used the MAX kv-head count for every layer and
    ignored the window: a 250k context claimed 480 KiB/token instead of the
    real 220. The per-layer head counts line up with the pattern: the windowed
    layers carry 8 heads (local dims 256+256, f16) and the global ones 2
    heads (global dims 512+512, f16).
    """
    model = {
        "layers": 30, "heads": 16, "embedding": 2816,
        "head_count_kv_per_layer": [8, 8, 8, 8, 8, 2] * 5,
        "key_length": 512, "value_length": 512,
        "sliding_window": 1024,
        "sliding_window_pattern": [1, 1, 1, 1, 1, 0] * 5,
        "key_length_swa": 256, "value_length_swa": 256,
    }
    expected = 25 * 8 * 512 * 2 + 5 * 2 * 1024 * 2
    assert gguf_mod.estimate_kv_bytes_per_token(model, {}) == pytest.approx(expected)


def test_estimate_kv_recurrent_layers():
    """qwen4-style: 30 of 41 layers are recurrent - no attention cache.

    Only the 11 full-attention layers (2 kv heads, k=v=256, f16) hold a cache.
    """
    model = {
        "layers": 41, "heads": 16, "embedding": 2048,
        "kv_heads": 2, "key_length": 256, "value_length": 256,
        "recurrent_layers": [1] * 30 + [0] * 11,
    }
    assert gguf_mod.estimate_kv_bytes_per_token(model, {}) == 11 * 2 * 512 * 2


def test_estimate_kv_compress_ratio():
    """A compress ratio divides that layer's cache."""
    model = {
        "layers": 2, "heads": 4, "embedding": 1024,
        "kv_heads": 4, "key_length": 256, "value_length": 256,
        "compress_ratios": [0, 4],
    }
    assert gguf_mod.estimate_kv_bytes_per_token(model, {}) == pytest.approx(
        4 * 512 * 2 + 4 * 512 * 2 / 4)


def test_read_gguf_keeps_per_layer_geometry(tmp_path):
    """The per-layer arrays must survive read_gguf() intact."""
    entries = [
        _kv_str("general.architecture", "gemma4"),
        _kv_u32("gemma4.block_count", 6),
        _kv_u32("gemma4.embedding_length", 2816),
        _kv_u32("gemma4.attention.head_count", 8),
        _kv_arr_i32("gemma4.attention.head_count_kv", [8, 8, 8, 8, 8, 2]),
        _kv_arr_i32("gemma4.attention.sliding_window_pattern", [1, 1, 1, 1, 1, 0]),
        _kv_u32("gemma4.attention.key_length", 512),
        _kv_u32("gemma4.attention.value_length", 512),
    ]
    model = gguf_mod.read_gguf(_write(tmp_path, _gguf(entries)))
    assert model["head_count_kv_per_layer"] == [8, 8, 8, 8, 8, 2]
    assert model["sliding_window_pattern"] == [1, 1, 1, 1, 1, 0]
    assert model["kv_heads"] == 8            # the scalar fallback still works
    assert model["sliding_window"] == []     # absent key -> empty list
    assert model["recurrent_layers"] == []


# ---------------------------------------------------------------------------
# LLM segment colours (Model tab / LLM Insights)
# ---------------------------------------------------------------------------

def _luminance(hex_colour: str) -> float:
    raw = hex_colour.lstrip("#")
    channels = [int(raw[index:index + 2], 16) / 255.0 for index in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
              for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: str, b: str) -> float:
    first, second = _luminance(a), _luminance(b)
    hi, lo = max(first, second), min(first, second)
    return (hi + 0.05) / (lo + 0.05)


def test_segment_colours_are_distinct():
    colours = gpu_observe.SEGMENT_COLORS
    assert set(colours) == {"weights", "weights_cpu", "weights_host", "vision",
                            "draft", "kv", "kv_host", "activation", "unknown"}
    # The KV cache is the same red in VRAM and in system RAM, and host-backed
    # weights are the same amber as CPU-resident ones - same entity, other side.
    assert colours["kv"] == colours["kv_host"]
    assert colours["weights_host"] == colours["weights_cpu"]
    others = {name: colour for name, colour in colours.items()
              if name not in ("kv", "kv_host", "weights_cpu", "weights_host")}
    assert len(set(others.values())) == len(others)


def test_segment_colour_by_kind_and_by_label():
    assert gpu_observe.segment_color({"kind": "weights"}) == gpu_observe.SEG_WEIGHTS
    assert gpu_observe.segment_color({"kind": "kv"}) == gpu_observe.SEG_KV
    # segments without a kind still get the KV colour from the label
    assert gpu_observe.segment_color({"label": "KV cache"}) == gpu_observe.SEG_KV
    assert gpu_observe.segment_color({"label": "KV in system RAM"}) == gpu_observe.SEG_KV_HOST
    assert gpu_observe.segment_color({"label": "weights on CPU"}) == gpu_observe.SEG_CPU
    assert gpu_observe.segment_color({"kind": "weights_cpu"}) == gpu_observe.SEG_CPU
    assert gpu_observe.segment_color({"kind": "vision"}) == gpu_observe.SEG_VISION
    assert gpu_observe.segment_color({"kind": "vision_cpu"}) == gpu_observe.SEG_VISION
    assert gpu_observe.segment_color({"label": "vision encoder"}) == gpu_observe.SEG_VISION
    assert gpu_observe.segment_color({}) == gpu_observe.SEG_UNKNOWN


def test_segment_colours_readable_on_panel():
    """Regression: the old pastel tints / dark slate were hard to tell apart."""
    for colour in gpu_observe.SEGMENT_COLORS.values():
        assert _contrast(colour, "#131418") >= 4.5, colour


# ---------------------------------------------------------------------------
# 64-bit-only guard
# ---------------------------------------------------------------------------

def test_require_64bit_passes_without_a_gui():
    assert gpu_observe.require_64bit(show_dialog=False) is True


# ---------------------------------------------------------------------------
# Adaptive Info-tab grid
# ---------------------------------------------------------------------------

def test_grid_columns_never_overflows_the_height():
    """A row shorter than a chart's minimum height lets Qt paint over it."""
    spacing = gpu_observe.AdaptiveGrid.SPACING
    min_height = gpu_observe.AdaptiveGrid.MIN_HEIGHT
    for height in (300, 360, 500, 577, 900):
        capacity = max(1, (height + spacing) // (min_height + spacing))
        for count in range(1, 14):
            columns = gpu_observe.grid_columns(count, 1393, height)
            rows = -(-count // columns)
            assert rows <= capacity, (count, height, columns)


def test_grid_columns_uses_fewer_columns_on_tall_windows():
    short = gpu_observe.grid_columns(10, 1393, 360)
    tall = gpu_observe.grid_columns(10, 1393, 900)
    assert tall < short


def test_grid_columns_prefers_width_over_odd_aspects():
    # a wide, short strip must stack into more columns rather than scroll
    assert gpu_observe.grid_columns(10, 2000, 300) >= 5
    assert gpu_observe.grid_columns(1, 1200, 600) == 1
    assert gpu_observe.grid_columns(2, 1200, 600) == 2


def test_grid_columns_survives_zero_size():
    assert gpu_observe.grid_columns(5, 0, 0) >= 1


# ---------------------------------------------------------------------------
# Per-engine compute activity (Windows GPU Engine counters)
# ---------------------------------------------------------------------------

def _gpu_with(sensors):
    return gpu_observe.map_gpu_payload({"name": "GPU", "prefix": "/gpu-nvidia/0",
                                        "sensors": sensors})


def _load(name, value):
    return {"type": "Load", "name": name, "value": value}


def test_compute_load_takes_the_busiest_compute_engine():
    gpu = _gpu_with([_load("D3D Compute_0", 12.0), _load("D3D Compute_1", 40.0),
                     _load("D3D Cuda", 5.0), _load("D3D Copy", 3.0)])
    assert gpu["compute_load"] == 40.0
    assert gpu["copy_load"] == 3.0


def test_compute_load_falls_back_to_the_cuda_engine():
    gpu = _gpu_with([_load("D3D Cuda", 77.0)])
    assert gpu["compute_load"] == 77.0
    assert gpu["copy_load"] is None


def test_compute_load_absent_without_compute_counters():
    gpu = _gpu_with([_load("D3D 3D", 20.0), _load("GPU Core", 25.0)])
    assert gpu["compute_load"] is None
    assert gpu["gpu_util"] == 25.0


# ---------------------------------------------------------------------------
# Brand colours + CPU offload split
# ---------------------------------------------------------------------------

def test_brand_of_reads_the_card_name():
    assert gpu_observe.brand_of("NVIDIA GeForce RTX 4060 Laptop GPU") == "nvidia"
    assert gpu_observe.brand_of("AMD Radeon RX 7900 XTX") == "amd"
    assert gpu_observe.brand_of("Intel(R) Arc(TM) A770 Graphics") == "intel"
    assert gpu_observe.brand_of("Intel(R) UHD Graphics") == "intel"


def test_brand_colours_are_distinct_and_readable():
    colours = gpu_observe.BRAND_COLORS
    assert set(colours) == {"nvidia", "amd", "intel"}
    assert len(set(colours.values())) == 3
    for colour in colours.values():
        assert _contrast(colour, "#131418") >= 4.5, colour
    assert _contrast(gpu_observe.BRAND_NEUTRAL, "#131418") >= 4.5


def test_offload_split_all_layers_on_gpu():
    split = gpu_observe.offload_split({"n_gpu_layers": "999999"}, 33)
    assert split == {"total": 33, "gpu": 33, "cpu": 0, "known": True, "estimated": False}


def test_offload_split_partial_offload():
    split = gpu_observe.offload_split({"n_gpu_layers": "20"}, 33)
    assert split["gpu"] == 20
    assert split["cpu"] == 13
    assert split["known"] is True


def test_offload_split_unknown_without_flag_or_layers():
    assert gpu_observe.offload_split({}, 33)["known"] is False
    assert gpu_observe.offload_split({"n_gpu_layers": "10"}, 0)["known"] is False
    assert gpu_observe.offload_split({"n_gpu_layers": "abc"}, 33)["cpu"] == 0


def test_offload_split_estimates_when_auto_fit_passes_no_flag():
    """LM Studio's --fit passes no -ngl; estimate from VRAM residency."""
    split = gpu_observe.offload_split({}, 24, weights_bytes=16 * 2**30,
                                      vram_bytes=8 * 2**30, overhead_bytes=0)
    assert split["known"] is True and split["estimated"] is True
    assert split["gpu"] == 12 and split["cpu"] == 12


def test_offload_split_estimate_needs_a_ready_server():
    split = gpu_observe.offload_split({}, 24, weights_bytes=16 * 2**30,
                                      vram_bytes=8 * 2**30, ready=False)
    assert split["known"] is False


def test_offload_split_device_none_means_no_offload():
    # `--device none` makes llama.cpp ignore -ngl: the whole stack runs on the
    # CPU, the same trap as --mmproj-device none.
    split = gpu_observe.offload_split(
        {"n_gpu_layers": "999999", "device_none": True}, 41)
    assert split == {"total": 41, "gpu": 0, "cpu": 41,
                     "known": True, "estimated": False}


def test_kv_usage_counts_the_pool_once_with_parallel_slots():
    """Every /slots entry reports the whole unified n_ctx, not its own slice."""
    slots = [
        {"n_ctx": 150784, "n_prompt_tokens": 31723, "next_token": [{"n_decoded": 0}]},
        {"n_ctx": 150784, "n_prompt_tokens": None, "next_token": [{}]},
        {"n_ctx": 150784},
        {"n_ctx": 150784},
    ]
    usage = gpu_observe.kv_usage_percent(slots)
    assert usage is not None
    assert abs(usage - 21.04) < 0.01          # not 5.26 (divided by 4 slots)
    assert usage <= 100.0


def test_kv_usage_sums_slots_that_share_one_pool():
    slots = [{"n_ctx": 8192, "n_prompt_tokens": 4096},
             {"n_ctx": 8192, "n_prompt_tokens": 2048}]
    assert abs(gpu_observe.kv_usage_percent(slots) - 75.0) < 1e-6


def test_kv_usage_none_without_a_pool():
    assert gpu_observe.kv_usage_percent([]) is None
    assert gpu_observe.kv_usage_percent([{"n_prompt_tokens": 5}]) is None


def test_kv_placement_fits_entirely_in_vram():
    place = gpu_observe.kv_placement(2 * 2**30, 4 * 2**30, 8 * 2**30)
    assert place["known"] is True
    assert place["host"] == 0
    assert place["vram_kv"] == 2 * 2**30


def test_kv_placement_reports_what_does_not_fit():
    """RTX 4060 8 GB, 5.24 GB of weights, 18.4 GB pool for a 150k context."""
    place = gpu_observe.kv_placement(18.4 * 2**30, 5.24 * 2**30, 7.76 * 2**30)
    assert abs(place["headroom"] - 2.52 * 2**30) < 2
    assert abs(place["host"] - (18.4 - 2.52) * 2**30) < 2
    assert place["vram_kv"] == place["headroom"]
    assert place["host"] < place["pool"]


def test_kv_placement_unknown_without_pool_or_vram():
    assert gpu_observe.kv_placement(None, 1, 1)["known"] is False
    assert gpu_observe.kv_placement(5, 1, None)["known"] is False


def test_memory_map_tiles_cut_the_kv_block_at_capacity():
    """RTX 4060 8 GB, 5.24 GB of weights, 6.92 GB of an 18.4 GB pool in use."""
    t = gpu_observe.memory_map_tiles(weights_total=5.24, kv_used=6.92,
                                     kv_pool=18.40, vram_total=8.00)
    assert t["weights_vram"] == 5.24
    assert abs(t["kv_vram"] - 2.76) < 1e-9      # whatever the card has left
    assert abs(t["kv_host"] - 4.16) < 1e-9      # beyond the capacity line
    assert t["free_vram"] == 0
    assert abs(t["kv_reserved"] - 11.48) < 1e-9
    assert abs(t["content"] - 12.16) < 1e-9


def test_memory_map_tiles_fit_inside_the_card():
    t = gpu_observe.memory_map_tiles(weights_total=2.0, kv_used=1.0,
                                     kv_pool=1.0, vram_total=8.0)
    assert t["kv_host"] == 0
    assert t["free_vram"] == 5.0
    assert t["content"] == 3.0


def test_memory_map_tiles_put_offloaded_weights_past_the_line():
    t = gpu_observe.memory_map_tiles(weights_total=5.24, weights_cpu=1.96,
                                     kv_used=6.92, kv_pool=18.40, vram_total=8.0)
    assert abs(t["weights_vram"] - 3.28) < 1e-9
    assert abs(t["kv_vram"] - 4.72) < 1e-9
    assert abs(t["kv_host"] - 2.20) < 1e-9
    assert abs(t["weights_cpu"] - 1.96) < 1e-9


def test_memory_map_tiles_split_the_vision_encoder():
    t = gpu_observe.memory_map_tiles(weights_total=7.0, vision_total=1.0,
                                     vram_total=8.0, vram_used=7.0)
    assert t["weights_vram"] == 7.0
    assert t["text_vram"] == 6.0
    assert t["vision_vram"] == 1.0
    assert t["free_vram"] == 1.0


def test_memory_map_tiles_keep_cpu_vision_separate():
    t = gpu_observe.memory_map_tiles(weights_total=7.0, weights_cpu=2.0,
                                     vision_total=1.0, vision_cpu=1.0,
                                     ram_used=5.0, ram_total=16.0)
    assert t["text_vram"] == 5.0
    assert t["vision_vram"] == 0.0
    assert t["ram_vision"] == 1.0
    assert t["ram_text"] == 1.0


def test_parse_server_flags_mmproj():
    flags = servers_mod.parse_server_flags(
        ["-m", "model.gguf", "--mmproj", "mmproj.gguf",
         "--no-mmproj-offload"])
    assert flags["model_path"] == "model.gguf"
    assert flags["mmproj_path"] == "mmproj.gguf"
    assert flags["no_mmproj_offload"] is True
    assert servers_mod.parse_server_flags(["--no-mmproj"])["mmproj_disabled"] is True


def test_parse_server_flags_mmproj_device_none():
    # LM Studio spells "vision encoder stays on the CPU" as
    # `--mmproj-device none`; it must set the same flag as
    # --no-mmproj-offload so the map moves the vision slice to the RAM row.
    flags = servers_mod.parse_server_flags(
        ["--model", "model.gguf", "--mmproj", "mmproj.gguf",
         "--mmproj-device", "none"])
    assert flags["mmproj_path"] == "mmproj.gguf"
    assert flags["mmproj_device"] == "none"
    assert flags["no_mmproj_offload"] is True
    assert gpu_observe._mmproj_flag_name(flags) == "--mmproj-device none"
    # a real device list is not "none": the encoder is offloaded
    flags = servers_mod.parse_server_flags(["--mmproj-device", "CUDA0"])
    assert flags.get("no_mmproj_offload") is None
    assert gpu_observe._mmproj_flag_name(flags) == "--mmproj-device CUDA0"
    assert gpu_observe._mmproj_flag_name({}) == "--no-mmproj-offload"


def test_parse_server_flags_positional_model_skips_mmproj():
    flags = servers_mod.parse_server_flags(["--mmproj", "mmproj.gguf", "model.gguf"])
    assert flags["model_path"] == "model.gguf"
    assert flags["mmproj_path"] == "mmproj.gguf"


def test_memory_map_tiles_keep_no_kv_offload_on_the_host():
    t = gpu_observe.memory_map_tiles(
        weights_total=9.0, weights_cpu=4.0, kv_used=2.0, kv_in_vram=False,
        vram_total=8.0, ram_used=16.0, ram_total=32.0)
    assert t["text_vram"] == 5.0
    assert t["kv_vram"] == 0
    assert t["kv_host"] == 2.0
    assert t["free_vram"] == 3.0
    assert t["ram_kv"] == 2.0
    assert t["ram_weights"] == 4.0
    assert t["ram_other"] == 10.0


def test_memory_map_tiles_split_kv_by_measured_shared():
    t = gpu_observe.memory_map_tiles(
        weights_total=6.0, weights_cpu=2.0, kv_used=2.0,
        vram_total=8.0, vram_used=6.0, shared_bytes=3.0,
        ram_used=16.0, ram_total=32.0)
    assert t["kv_vram"] == 1.0
    assert t["kv_host"] == 1.0
    assert t["ram_kv"] == 1.0
    assert t["ram_weights"] == 2.0
    assert t["ram_other"] == 13.0


def test_a_spill_needs_pressure_not_just_shared_memory():
    """Host-visible memory with gigabytes free is not a spill."""
    G = gpu_observe.GIB
    # 1.2 GB host-backed, card has 2 GB spare -> staging heaps, not a spill
    assert gpu_observe.spill_state(1.2 * G, 2.0 * G, 8.0 * G) is False
    # the same block with the card nearly full -> a real spill
    assert gpu_observe.spill_state(1.2 * G, 0.2 * G, 8.0 * G) is True
    # a small block on a full card is not an alarm either
    assert gpu_observe.spill_state(0.2 * G, 0.1 * G, 8.0 * G) is False
    # Windows keeps ~0.7 GB mapped on an idle desktop; even on a full card that
    # is the platform's housekeeping, not this process being pushed out
    assert gpu_observe.spill_state(0.7 * G, 0.1 * G, 8.0 * G) is False
    # no capacity known: fall back to size alone
    assert gpu_observe.spill_state(1.2 * G) is True


def test_shared_memory_never_wears_the_kv_cache_colour():
    """Red belongs to the KV cache; host-visible memory is amber."""
    assert gpu_observe.SEG_CPU != gpu_observe.SEG_KV
    t = gpu_observe.memory_map_tiles(weights_total=2.0, vram_total=8.0,
                                     vram_used=7.5, kv_host=0.5,
                                     spill_label="shared")
    assert t["spill_label"] == "shared"          # widget paints it SEG_CPU
    assert t["spill_legend"] == "Shared GPU memory"


def test_spill_warning_starts_at_a_gigabyte():
    # WDDM keeps a few hundred MB of shared GPU memory mapped on an idle
    # desktop - 0.64 GB measured on an RX 7800 XT with 13 GB of VRAM free - so
    # the 256 MiB and then 512 MiB alarms were both noise.
    assert gpu_observe.SPILL_WARNING == 1024 * gpu_observe.MIB


def test_memory_map_never_paints_more_host_kv_than_the_driver_reports():
    """A KV estimate larger than the measurement must not invent a spill.

    Live shape: 5.38 GB of weights, 2.36 GB of room beside them, a 3.95 GB KV
    estimate (slots share cached prefixes, ctx-checkpoints) and only 0.27 GB
    the driver actually backs with system RAM - what the Info tab's "shared"
    figure and Task Manager both show. The map used to paint the theoretical
    leftover (3.09 GB) on the SYSTEM RAM row, contradicting both.
    """
    t = gpu_observe.memory_map_tiles(
        weights_total=5.38, kv_used=3.95, kv_pool=6.35,
        vram_total=8.12, vram_used=7.74, shared_bytes=0.27,
        ram_used=21.0, ram_total=32.0, other_kind="runtime")
    assert abs(t["kv_host"] - 0.27) < 1e-9     # the measured shared counter
    assert abs(t["ram_kv"] - 0.27) < 1e-9
    assert abs(t["kv_vram"] - 2.36) < 1e-9     # everything the card has room for
    assert abs(t["free_vram"] - 0.38) < 1e-9
    assert t["kv_vram"] + t["kv_host"] <= t["vram_used"]


def test_memory_map_tiles_measured_shared_can_move_kv_to_host():
    t = gpu_observe.memory_map_tiles(
        weights_total=2.0, kv_used=2.0, vram_total=8.0, vram_used=2.0,
        shared_bytes=2.5, ram_used=16.0, ram_total=32.0)
    assert t["kv_vram"] == 0
    assert t["kv_host"] == 2.0
    assert t["ram_kv"] == 2.0


def test_parse_server_flags_draft_model():
    flags = servers_mod.parse_server_flags(
        ["--spec-draft-model", "draft.gguf", "-m", "target.gguf"])
    assert flags["model_path"] == "target.gguf"
    assert flags["draft_path"] == "draft.gguf"


def test_memory_map_tiles_split_the_draft_model():
    t = gpu_observe.memory_map_tiles(
        weights_total=6.0, draft_total=1.0, vram_total=8.0, vram_used=6.0)
    assert t["weights_vram"] == 6.0
    assert t["draft_vram"] == 1.0
    assert t["text_vram"] == 5.0
    assert t["ram_draft"] == 0


def test_memory_map_tiles_draft_survives_the_boundary_clamp():
    t = gpu_observe.memory_map_tiles(
        weights_total=10.0, draft_total=1.0, vram_total=8.0)
    assert t["draft_vram"] == 1.0
    assert t["text_vram"] == 7.0
    assert t["weights_cpu"] == 2.0


def test_parse_server_flags_kv_and_moe():
    flags = servers_mod.parse_server_flags(
        ["--no-kv-offload", "--n-cpu-moe", "12", "--load-mode", "none",
         "--spec-type", "draft-mtp"])
    assert flags["kv_offload"] is False
    assert flags["n_cpu_moe"] == 12
    assert flags["load_mode"] == "none"
    assert flags["spec_type"] == "draft-mtp"
    assert servers_mod.parse_server_flags(["--kv-offload"])["kv_offload"] is True
    assert servers_mod.parse_server_flags(["-nkvo"])["kv_offload"] is False
    assert servers_mod.parse_server_flags(["-kvo"])["kv_offload"] is True


def test_parse_server_flags_cpu_placement_flags():
    # Every llama.cpp flag that moves weights to the CPU must be recognised,
    # or the map's layer split / notes lie about them.
    flags = servers_mod.parse_server_flags(
        ["--device", "none", "--cpu-moe", "--n-cpu-ffn", "8",
         "--override-tensor", "exps=CPU"])
    assert flags["device"] == "none" and flags["device_none"] is True
    assert flags["cpu_moe"] is True
    assert flags["n_cpu_ffn"] == 8
    assert flags["override_tensor"] == "exps=CPU"
    # short forms
    short = servers_mod.parse_server_flags(["-dev", "none", "-cmoe", "-ncffn", "4"])
    assert short["device_none"] is True and short["cpu_moe"] is True
    assert short["n_cpu_ffn"] == 4
    # a real device list is not "none": offload still happens
    flags = servers_mod.parse_server_flags(["--device", "ROCm0,ROCm1"])
    assert flags["device"] == "ROCm0,ROCm1"
    assert flags.get("device_none") is None


def test_memory_map_tiles_without_a_known_capacity():
    t = gpu_observe.memory_map_tiles(weights_total=5.0, kv_used=2.0, kv_pool=9.0)
    assert t["boundary"] is None
    assert t["kv_vram"] == 2.0 and t["kv_host"] == 0


def test_memory_map_tiles_weights_that_alone_exceed_the_card():
    t = gpu_observe.memory_map_tiles(weights_total=9.0, kv_used=0.0,
                                     kv_pool=0.0, vram_total=8.0)
    assert t["weights_vram"] == 8.0
    assert abs(t["weights_cpu"] - 1.0) < 1e-9


def test_memory_map_tiles_split_ram_between_model_and_other_apps():
    """The RAM row is scaled to total system memory, not to the model."""
    t = gpu_observe.memory_map_tiles(weights_total=5.24, kv_used=6.92,
                                     kv_pool=18.40, vram_total=8.0,
                                     kv_host=3.46, ram_used=18.0, ram_total=32.0)
    assert t["ram_kv"] == 3.46
    assert t["ram_weights"] == 0
    assert abs(t["ram_other"] - 14.54) < 1e-9
    assert abs(t["ram_free"] - 14.0) < 1e-9


def test_memory_map_tiles_ram_row_counts_cpu_weights():
    t = gpu_observe.memory_map_tiles(weights_total=5.24, weights_cpu=1.96,
                                     kv_used=6.92, kv_pool=18.4, vram_total=8.0,
                                     kv_host=3.46, ram_used=18.0, ram_total=32.0)
    assert abs(t["ram_weights"] - 1.96) < 1e-9
    assert abs(t["ram_other"] - 12.58) < 1e-9


def test_memory_map_tiles_ram_row_falls_back_to_the_schematic_spill():
    t = gpu_observe.memory_map_tiles(weights_total=5.24, kv_used=6.92,
                                     kv_pool=18.4, vram_total=8.0)
    assert t["ram_kv"] == t["kv_host"]
    assert t["ram_used"] == 0.0 and t["ram_free"] == 0.0


def test_memory_map_tiles_vram_row_leaves_real_free_space():
    """A 96%-full card must show a free sliver, not a forced-full row."""
    t = gpu_observe.memory_map_tiles(weights_total=5.24, kv_used=8.07, kv_pool=18.4,
                                     vram_total=8.12, vram_used=7.76)
    assert abs(t["kv_vram"] - 2.52) < 1e-9
    assert abs(t["free_vram"] - 0.36) < 1e-9
    assert t["vram_used"] == 7.76


def test_memory_map_saturated_card_adds_up_to_its_capacity():
    """A spill must not paint the row past the card.

    Live shape of a 9B Q4 at 39k tokens on an 8 GB card: 5.38 GB of weights,
    4.91 GB of KV used (2.80 GB of it paged to system RAM), 7.75 GB measured
    dedicated. The old `free` ignored the process's own runtime, so the
    segments summed to 8.26 GB on an 8 GB bar and the 0.26 GB runtime was
    labelled "Other apps" - on a card where nothing else held VRAM.
    """
    t = gpu_observe.memory_map_tiles(weights_total=5.38, kv_used=4.91,
                                     kv_pool=16.51, vram_total=8.0,
                                     vram_used=7.75, shared_bytes=2.80,
                                     other_kind="runtime")
    assert abs(t["text_vram"] - 5.38) < 1e-9
    assert abs(t["kv_vram"] - 2.11) < 1e-9
    # The process's own runtime is its own named slice, never "other apps".
    assert abs(t["vram_other"] - 0.26) < 1e-9
    assert t["other_kind"] == "runtime"
    assert abs(t["free_vram"] - 0.25) < 1e-9
    total = t["text_vram"] + t["kv_vram"] + t["vram_other"] + t["free_vram"]
    assert total <= 8.0 + 1e-9


def test_memory_map_generic_map_keeps_other_apps_and_fits_the_card():
    """The whole-adapter map: the remainder really is other apps."""
    t = gpu_observe.memory_map_tiles(weights_total=2.0, vram_total=8.0,
                                     vram_used=7.5)
    assert abs(t["vram_other"] - 5.5) < 1e-9
    assert t["other_kind"] == "apps"
    assert abs(t["free_vram"] - 0.5) < 1e-9


def test_version_ordering_for_the_updater():
    assert gpu_observe.version_tuple("v0.3.1") == (0, 3, 1)
    assert gpu_observe.version_tuple("0.3") == (0, 3)
    assert gpu_observe.version_tuple("") == (0,)
    assert gpu_observe.is_newer("v0.3.0", "0.2.0") is True
    assert gpu_observe.is_newer("v0.2.0", "0.2.0") is False
    assert gpu_observe.is_newer("0.1.9", "0.2.0") is False


def test_download_asset_honours_cancellation(tmp_path):
    big = tmp_path / "big.exe"
    big.write_bytes(b"\0" * (6 * 1024 * 1024))
    target = tmp_path / "out.exe"
    try:
        gpu_observe.download_asset(big.as_uri(), str(target),
                                   cancelled=lambda: True)
    except gpu_observe.UpdateCancelled:
        pass
    else:
        raise AssertionError("cancellation must abort the download")


def test_download_asset_refuses_a_tiny_payload(tmp_path):
    big = tmp_path / "big.exe"
    big.write_bytes(b"\0" * (6 * 1024 * 1024))
    target = tmp_path / "out.exe"
    gpu_observe.download_asset(big.as_uri(), str(target))
    assert target.stat().st_size == big.stat().st_size

    small = tmp_path / "small.exe"
    small.write_bytes(b"\0" * 1024)
    try:
        gpu_observe.download_asset(small.as_uri(), str(target))
    except ValueError:
        pass
    else:
        raise AssertionError("a 1 KB download must be rejected")


def test_update_swap_shows_an_installing_window():
    """The app closes before the swap, so the script owns the visible window."""
    script = gpu_observe.SWAP_SCRIPT
    assert "System.Windows.Forms" in script
    assert "Installing GPU Observe update..." in script
    assert "Waiting for GPU Observe to close..." in script
    assert "Copying the new build..." in script
    assert "Restarting GPU Observe..." in script
    assert "DoEvents" in script
    assert "Remove-Item Env:_MEIPASS2" in script
    assert "Remove-Item Env:_PYI_APPLICATION_HOME_DIR" in script


def test_update_environment_drops_pyinstaller_extraction():
    """The new build must extract to its own folder, not the old _MEI one."""
    env = {"PATH": "x", "_MEIPASS2": r"C:\Temp\_MEI123",
           "_PYI_APPLICATION_HOME_DIR": "y", "_PYI_PARENT_PROCESS_LEVEL": "2",
           "_PYI_ARCHIVE_FILE": "z", "_meipass2": "lower"}
    assert gpu_observe.clean_update_env(env) == {"PATH": "x"}
    assert gpu_observe.clean_update_env({}) == {}


def test_update_asset_is_the_versioned_portable():
    release = {"tag_name": "v1.1.28", "assets": [
        {"name": "source.zip", "browser_download_url": "src"},
        {"name": "GPU-Observe-1.1.28-Setup.exe", "browser_download_url": "setup"},
        {"name": "GPU-Observe-1.1.28.exe", "browser_download_url": "portable"}]}
    asset = gpu_observe.pick_update_asset(release)
    assert asset is not None and asset["browser_download_url"] == "portable"

    # older releases attached the unversioned name
    legacy = {"assets": [{"name": gpu_observe.UPDATE_ASSET,
                          "browser_download_url": "old"}]}
    asset = gpu_observe.pick_update_asset(legacy)
    assert asset is not None and asset["browser_download_url"] == "old"

    # an installer is never an update
    only_setup = {"assets": [{"name": "GPU-Observe-1.1.28-Setup.exe",
                              "browser_download_url": "setup"}]}
    assert gpu_observe.pick_update_asset(only_setup) is None
    assert gpu_observe.pick_update_asset({"assets": []}) is None
    assert gpu_observe.pick_update_asset({}) is None


def test_model_map_never_claims_more_kv_host_than_shared_memory():
    """A 265 MB shared block must not paint 1.44 GB of KV in system RAM.

    Live NVIDIA shape: 1.44 GB of KV is in use and 6.44 GB is resident, so the
    cache fits beside the weights in VRAM and nothing of it is host-backed. The
    0.265 GB of shared memory is the model's own spill (weights that did not
    fit), never KV - so the SYSTEM RAM row must name it as the model, not as
    the cache, and the KV-in-RAM slice must stay zero.
    """
    t = gpu_observe.measured_model_tiles(
        weights_total=6.19, kv_used=1.44, kv_pool=2.06,
        vram_bytes=6.44, shared_bytes=0.265,
        vram_used=6.44, vram_total=15.98,
        ram_used=16.0, ram_total=64.0)
    assert abs(t["kv_vram"] - 1.44) < 1e-9       # the in-use cache, resident
    assert t["kv_host"] == 0                     # nothing of the cache in RAM
    assert t["ram_kv"] == 0
    assert abs(t["ram_weights"] - 0.265) < 1e-9  # the spill is the model
    assert t["ram_runtime"] == 0


def test_llm_segments_cap_kv_host_at_measured_shared():
    """The model details must not disagree with the map about KV in RAM."""
    G = gpu_observe.GIB
    llm = _qwen_llm()
    segs = gpu_observe.llm_segments(llm, int(1.0 * G), int(0.265 * G),
                                    kv_used_bytes=int(1.44 * G))
    host = sum(s["bytes"] for s in segs if s.get("kind") == "kv_host")
    assert host <= int(0.265 * G) + 1


def test_llm_segments_match_the_map_on_the_nvidia_shape():
    """The model details must not invent spilled weights either.

    6.19 GB of weights, 6.44 GB resident, 1.44 GB KV in use, 0.265 GB shared:
    the weights are fully resident, 0.25 GB of cache fits beside them, and only
    0.265 GB of the cache is host-backed. Nothing here is a weights spill.
    """
    G = gpu_observe.GIB
    llm = _qwen_llm()
    llm["models"][0]["size_bytes"] = int(6.19 * G)
    segs = gpu_observe.llm_segments(llm, int(6.44 * G), int(0.265 * G),
                                    kv_used_bytes=int(1.44 * G))
    host_kv = sum(s["bytes"] for s in segs if s.get("kind") == "kv_host")
    spilled = sum(s["bytes"] for s in segs
                  if s.get("kind") in ("weights_host", "weights_cpu"))
    assert host_kv <= int(0.265 * G) + 1
    assert spilled == 0


def test_memory_map_tiles_report_unattributed_vram():
    """Other processes' VRAM is whatever the driver used minus our subject."""
    t = gpu_observe.memory_map_tiles(weights_total=6.0, vram_total=8.0,
                                     vram_used=7.5)
    assert abs(t["vram_other"] - 1.5) < 1e-9


def test_memory_map_tiles_carry_labels_for_the_generic_map():
    t = gpu_observe.memory_map_tiles(weights_total=6.0, kv_host=2.0, vram_total=8.0,
                                     vram_used=7.5, main_label="game.exe",
                                     spill_label="shared", main_legend="VRAM used")
    assert t["main_label"] == "game.exe"
    assert t["main_legend"] == "VRAM used"
    assert t["spill_legend"] == "Shared GPU memory"


def test_memory_map_legend_is_a_descriptor_not_the_model_name():
    """The bars keep the model's name; the legend above them stays generic."""
    t = gpu_observe.memory_map_tiles(weights_total=6.0, vision_total=1.0,
                                     draft_total=0.5, vram_total=8.0,
                                     main_label="Qwen3-8B-Q4_K_M.gguf",
                                     main_legend="Model",
                                     draft_label="draft.gguf",
                                     draft_legend="Draft model")
    assert t["main_label"] == "Qwen3-8B-Q4_K_M.gguf"
    assert t["main_legend"] == "Model"
    assert t["draft_label"] == "draft.gguf"
    assert t["draft_legend"] == "Draft model"
    assert t["vision_legend"] == "Vision engine"


def test_memory_map_tiles_ram_row_clamps_to_reported_usage():
    t = gpu_observe.memory_map_tiles(weights_total=2.0, kv_used=1.0, vram_total=8.0,
                                     kv_host=10.0, ram_used=6.0, ram_total=32.0)
    assert t["ram_kv"] == 6.0
    assert t["ram_other"] == 0.0
    assert t["ram_free"] == 26.0


def _qwen_llm(**flags):
    """Qwen3.5-9B as LM Studio launches it: 32 layers, 128 KiB/token, 150k ctx."""
    model = {"name": "Qwen_Qwen3.5 9B", "size_bytes": int(5.24 * 2**30),
             "layers": 32, "quant": "Q4_K"}
    return {"flags": {"n_gpu_layers": 999999, **flags}, "n_ctx": 150712,
            "kv_bytes_per_token": 131072, "models": [model]}


def test_llm_segments_anchor_the_cache_to_the_card():
    """Weights claim their file size first; the cache takes the room left.

    A 5.24 GB model with 6.92 GB of KV in use on a 7.76 GB resident block
    cannot hold the whole cache: the model keeps its 5.24 GB, 2.52 GB of cache
    fits beside it, and the rest is the server's occupied-pool estimate - not a
    spill. The old rule let the cache claim the resident block first and named
    the model's weights as a system-RAM spill.
    """
    G = 2**30
    llm = _qwen_llm()
    used = int(6.92 * G)
    resident = int(7.76 * G)
    segs = gpu_observe.llm_segments(llm, resident, kv_used_bytes=used)
    by_label = {seg["label"]: seg for seg in segs}
    pool = llm["n_ctx"] * llm["kv_bytes_per_token"]
    size = llm["models"][0]["size_bytes"]
    assert not any(seg["kind"] == "weights_cpu" for seg in segs)   # -ngl 999999
    assert by_label["weights"]["bytes"] == size
    assert by_label["KV in VRAM"]["bytes"] == resident - size
    assert not any(seg["label"] == "KV in system RAM" for seg in segs)
    assert not any(seg["label"] == "weights in system RAM" for seg in segs)
    reserved = by_label["KV reserved"]
    assert reserved["bytes"] == pool - used
    assert reserved.get("alpha")               # drawn as capacity, not occupancy
    # The cache the card cannot hold and the driver does not back with RAM is
    # the server's estimate, not a drawn allocation.
    assert sum(seg["bytes"] for seg in segs) < size + pool


def test_llm_segments_mark_cpu_layers_amber():
    llm = _qwen_llm(n_gpu_layers=16)
    segs = gpu_observe.llm_segments(llm, None)
    cpu = next(seg for seg in segs if seg["kind"] == "weights_cpu")
    assert "16/32" in cpu["label"]
    assert cpu["bytes"] == llm["models"][0]["size_bytes"] / 2
    assert gpu_observe.segment_color(cpu) == gpu_observe.SEG_CPU


def test_llm_segments_without_live_data_treat_the_pool_as_used():
    segs = gpu_observe.llm_segments(_qwen_llm(), 8 * 2**30, 0)
    assert not any(seg["label"] == "KV reserved" for seg in segs)
    assert sum(seg["bytes"] for seg in segs if seg["kind"] == "kv") > 0


def test_llm_segments_split_vision_from_text_weights():
    llm = _qwen_llm()
    llm["vision"] = {"bytes": int(1.0 * 2**30), "source": "mmproj"}
    segs = gpu_observe.llm_segments(llm, None)
    by_kind = {seg["kind"]: seg for seg in segs}
    assert by_kind["weights"]["label"] == "text weights"
    assert by_kind["weights"]["bytes"] == llm["models"][0]["size_bytes"]
    assert by_kind["vision"]["bytes"] == int(1.0 * 2**30)
    assert gpu_observe.segment_color(by_kind["vision"]) == gpu_observe.SEG_VISION


def test_llm_segments_net_text_bytes_for_bundled_vision():
    llm = _qwen_llm()
    total = llm["models"][0]["size_bytes"]
    vision = int(1.0 * 2**30)
    llm["vision"] = {"bytes": vision, "text_bytes": total - vision,
                     "source": "tensors"}
    segs = gpu_observe.llm_segments(llm, None)
    by_kind = {seg["kind"]: seg for seg in segs}
    assert by_kind["weights"]["bytes"] == total - vision
    assert by_kind["vision"]["bytes"] == vision


def test_llm_segments_no_kv_offload_puts_the_whole_cache_on_the_host():
    llm = _qwen_llm()
    llm["flags"]["kv_offload"] = False
    used = int(2 * 2**30)
    segs = gpu_observe.llm_segments(llm, 8 * 2**30, 0, kv_used_bytes=used)
    by_label = {seg["label"]: seg for seg in segs}
    assert by_label["KV in system RAM"]["bytes"] == used
    assert "KV in VRAM" not in by_label


def test_llm_segments_vision_can_stay_on_cpu():
    llm = _qwen_llm(no_mmproj_offload=True)
    llm["vision"] = {"bytes": int(1.0 * 2**30), "source": "mmproj"}
    segs = gpu_observe.llm_segments(llm, None)
    by_kind = {seg["kind"]: seg for seg in segs}
    assert "vision" not in by_kind
    assert by_kind["vision_cpu"]["bytes"] == int(1.0 * 2**30)
    assert gpu_observe.segment_color(by_kind["vision_cpu"]) == gpu_observe.SEG_VISION


# ---------------------------------------------------------------------------
# GGUF metadata that is legally an array (regression: Inkling-2-Mini)
# ---------------------------------------------------------------------------

def _kv_arr_i32(key: str, values: list[int]) -> bytes:
    payload = struct.pack("<I", 5) + struct.pack("<Q", len(values))
    payload += b"".join(struct.pack("<i", value) for value in values)
    return _kv(key, 9, payload)


def test_scalar_int_normalises_arrays():
    assert gguf_mod._scalar_int([4, 8, 2]) == 8
    assert gguf_mod._scalar_int([]) == 0
    assert gguf_mod._scalar_int(None) == 0
    assert gguf_mod._scalar_int("12") == 12
    assert gguf_mod._scalar_int(True) == 1


def test_read_gguf_per_layer_head_count(tmp_path):
    """Some architectures store head_count per layer; it must not stay a list."""
    entries = [
        _kv_str("general.architecture", "inkling2_loop"),
        _kv_u32("inkling2_loop.block_count", 24),
        _kv_u32("inkling2_loop.embedding_length", 2304),
        _kv_arr_i32("inkling2_loop.attention.head_count", [16, 24, 24]),
        _kv_arr_i32("inkling2_loop.attention.head_count_kv", [8, 8, 8]),
    ]
    model = gguf_mod.read_gguf(_write(tmp_path, _gguf(entries)))
    assert model["heads"] == 24
    assert model["kv_heads"] == 8
    assert gguf_mod.estimate_kv_bytes_per_token(model, {}) > 0


def test_kv_estimate_survives_list_fields():
    model = {"layers": 24, "heads": [16, 24], "kv_heads": [8], "embedding": 2304}
    assert gguf_mod.estimate_kv_bytes_per_token(model, {}) > 0


# ---------------------------------------------------------------------------
# Default view: the primary discrete GPU, never the iGPU
# ---------------------------------------------------------------------------

def _group(gid, name, vram, vendor="", shape="vram"):
    card = {"name": name, "vendor": vendor}
    if shape == "sensors":
        card["sensors"] = {"mem_total": vram}      # what the worker really sends
    else:
        card["vram"] = vram
    return {"id": gid, "name": name, "vendor": vendor, "label": name, "cards": [card]}


def test_gpu_kind_identifies_integrated_parts():
    assert gpu_observe.gpu_kind("AMD Radeon(TM) Graphics") == "integrated"
    assert gpu_observe.gpu_kind("AMD Radeon(TM) 890M Graphics") == "integrated"
    assert gpu_observe.gpu_kind("AMD Radeon Vega 8 Graphics") == "integrated"
    assert gpu_observe.gpu_kind("Intel(R) UHD Graphics 620") == "integrated"
    assert gpu_observe.gpu_kind("Intel(R) Iris(R) Xe Graphics") == "integrated"
    # Core Ultra ships an integrated Arc called just "Arc(TM) Graphics"
    assert gpu_observe.gpu_kind("Intel(R) Arc(TM) Graphics") == "integrated"
    assert gpu_observe.gpu_kind("Microsoft Basic Render Driver") == "integrated"


def test_gpu_kind_identifies_discrete_cards():
    assert gpu_observe.gpu_kind("NVIDIA GeForce RTX 4060 Laptop GPU") == "discrete"
    assert gpu_observe.gpu_kind("AMD Radeon RX 7800 XT") == "discrete"
    assert gpu_observe.gpu_kind("AMD Radeon Pro W7900") == "discrete"
    assert gpu_observe.gpu_kind("Intel(R) Arc(TM) A770 Graphics") == "discrete"
    assert gpu_observe.gpu_kind("Intel(R) Arc(TM) B580 Graphics") == "discrete"


def test_default_view_amd_apu_plus_radeon_picks_the_card():
    """An APU reports a BIOS carve-out as dedicated VRAM - identity wins."""
    groups = [_group(0, "AMD Radeon(TM) Graphics", 2 * 2**30, "amd"),
              _group(1, "AMD Radeon RX 7800 XT", 16 * 2**30, "amd")]
    assert gpu_observe.default_view(groups) == 1


def test_default_view_intel_arc_igpu_plus_nvidia_picks_nvidia():
    groups = [_group(0, "Intel(R) Arc(TM) Graphics", 2 * 2**30, "intel"),
              _group(1, "NVIDIA GeForce RTX 4070", 12 * 2**30, "nvidia")]
    assert gpu_observe.default_view(groups) == 1


def test_default_view_laptop_igpu_plus_dgpu_picks_the_dgpu():
    groups = [_group(0, "NVIDIA GeForce RTX 4060 Laptop GPU", 8 * 2**30, "nvidia"),
              _group(1, "Intel(R) UHD Graphics", 128 * 2**20, "intel")]
    assert gpu_observe.default_view(groups) == 0
    # the worker puts the total in sensors.mem_total, not on the card
    sensor_groups = [_group(0, "NVIDIA GeForce RTX 4060 Laptop GPU", 8 * 2**30,
                            "nvidia", shape="sensors"),
                     _group(1, "Intel(R) UHD Graphics", 128 * 2**20, "intel",
                            shape="sensors")]
    assert gpu_observe.default_view(sensor_groups) == 0


def test_default_view_picks_the_bigger_of_two_discrete_cards():
    groups = [_group(0, "NVIDIA GeForce RTX 3060", 12 * 2**30, "nvidia"),
              _group(1, "NVIDIA GeForce RTX 4090", 24 * 2**30, "nvidia")]
    assert gpu_observe.default_view(groups) == 1


def test_default_view_none_when_nothing_is_discrete():
    assert gpu_observe.default_view([]) is None
    assert gpu_observe.default_view(
        [_group(0, "Intel(R) UHD Graphics", 128 * 2**20, "intel")]) is None
    groups = [_group(0, "Intel(R) UHD Graphics", 128 * 2**20, "intel"),
              _group(1, "Microsoft Basic Render Driver", 0)]
    assert gpu_observe.default_view(groups) is None


# ---------------------------------------------------------------------------
# Driver version fallback (AMD/Intel have no nvidia-smi)
# ---------------------------------------------------------------------------

def test_match_driver_version_prefers_an_exact_match():
    entries = [("AMD Radeon(TM) Graphics", "31.0.1"),
               ("AMD Radeon RX 7800 XT", "31.0.24033.1003")]
    assert (gpu_observe.match_driver_version("AMD Radeon RX 7800 XT", entries)
            == "31.0.24033.1003")


def test_match_driver_version_falls_back_to_a_substring():
    entries = [("NVIDIA GeForce RTX 4060 Laptop GPU", "32.0.16.2140")]
    assert (gpu_observe.match_driver_version("NVIDIA GeForce RTX 4060 Laptop GPU",
                                             entries) == "32.0.16.2140")


def test_match_driver_version_refuses_to_guess():
    assert gpu_observe.match_driver_version("AMD Radeon RX 7800 XT", []) == ""
    assert gpu_observe.match_driver_version("", [("anything", "1")]) == ""
    assert (gpu_observe.match_driver_version("Mystery GPU",
                                             [("AMD Radeon RX 7800 XT", "1")]) == "")


def test_windows_driver_version_never_raises():
    assert isinstance(gpu_observe.windows_driver_version("Not A Real GPU"), str)


# ---------------------------------------------------------------------------
# Driver version from the exact PnP device (gputaskman idea)
# ---------------------------------------------------------------------------

def test_resource_desc_unwraps_inf_strings():
    assert (gpu_observe._resource_desc("@oem1.inf,%x%;NVIDIA GeForce RTX 4090")
            == "NVIDIA GeForce RTX 4090")
    assert gpu_observe._resource_desc("Intel(R) UHD Graphics") == "Intel(R) UHD Graphics"
    assert gpu_observe._resource_desc(None) == ""


def test_driver_version_matches_pnp_descriptions():
    rows = [("@oem107.inf,%nvidia_dev.28e0%;NVIDIA GeForce RTX 4060 Laptop GPU",
             "32.0.16.2140"),
            ("Intel(R) UHD Graphics", "32.0.101.6790")]
    assert (gpu_observe.match_driver_version("NVIDIA GeForce RTX 4060 Laptop GPU", rows)
            == "32.0.16.2140")
    assert (gpu_observe.match_driver_version("Intel(R) UHD Graphics", rows)
            == "32.0.101.6790")
    assert gpu_observe.match_driver_version("AMD Radeon RX 7800 XT", rows) == ""


# ---------------------------------------------------------------------------
# Optional amd-smi fallback (ROCm installs only)
# ---------------------------------------------------------------------------

def test_parse_amd_smi_reads_the_common_sections():
    payload = {"gpu_data": [{
        "gpu": 0,
        "usage": {"gfx_activity": 37, "mem_activity": 12},
        "power": {"socket_power": 92.5},
        "temperature": {"edge": 61, "hotspot": 74},
        "clock": {"gfx_0": {"clk": 2100, "min": 500, "max": 2600}},
        "fan": {"fan_speed": 48},
    }]}
    assert modules.amd.parse_amd_smi(payload, 0) == {
        "gpu_util": 37.0, "mem_util": 12.0, "power": 92.5,
        "temp": 61.0, "hot_spot": 74.0, "sm_clock": 2100.0, "fan": 48.0}


def test_parse_amd_smi_tolerates_schema_drift():
    assert modules.amd.parse_amd_smi({}, 0) == {}
    assert modules.amd.parse_amd_smi({"gpu_data": []}, 0) == {}
    assert modules.amd.parse_amd_smi("nope", 0) == {}
    assert modules.amd.parse_amd_smi({"gpu_data": [{"gpu": 0}]}, 0) == {}
    # older layouts: a list root, "gfx" instead of "gfx_activity"
    assert (modules.amd.parse_amd_smi([{"gpu": 0, "usage": {"gfx": 5}}], 0)
            == {"gpu_util": 5.0})


def test_parse_amd_smi_picks_the_requested_gpu():
    payload = {"gpu_data": [{"gpu": 0, "usage": {"gfx_activity": 10}},
                            {"gpu": 1, "usage": {"gfx_activity": 90}}]}
    assert modules.amd.parse_amd_smi(payload, 1)["gpu_util"] == 90.0
    # an unknown index falls back to the first row rather than nothing
    assert modules.amd.parse_amd_smi(payload, 7)["gpu_util"] == 10.0


def test_amd_smi_is_inert_without_rocm():
    tool = modules.amd.AmdSmi()
    if not tool.exe:                 # the usual case: no ROCm installed
        assert tool.available is False
        assert tool.query(0) == {}


# ---------------------------------------------------------------------------
# Version hygiene - "the release says 1.0 but the files say 0.2.0" must fail CI
# ---------------------------------------------------------------------------

def test_every_version_string_matches_app_version():
    """One bump, everywhere: EXE metadata, CHANGELOG, README and the installer.

    ``APP_VERSION`` in gpu_observe.py is the single source of truth;
    tools/version.py reads it for the build scripts, so a stale literal
    anywhere else is a release bug.
    """
    version = gpu_observe.APP_VERSION
    assert re.fullmatch(r"\d+\.\d+", version), version

    info = (REPO_ROOT / "version_info.txt").read_text(encoding="utf-8")
    assert f"'FileVersion', '{version}.0.0'" in info
    assert f"'ProductVersion', '{version}.0.0'" in info

    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(version)}\]", changelog, re.M), (
        f"CHANGELOG.md has no '## [{version}]' section for the released version")

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert f"v{version}" in readme

    installer = (REPO_ROOT / "install" / "install.ps1").read_text(encoding="utf-8")
    for fallback in re.findall(r"\$version\s*=\s*'([\d.]+)'", installer):
        assert fallback == version, (
            f"install/install.ps1 still falls back to {fallback}, not {version}")


# ---------------------------------------------------------------------------
# Model servers: other families' command lines, vLLM metrics, listening ports
# ---------------------------------------------------------------------------

def test_parse_server_flags_llama_cpp():
    flags = servers_mod.parse_server_flags(
        ["llama-server.exe", "-m", r"C:\models\qwen.gguf", "-ngl", "999",
         "-c", "8192", "--port", "1234", "--host", "0.0.0.0"])
    assert flags["model_path"] == r"C:\models\qwen.gguf"
    assert flags["n_gpu_layers"] == 999
    assert flags["ctx"] == 8192
    assert flags["port"] == 1234
    assert flags["host"] == "0.0.0.0"


def test_parse_server_flags_koboldcpp_positional_model():
    flags = servers_mod.parse_server_flags(
        ["koboldcpp.exe", r"C:\models\llama.gguf", "--contextsize", "4096",
         "--gpulayers", "20", "--port", "5001"])
    assert flags["model_path"] == r"C:\models\llama.gguf"
    assert flags["ctx"] == 4096
    assert flags["n_gpu_layers"] == 20
    assert flags["port"] == 5001


def test_parse_server_flags_tgi_and_vllm():
    tgi = servers_mod.parse_server_flags(
        ["text-generation-launcher", "--model-id", "meta-llama/Llama-3-8B",
         "--max-total-tokens", "6000", "--port", "8080"])
    assert tgi["model_path"] == "meta-llama/Llama-3-8B"
    assert tgi["ctx"] == 6000
    assert tgi["port"] == 8080

    vllm = servers_mod.parse_server_flags(
        ["python", "-m", "vllm.entrypoints.openai.api_server",
         "--model", "meta-llama/Llama-3-8B", "--max-model-len", "8192"])
    assert vllm["model_path"] == "meta-llama/Llama-3-8B"
    assert vllm["ctx"] == 8192
    assert "port" not in vllm          # found from the listening socket instead


def test_ports_from_connections_keeps_only_listeners():
    conn = collections.namedtuple("Conn", "status laddr")
    addr = collections.namedtuple("Addr", "ip port")
    connections = [conn("LISTEN", addr("127.0.0.1", 1234)),
                   conn("ESTABLISHED", addr("127.0.0.1", 5000)),
                   conn("LISTEN", addr("0.0.0.0", 8080)),
                   conn("LISTEN", None)]
    assert servers_mod.ports_from_connections(connections) == [1234, 8080]


VLLM_METRICS = """# HELP vllm:kv_cache_usage_perc KV-cache usage.
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{model_name="llama"} 0.42
vllm:num_requests_running{model_name="llama"} 3.0
vllm:num_requests_waiting{model_name="llama"} 1.0
vllm:generation_tokens_total{model_name="llama"} 100.0
vllm:prompt_tokens_total{model_name="llama"} 500.0
"""


def test_prometheus_values_parses_labels_and_comments():
    values = gpu_observe.prometheus_values(VLLM_METRICS)
    assert values["vllm:kv_cache_usage_perc"] == [0.42]
    assert values["vllm:generation_tokens_total"] == [100.0]
    assert len(values) == 5


def test_metrics_sample_reports_kv_and_rates():
    latest, state = gpu_observe.metrics_sample(
        gpu_observe.prometheus_values(VLLM_METRICS), None, now=10.0)
    assert latest["source"] == "/metrics"
    assert abs(latest["kv_usage_pct"] - 42.0) < 1e-9
    assert latest["requests_running"] == 3
    assert latest["slots_total"] is None      # vLLM publishes no slot count
    assert latest["gen_tok_s"] is None        # one sample: no rate yet

    later = VLLM_METRICS.replace("100.0", "300.0").replace("500.0", "900.0")
    second, _ = gpu_observe.metrics_sample(
        gpu_observe.prometheus_values(later), state, now=12.0)
    assert abs(second["gen_tok_s"] - 100.0) < 1e-9       # 200 tokens in 2 s
    assert abs(second["prompt_tok_s"] - 200.0) < 1e-9


def test_clamp_percent_keeps_engine_loads_inside_the_axis():
    assert gpu_observe.clamp_percent(144.0) == 100.0
    assert gpu_observe.clamp_percent(-3) == 0.0
    assert gpu_observe.clamp_percent(72.5) == 72.5
    assert gpu_observe.clamp_percent(None) is None


def test_map_gpu_payload_clips_compute_and_copy_above_100():
    gpu = {"name": "GPU", "prefix": "/gpu-nvidia/0", "sensors": [
        {"name": "D3D Compute_0", "type": "Load", "value": 144.0},
        {"name": "D3D Compute_1", "type": "Load", "value": 30.0},
        {"name": "D3D Copy", "type": "Load", "value": 180.0},
    ]}
    mapped = gpu_observe.map_gpu_payload(gpu)
    assert mapped["compute_load"] == 100.0
    assert mapped["copy_load"] == 100.0


def test_map_gpu_payload_mem_temp_never_borrows_the_core_temperature():
    """AMD names the memory temperature sensor "GPU Memory" (type Temperature);
    NVIDIA calls it "GPU Memory Junction". A card that reports only the core
    temperature must show mem_temp=None, not the core reading: the any-sensor
    fallback in number() returns the first Temperature sensor, which is the
    core on every AMD card."""
    amd = gpu_observe.map_gpu_payload({"name": "AMD Radeon RX 7800 XT",
                                        "prefix": "/gpu-amd/0", "sensors": [
        {"name": "GPU Core", "type": "Temperature", "value": 63.0},
        {"name": "GPU Memory", "type": "Temperature", "value": 79.0},
        {"name": "GPU Hot Spot", "type": "Temperature", "value": 71.0},
    ]})
    assert amd["temp"] == 63.0
    assert amd["mem_temp"] == 79.0          # the named AMD sensor, not the core
    assert amd["hot_spot"] == 71.0

    core_only = gpu_observe.map_gpu_payload({"name": "AMD Radeon RX 6900 XT",
                                             "prefix": "/gpu-amd/0", "sensors": [
        {"name": "GPU Core", "type": "Temperature", "value": 53.0},
        {"name": "GPU Hot Spot", "type": "Temperature", "value": 54.0},
    ]})
    assert core_only["mem_temp"] is None    # no memory sensor -> "--", never the core


def test_metrics_sample_accepts_percent_scaled_usage():
    latest, _ = gpu_observe.metrics_sample(
        {"vllm:kv_cache_usage_perc": [42.0]}, None, now=1.0)
    assert abs(latest["kv_usage_pct"] - 42.0) < 1e-9


# ---------------------------------------------------------------------------
# Per-process VRAM vs the card - the AMD counter bug
# ---------------------------------------------------------------------------

AMD_SNAPSHOT = [
    # pid, name, dedicated as the AMD driver reported it, shared (both in GB)
    (15868, "AMDRSServ.exe", 22.683, 0.007),
    (2588, "dwm.exe", 4.915, 0.407),
    (23944, "steamwebhelper.exe", 0.537, 0.029),
    (30820, "firefox.exe", 0.455, 0.021),
    (2024, "csrss.exe", 0.087, 0.039),
]


def _amd_rows() -> list:
    G = gpu_observe.GIB
    return [{"pid": pid, "name": name, "vram_bytes": int(ded * G),
             "shared_bytes": int(shared * G)}
            for pid, name, ded, shared in AMD_SNAPSHOT]


def test_a_process_cannot_hold_more_than_the_card_is_using():
    """Replay of the RX 7800 XT reading: 22.7 GB on a 16 GB card.

    Rows claiming more than the whole adapter were never resident; dropping
    them leaves figures that agree with the adapter's own 2.9 GB, so the map
    has something it can draw and the table has something it can defend.
    """
    G = gpu_observe.GIB
    out, corrected = gpu_observe.normalize_process_vram(_amd_rows(), 2.915 * G)
    assert corrected is True
    assert max(row["vram_bytes"] for row in out) <= 2.915 * G
    by_pid = {row["pid"]: row for row in out}
    assert by_pid[15868]["vram_bytes"] == 0
    assert by_pid[15868]["vram_unreliable"] is True
    assert by_pid[2588]["vram_unreliable"] is True
    # the survivors fit, so their figures stay exactly as reported
    assert by_pid[30820]["vram_bytes"] == int(0.455 * G)
    assert not any(row.get("vram_estimated") for row in out)
    assert sum(row["vram_bytes"] for row in out) <= 2.915 * G


def test_resident_counters_are_left_alone():
    """The Local/Non Local pair adds up with the card, so nothing is rewritten."""
    G = gpu_observe.GIB
    rows = [{"pid": 2588, "vram_bytes": int(1.053 * G)},
            {"pid": 23944, "vram_bytes": int(0.399 * G)},
            {"pid": 15868, "vram_bytes": int(0.129 * G)}]
    before = [row["vram_bytes"] for row in rows]
    out, corrected = gpu_observe.normalize_process_vram(rows, 2.98 * G)
    assert corrected is False
    assert [row["vram_bytes"] for row in out] == before
    assert not any(row.get("vram_estimated") for row in out)


def test_rows_that_still_overshoot_are_scaled_and_labelled():
    G = gpu_observe.GIB
    rows = [{"pid": 1, "vram_bytes": int(2.0 * G)},
            {"pid": 2, "vram_bytes": int(2.0 * G)}]
    out, corrected = gpu_observe.normalize_process_vram(rows, 2.0 * G)
    assert corrected is True
    assert all(row["vram_estimated"] for row in out)
    assert sum(row["vram_bytes"] for row in out) <= 2.0 * G
    assert out[0]["vram_bytes"] == out[1]["vram_bytes"]   # the ranking survives


def test_no_adapter_figure_means_no_guessing():
    rows = _amd_rows()
    before = [row["vram_bytes"] for row in rows]
    out, corrected = gpu_observe.normalize_process_vram(rows, None)
    assert corrected is False
    assert [row["vram_bytes"] for row in out] == before


def test_the_map_never_sheds_a_block_past_the_card():
    """A block capped at the card must not come back as invented host memory.

    The generic map passes ``weights_total=min(dedicated, vram_total)``. With
    the block at the boundary the tile maths has to leave the SYSTEM RAM row to
    the measured shared bytes instead of inventing a 6.7 GB CPU copy - the
    "AMDRSServ.exe 6.70 GB" that appeared on an idle card.
    """
    t = gpu_observe.memory_map_tiles(weights_total=15.98, vram_total=15.98,
                                     vram_used=2.91, kv_host=0.006,
                                     ram_used=17.4, ram_total=64.0,
                                     spill_label="shared")
    assert t["weights_cpu"] == 0
    assert t["ram_weights"] == 0
    assert abs(t["ram_kv"] - 0.006) < 1e-9
    assert abs(t["free_vram"]) < 1e-9


def test_pending_tiles_show_the_card_while_counters_warm_up():
    """A cold PDH session takes ~30 s to enumerate per-process instances."""
    t = gpu_observe.pending_tiles(5.6, 16.0, ram_used=22.0, ram_total=64.0)
    assert abs(t["text_vram"] - 5.6) < 1e-9          # the card's own usage
    assert abs(t["free_vram"] - 10.4) < 1e-9
    assert t["content"] > 0                          # renders, not "waiting"
    assert abs(t["ram_other"] - 22.0) < 1e-9         # machine RAM, unattributed


def test_pending_tiles_with_nothing_to_show():
    assert gpu_observe.pending_tiles(0.0, 16.0) == {}
    assert gpu_observe.pending_tiles(5.6, None) == {}


def test_owner_map_names_every_process_over_the_floor():
    """The whole-card map is per process, with a 500 MB floor for the long tail.

    The row used to be one blue "VRAM used" block plus an anonymous grey
    remainder, which read as a half-explained bar. Now every owner over
    500 MB is named and the remainder says what it is.
    """
    G = gpu_observe.GIB
    rows = [{"name": "chrome.exe", "vram_bytes": int(3.0 * G),
             "shared_bytes": int(0.2 * G)},
            {"name": "game.exe", "vram_bytes": int(2.4 * G), "shared_bytes": 0},
            {"name": "helper.exe", "vram_bytes": int(0.4 * G),
             "shared_bytes": int(0.1 * G)}]
    t = gpu_observe.owner_map_tiles(rows, vram_total=16 * G,
                                    vram_used=int(6.0 * G),
                                    ram_used=int(12 * G), ram_total=32 * G)
    assert [s["label"] for s in t["vram_slices"]] == ["chrome.exe 3.00 GB",
                                                       "game.exe 2.40 GB"]
    assert len({s["colour"] for s in t["vram_slices"]}) == 2   # distinct hues
    assert abs(t["vram_other"] - 0.6 * G) < 1                 # the long tail
    assert abs(t["free_vram"] - 10.0 * G) < 1
    assert abs(t["ram_kv"] - 0.3 * G) < 4                     # Shared GPU memory
    assert t["spill_label"] == "shared"
    assert t["spill_legend"] == "Shared GPU memory"
    assert t["main_legend"] == "VRAM used"
    assert t["content"] > 0


def test_owner_map_keeps_the_top_holder_below_the_floor():
    """Nothing over 500 MB: still name the largest holder, not just "Other apps"."""
    G = gpu_observe.GIB
    rows = [{"name": "dwm.exe", "vram_bytes": int(0.4 * G),
             "shared_bytes": int(0.1 * G)},
            {"name": "explorer.exe", "vram_bytes": int(0.1 * G)}]
    t = gpu_observe.owner_map_tiles(rows, vram_total=16 * G,
                                    vram_used=int(0.6 * G),
                                    ram_used=int(10 * G), ram_total=32 * G)
    assert [s["name"] for s in t["vram_slices"]] == ["dwm.exe"]
    assert abs(t["vram_other"] - 0.2 * G) < 4


def test_owner_map_includes_a_half_gigabyte_process():
    """500 MB is the floor: 0.6 GB gets a slice, 0.4 GB joins "Other apps"."""
    G = gpu_observe.GIB
    rows = [{"name": "editor.exe", "vram_bytes": int(0.6 * G)},
            {"name": "helper.exe", "vram_bytes": int(0.4 * G)}]
    t = gpu_observe.owner_map_tiles(rows, vram_total=16 * G,
                                    vram_used=int(1.0 * G))
    assert [s["name"] for s in t["vram_slices"]] == ["editor.exe"]
    assert abs(t["vram_other"] - 0.4 * G) < 4


def test_owner_map_cannot_paint_past_the_card():
    """A driver that over-reports is cut at the measured card usage."""
    G = gpu_observe.GIB
    rows = [{"name": "a.exe", "vram_bytes": int(10 * G)},
            {"name": "b.exe", "vram_bytes": int(10 * G)}]
    t = gpu_observe.owner_map_tiles(rows, vram_total=16 * G,
                                    vram_used=int(8 * G))
    assert sum(s["bytes"] for s in t["vram_slices"]) <= 8 * G


def test_owner_map_with_no_processes_is_empty():
    assert gpu_observe.owner_map_tiles([], vram_total=16 * 2**30, vram_used=0) == {}
    zero = [{"name": "idle.exe", "vram_bytes": 0, "shared_bytes": 0}]
    assert gpu_observe.owner_map_tiles(zero, vram_total=16 * 2**30,
                                       vram_used=0) == {}


def test_window_size_scales_with_the_screen_and_is_capped():
    """Not a fixed size, and not ~94% of the desktop either."""
    # 1080p laptop with a taskbar: 86% of 1040 is 894, capped at 1500 wide
    assert gpu_observe.window_size(1920, 1040) == (1500, 894)
    # a 4K desktop does not get a 4K-wide monitoring window
    assert gpu_observe.window_size(3840, 2100) == (1500, 980)
    # small/high-DPI screen: 86% of 680 is under the floor, so the floor wins
    w, h = gpu_observe.window_size(1280, 680)
    assert 1090 <= w <= 1110 and h == 640 and h <= 680
    # ...and on a screen smaller than the floor, the screen wins
    w, h = gpu_observe.window_size(1024, 600)
    assert (w, h) == (980, 600)


def test_window_size_never_exceeds_a_tiny_screen():
    for avail_w, avail_h in ((800, 600), (640, 480), (320, 240)):
        w, h = gpu_observe.window_size(avail_w, avail_h)
        assert 0 < w <= avail_w and 0 < h <= avail_h


def test_expert_cpu_bytes_counts_layers_not_the_whole_model():
    G = gpu_observe.GIB
    # 17.5 GB of expert FFN across 40 layers, 8 layers forced to the CPU
    assert gpu_observe.expert_cpu_bytes(8, 17.5 * G, 40, 20.0 * G) == 3.5 * G
    # it cannot offload more than the planned GPU weights can give up
    assert gpu_observe.expert_cpu_bytes(40, 17.5 * G, 40, 2.0 * G) == 2.0 * G
    # dense models have no expert tensors to move, and no flag means no move
    assert gpu_observe.expert_cpu_bytes(8, 0.0, 0, 20.0 * G) == 0.0
    assert gpu_observe.expert_cpu_bytes(None, 17.5 * G, 40, 20.0 * G) == 0.0


def test_moe_cpu_weights_are_the_model_in_system_ram():
    """--n-cpu-moe: the experts are the model, in system RAM - not 'runtime'.

    The old split hid the loader's planned CPU weights entirely: ram_text only
    carried unplanned spill, so ~9.7 GB of a 35B MoE showed as a giant "Runtime
    buffer" block and the model seemed to have vanished.
    """
    G = gpu_observe.GIB
    t = gpu_observe.measured_model_tiles(
        weights_total=19.71 * G, weights_cpu=12.86 * G,  # -ngl 21/40 + 8 expert layers
        kv_used=2.0 * G, kv_pool=6.10 * G,
        vram_bytes=11.97 * G, shared_bytes=10.04 * G,
        vram_used=13.26 * G, vram_total=15.98 * G,
        ram_used=24.0 * G, ram_total=63.9 * G)
    # the card: the in-use cache claims its bytes first, resident, and the
    # planned GPU weights fill whatever it leaves
    assert abs(t["text_vram"] - 6.85 * G) < 1.0
    assert abs(t["kv_vram"] - 2.0 * G) < 1.0
    assert abs(t["vram_other"] - 1.29 * G) < 1.0
    assert abs(t["free_vram"] - 2.72 * G) < 1.0
    assert abs(t["weights_vram"] + t["vram_runtime"] + t["kv_vram"]
               + t["vram_other"] + t["free_vram"] - 15.98 * G) < 1.0
    # the system RAM row names the model's own measured 10.04 GB - not "runtime"
    assert abs(t["ram_text"] - 10.04 * G) < 1.0
    assert t["ram_runtime"] == 0.0
    assert abs(t["ram_other"] - 13.96 * G) < 1.0
    assert abs(t["ram_kv"] + t["ram_text"] + t["ram_runtime"] + t["ram_other"]
               + t["ram_free"] - 63.9 * G) < 1.0


def test_coincident_series_are_drawn_side_by_side():
    """GPU and memory temperatures are routinely identical.

    The later series used to paint straight over the earlier one, so the red GPU
    line simply was not there - the eye saw only the yellow line and the legend.
    """
    chart = gpu_observe.HistoryChart
    drawn = []
    gpu = chart._separate([100.0, 120.0], drawn)
    drawn.append(gpu)
    memory = chart._separate([100.0, 120.0], drawn)
    assert gpu == [100.0, 120.0]                   # the first series never moves
    assert all(m > g for m, g in zip(memory, gpu))  # the second one clears it


def test_distinct_series_never_move():
    chart = gpu_observe.HistoryChart
    assert chart._separate([160.0, 10.0], [[100.0, 140.0]]) == [160.0, 10.0]


def test_missing_samples_survive_the_nudge():
    chart = gpu_observe.HistoryChart
    assert chart._separate([100.0, None, 140.0], [[100.0, None, 140.0]]) == \
        [102.0, None, 142.0]


def test_a_missed_probe_holds_the_last_llm_sample():
    """A /slots timeout used to push None into all three series, so the KV,
    generation and prompt lines tore a gap and only resumed once the server
    answered again. A miss holds the previous sample instead."""
    previous = {"kv": 12.5, "gen": 0.0, "prompt": 41.0}
    held = gpu_observe.llm_stream_samples(False, None, None, None, previous)
    assert held == previous
    assert held is not previous                 # never aliased to the cache


def test_an_idle_live_server_records_zero_not_a_gap():
    assert gpu_observe.llm_stream_samples(True, 12.5, None, None, None) == \
        {"kv": 12.5, "gen": 0.0, "prompt": 0.0}


def test_a_miss_with_no_history_stays_empty():
    assert gpu_observe.llm_stream_samples(False, None, None, None, None) == \
        {"kv": None, "gen": None, "prompt": None}


def test_measured_model_tiles_follow_the_card_not_the_file():
    """Replay of a 19.71 GB model on a 16 GB card, loaded and idle.

    Driver truth: the process is 12.52 GB resident and 10.14 GB host-backed,
    the card is at 14.88 of 15.98 GB, and the KV pool (6.10 GB) has 0.68 GB in
    use. The map must name the model on both rows, keep the KV cache a named
    slice where it lives, and leave room for the desktop it did not evict.
    """
    G = gpu_observe.GIB
    t = gpu_observe.measured_model_tiles(
        weights_total=19.71 * G, kv_used=0.68 * G, kv_pool=6.10 * G,
        vram_bytes=12.52 * G, shared_bytes=10.14 * G,
        vram_used=14.88 * G, vram_total=15.98 * G,
        ram_used=25.02 * G, ram_total=63.90 * G,
        main_label="Qwen3.6-35B-A3B")
    # the in-use cache claims its bytes first, resident, and the weights fill
    # whatever it leaves - capped at their file size
    assert abs(t["kv_vram"] - 0.68 * G) < 1.0
    assert abs(t["text_vram"] - 11.84 * G) < 1.0
    assert abs(t["vram_other"] - 2.36 * G) < 1.0     # dwm, Steam and friends
    assert abs(t["free_vram"] - 1.10 * G) < 1.0
    assert abs(t["weights_vram"] + t["vram_runtime"] + t["kv_vram"]
               + t["vram_other"] + t["free_vram"] - 15.98 * G) < 1.0
    # the spill is the model, named - not an anonymous "shared" block; the
    # cache is fully resident, so nothing of it is in system RAM
    assert abs(t["ram_text"] - 7.87 * G) < 1.0
    assert t["ram_kv"] == 0.0
    # host-backed bytes the plan cannot explain are the process's own runtime
    assert abs(t["ram_runtime"] - 2.27 * G) < 1.0
    assert abs(t["ram_other"] - 14.88 * G) < 1.0
    assert abs(t["ram_kv"] + t["ram_text"] + t["ram_runtime"] + t["ram_other"]
               + t["ram_free"] - 63.90 * G) < 1.0


def test_a_filling_context_grows_the_cache_and_yields_model_bytes():
    """Occupancy is a measured fact: the in-use cache claims its bytes first.

    The old split let the weights claim their file size first, so on a card
    this full the cache had no room to draw and the model block never moved -
    the whack-a-mole the user reported. Now the in-use cache (from /slots)
    claims its bytes first, resident then host, and the weights fill whatever
    it leaves, capped at their file size. Both are real: the cache grows as
    the context fills, the model block yields exactly those bytes, and the
    card still sums to itself.
    """
    G = gpu_observe.GIB
    common = dict(weights_total=19.71 * G, kv_pool=6.10 * G,
                  vram_bytes=12.52 * G, shared_bytes=10.14 * G,
                  vram_used=14.88 * G, vram_total=15.98 * G,
                  ram_used=25.02 * G, ram_total=63.90 * G)
    idle = gpu_observe.measured_model_tiles(kv_used=0.5 * G, **common)
    full = gpu_observe.measured_model_tiles(kv_used=5.2 * G, **common)
    # the cache is drawn at its in-use size, resident, on both frames
    assert abs(idle["kv_vram"] - 0.5 * G) < 1.0
    assert abs(full["kv_vram"] - 5.2 * G) < 1.0
    assert idle["ram_kv"] == 0.0 and full["ram_kv"] == 0.0
    # the model yields exactly the cache's bytes - nothing more, nothing less
    assert abs(idle["text_vram"] - 12.02 * G) < 1.0
    assert abs(full["text_vram"] - 7.32 * G) < 1.0
    assert abs((idle["text_vram"] - full["text_vram"]) - 4.7 * G) < 1.0
    # the rest of the card is untouched
    assert abs(idle["vram_other"] - full["vram_other"]) < 1.0
    assert abs(idle["free_vram"] - full["free_vram"]) < 1.0
    # the RAM side: spilled weights claim the measured host block, and as the
    # resident side shrinks the spill grows to the 10.14 GB the driver reports
    assert abs(idle["ram_text"] - 7.69 * G) < 1.0
    assert abs(full["ram_text"] - 10.14 * G) < 1.0
    assert full["ram_runtime"] == 0.0
    # and every frame still sums to the card
    for t in (idle, full):
        assert (abs(t["weights_vram"] + t["vram_runtime"] + t["kv_vram"]
                    + t["vram_other"] + t["free_vram"] - 15.98 * G) < 1.0)


def test_measured_model_tiles_keep_the_kv_cache_whole_and_named():
    """--no-kv-offload: the whole cache belongs on the SYSTEM RAM row, in red."""
    G = gpu_observe.GIB
    t = gpu_observe.measured_model_tiles(
        weights_total=8.0 * G, kv_used=2.0 * G, kv_pool=4.0 * G,
        kv_in_vram=False,
        vram_bytes=6.0 * G, shared_bytes=4.0 * G,
        vram_used=7.0 * G, vram_total=8.0 * G,
        ram_used=20.0 * G, ram_total=32.0 * G)
    assert t["kv_vram"] == 0.0
    assert abs(t["ram_kv"] - 2.0 * G) < 1.0       # the KV cache, named, in red
    assert abs(t["text_vram"] - 6.0 * G) < 1.0
    assert abs(t["ram_text"] - 2.0 * G) < 1.0     # 2 GB of weights did not fit
    assert t["ram_runtime"] == 0.0                # 4 GB shared = 2 KV + 2 weights
    assert abs(t["vram_other"] - 1.0 * G) < 1.0
    assert abs(t["ram_other"] - 16.0 * G) < 1.0


def test_measured_model_tiles_leave_room_for_a_model_that_fits():
    """A 12 GB model on a 16 GB card: no spill, the split stays in the plan."""
    G = gpu_observe.GIB
    t = gpu_observe.measured_model_tiles(
        weights_total=12.0 * G, kv_used=1.0 * G, kv_pool=4.0 * G,
        vram_bytes=13.0 * G, shared_bytes=0.8 * G,
        vram_used=13.5 * G, vram_total=16.0 * G,
        ram_used=20.0 * G, ram_total=32.0 * G)
    assert abs(t["kv_vram"] - 1.0 * G) < 1.0
    assert abs(t["text_vram"] - 12.0 * G) < 1.0
    assert abs(t["ram_text"]) < 1.0               # nothing of the model spilled
    # 0.5 GB resident beyond weights + KV is the process's own runtime, and on
    # the host side 0.8 GB of shared with no model spill is all runtime too
    assert abs(t["ram_runtime"] - 0.8 * G) < 1.0
    assert abs(t["vram_other"] - 0.5 * G) < 1.0
    assert abs(t["free_vram"] - 2.5 * G) < 1.0


def test_weights_card_total_shares_the_file_by_measured_residency():
    """A process's VRAM spans every card, so the file is the server's total.

    Without the server-wide total, each card's map claimed the whole file as
    "weights" (a 16.52 GB file drawn as 13.84 + 12.57 = 26.4 GB of weights
    across two 16 GB cards). With it, each card's model block is its measured
    share of the file and the rest of its resident bytes are runtime.
    """
    G = gpu_observe.GIB
    # the live shape: the server holds 27.49 GB resident across both cards,
    # the file is 16.52 GB, one card holds 14.38 GB of the resident total
    server_total = 27.49 * G
    card = gpu_observe.measured_model_tiles(
        weights_total=16.52 * G, kv_used=0.54 * G, kv_pool=33.0 * G,
        vram_bytes=14.38 * G, shared_bytes=0.0,
        vram_used=14.38 * G, vram_total=16.0 * G,
        ram_used=20.0 * G, ram_total=64.0 * G,
        weights_card_total=server_total)
    share = 14.38 / 27.49                       # this card's measured share
    assert abs(card["text_vram"] - 16.52 * G * share) < 0.5 * G
    assert abs(card["kv_vram"] - 0.54 * G) < 1e-9   # the cache keeps its bytes
    # the rest of the resident block is runtime, not more model
    assert abs(card["weights_vram"] + card["vram_runtime"]
               - (14.38 - 0.54) * G) < 1.0
    assert card["weights_vram"] + card["vram_runtime"] <= 14.38 * G + 1e-9
    # and the file is no longer claimed twice: each card names at most its own
    # share, so together they stay under the file plus one card's worth - the
    # old bug drew 13.84 + 12.57 = 26.4 GB of "weights" for a 16.52 GB file
    other = gpu_observe.measured_model_tiles(
        weights_total=16.52 * G, kv_used=0.54 * G, kv_pool=33.0 * G,
        vram_bytes=13.11 * G, shared_bytes=0.0,
        vram_used=13.11 * G, vram_total=16.0 * G,
        ram_used=20.0 * G, ram_total=64.0 * G,
        weights_card_total=server_total)
    assert card["text_vram"] <= 16.52 * G * share + 1e-9
    assert other["text_vram"] <= 16.52 * G * (13.11 / 27.49) + 1e-9
    assert card["text_vram"] + other["text_vram"] <= 16.52 * G + 16.52 * G


def test_weights_card_total_never_invents_bytes_on_a_full_card():
    """The cap is a ceiling: a card whose resident block IS the model keeps it."""
    G = gpu_observe.GIB
    # one card holds the whole server; the share is 1.0, and the in-use KV
    # still claims its bytes first, so the weights are capped at the room left
    t = gpu_observe.measured_model_tiles(
        weights_total=8.0 * G, kv_used=1.0 * G, kv_pool=4.0 * G,
        vram_bytes=8.0 * G, shared_bytes=0.0,
        vram_used=8.0 * G, vram_total=8.0 * G,
        ram_used=20.0 * G, ram_total=32.0 * G,
        weights_card_total=8.0 * G)
    assert abs(t["kv_vram"] - 1.0 * G) < 1e-9
    assert abs(t["text_vram"] - 7.0 * G) < 1e-9    # 8 GB resident - 1 GB KV
    assert t["vram_runtime"] == 0.0
    # and an oversized resident block cannot grow the model past the file
    big = gpu_observe.measured_model_tiles(
        weights_total=8.0 * G, kv_used=0.0, kv_pool=4.0 * G,
        vram_bytes=10.0 * G, shared_bytes=0.0,
        vram_used=10.0 * G, vram_total=10.0 * G,
        ram_used=20.0 * G, ram_total=32.0 * G,
        weights_card_total=10.0 * G)
    assert big["text_vram"] <= 8.0 * G + 1e-9
    assert abs(big["vram_runtime"] - 2.0 * G) < 1e-9


def test_frame_share_is_one_unless_the_server_spans_cards():
    """A server-wide figure is this card's only in proportion to its block."""
    G = gpu_observe.GIB
    assert gpu_observe.frame_share(10 * G, 0) == 1.0      # nothing to split
    assert gpu_observe.frame_share(10 * G, 10 * G) == 1.0  # one card holds it
    assert gpu_observe.frame_share(0, 10 * G) == 0.0       # not on this card
    assert abs(gpu_observe.frame_share(3 * G, 12 * G) - 0.25) < 1e-12
    # the cache plan is capped by this card's own buffer when a report has one
    assert gpu_observe.frame_kv(12 * G, 3 * G, 12 * G, 2 * G) == (3 * G, 2 * G)
    assert gpu_observe.frame_kv(None, 3 * G, 12 * G) == (0.0, 0.0)


def test_a_single_card_frame_does_not_blame_the_other_cards_cache_on_ram():
    """The live 27B shape: one card's host block was painted as KV cache.

    ``/slots`` reports the server's cache in use (13.47 GB) and the layer plan
    is the server's too, but a card's map is drawn from that card's resident
    and shared blocks. Scaling only the weights left ``kv_host = kv_used -
    kv_vram`` equal to the *other* card's share, capped only by this card's
    host block - so the SYSTEM RAM row showed 2.32 GB of "KV cache" on a card
    whose host bytes are the model and the mmproj, and the green Vision block
    disappeared entirely. Both views must agree that this is model spill.
    """
    G = gpu_observe.GIB
    server_total = 27.13 * G
    weights = 16.53 * G            # text 15.66 + mmproj 0.87
    kv_used = 13.47 * G            # /slots, server-wide
    resident, host = 11.48 * G, 2.32 * G
    share = gpu_observe.frame_share(resident, server_total)
    kv_used_card, kv_on_card = gpu_observe.frame_kv(
        kv_used, resident, server_total)
    tiles = gpu_observe.measured_model_tiles(
        weights_total=weights, vision_total=0.87 * G,
        weights_cpu=0.87 * G, vision_cpu=0.87 * G,
        kv_used=kv_used_card, kv_pool=33.0 * G * share,
        vram_bytes=resident, shared_bytes=host,
        weights_card_total=server_total,
        weights_gpu=15.66 * G * share, kv_gpu=kv_on_card,
        vram_used=resident, vram_total=16.0 * G,
        ram_used=25.0 * G, ram_total=64.0 * G, spill_label="KV cache")
    # the cache on this card is resident here; the other card's share is not
    # host memory, so no cache may appear on the RAM row
    assert tiles["kv_host"] < 1.0
    assert abs(tiles["kv_vram"] - kv_used_card) < 1.0
    # and the host block is what it really is: the model (green vision + text)
    assert abs(tiles["ram_weights"] - host) < 1.0
    assert abs(tiles["ram_vision"] - 0.87 * G) < 1.0
    assert tiles["ram_text"] > 1.0 * G
    assert (tiles["text_vram"] + tiles["kv_vram"] + tiles["vram_runtime"]
            <= resident + 1)


# ---------------------------------------------------------------------------
# Process-table sorting (VRAM Insights)
# ---------------------------------------------------------------------------

def test_proc_sort_key_sorts_numbers_as_numbers():
    procs = [
        {"pid": 100, "name": "Chrome.exe", "kind": "browser",
         "vram_bytes": 2 * 2**30, "shared_bytes": 0, "gpu_pct": 5},
        {"pid": 9, "name": "dwm.exe", "kind": "compositor",
         "vram_bytes": 1 * 2**30, "shared_bytes": 0, "gpu_pct": 2},
        {"pid": 50, "name": "game.exe", "kind": "app",
         "vram_bytes": 6 * 2**30, "shared_bytes": 0, "gpu_pct": 80},
    ]
    # numeric columns sort by the number, not the display string
    by_vram = sorted(procs, key=lambda p: gpu_observe.proc_sort_key(p, 3))
    assert [p["name"] for p in by_vram] == ["dwm.exe", "Chrome.exe", "game.exe"]
    # 10 GB must sort above 9 GB (the display string would put "10" below "9")
    big = [{"vram_bytes": 10 * 2**30}, {"vram_bytes": 9 * 2**30}]
    big.sort(key=lambda p: gpu_observe.proc_sort_key(p, 3), reverse=True)
    assert big[0]["vram_bytes"] == 10 * 2**30


def test_proc_sort_key_sorts_text_and_pid():
    procs = [
        {"pid": 100, "name": "Chrome.exe", "kind": "browser"},
        {"pid": 9, "name": "dwm.exe", "kind": "compositor"},
        {"pid": 50, "name": "game.exe", "kind": "app"},
    ]
    by_name = sorted(procs, key=lambda p: gpu_observe.proc_sort_key(p, 1))
    assert [p["name"] for p in by_name] == ["Chrome.exe", "dwm.exe", "game.exe"]
    by_kind = sorted(procs, key=lambda p: gpu_observe.proc_sort_key(p, 2))
    assert [p["kind"] for p in by_kind] == ["app", "browser", "compositor"]
    by_pid = sorted(procs, key=lambda p: gpu_observe.proc_sort_key(p, 0))
    assert [p["pid"] for p in by_pid] == [9, 50, 100]
