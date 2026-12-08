"""Tests for modules/placement.py - llama.cpp's own load report.

The report is the one place the weights/KV/compute split is *stated* rather than
inferred, so these tests pin the parse and the exact-mode tiling that reads it.
"""

import gpu_observe
from modules import placement

G = gpu_observe.GIB
MIB = placement.MIB

LOG_WITH_PATH = """\
0.00.035.142 I srv    load_model: loading model 'C:\\models\\gemma-4-26b-a4b.gguf'
load_tensors: loading model tensors, this can take a while... (mmap = true)
load_tensors: offloading 21 repeating layers to GPU
load_tensors: offloaded 21/65 layers to GPU
load_tensors:      Vulkan0 model buffer size = 10376.71 MiB
load_tensors:   CPU_Mapped model buffer size = 22825.38 MiB
llama_context: Vulkan_Host  output buffer size =     0.58 MiB
llama_kv_cache:    Vulkan0 KV buffer size =   576.00 MiB
llama_context:    Vulkan0 compute buffer size =   304.75 MiB
llama_context: Vulkan_Host compute buffer size =    20.01 MiB
"""


def test_device_index_names_the_backend():
    assert placement.device_index("Vulkan0") == 0
    assert placement.device_index("CUDA1") == 1
    assert placement.device_index("ROCm0") == 0
    assert placement.device_index("Metal2") == 2
    # host-side buckets are real allocations, just not on a card
    assert placement.device_index("CPU") is None
    assert placement.device_index("CPU_Mapped") is None
    assert placement.device_index("Vulkan_Host") is None
    assert placement.device_index("") is None


def test_parse_load_report_reads_every_buffer():
    report = placement.parse_load_report(LOG_WITH_PATH,
                                         "C:\\models\\gemma-4-26b-a4b.gguf")
    assert report is not None
    assert report["layers_gpu"] == 21 and report["layers_total"] == 65
    card = report["devices"][0]
    assert abs(card["model"] - 10376.71 * MIB) < 1
    assert abs(card["kv"] - 576.00 * MIB) < 1
    assert abs(card["compute"] - 304.75 * MIB) < 1
    # CPU_Mapped / Vulkan_Host are host allocations, never a card's
    assert abs(report["host"]["model"] - 22825.38 * MIB) < 1
    assert abs(report["host"]["compute"] - 20.01 * MIB) < 1


def test_parse_load_report_picks_the_matching_model():
    text = (
        "loading model 'C:\\models\\a.gguf'\n"
        "load_tensors:      Vulkan0 model buffer size = 100.00 MiB\n"
        "loading model 'C:\\models\\b.gguf'\n"
        "load_tensors:      Vulkan0 model buffer size = 200.00 MiB\n"
    )
    a = placement.parse_load_report(text, "C:\\models\\a.gguf")
    b = placement.parse_load_report(text, "C:\\models\\b.gguf")
    assert abs(a["devices"][0]["model"] - 100 * MIB) < 1
    assert abs(b["devices"][0]["model"] - 200 * MIB) < 1
    # no match, several loads: refuse to guess
    assert placement.parse_load_report(text, "C:\\models\\c.gguf") is None


def test_parse_load_report_accepts_a_single_unnamed_load():
    text = "load_tensors:      Vulkan0 model buffer size = 100.00 MiB\n"
    report = placement.parse_load_report(text, "C:\\models\\a.gguf")
    assert report is not None
    assert abs(report["devices"][0]["model"] - 100 * MIB) < 1


def test_parse_load_report_without_buffers_is_none():
    assert placement.parse_load_report("nothing useful here") is None


def test_gpu_buffers_can_pick_one_card_or_sum_them():
    report = {"devices": {0: {"model": 4 * G, "kv": 1 * G},
                          1: {"model": 3 * G, "kv": 2 * G}}}
    assert placement.gpu_buffers(report, 0)["model"] == 4 * G
    assert placement.gpu_buffers(report, 1)["kv"] == 2 * G
    assert placement.gpu_buffers(report)["model"] == 7 * G
    # a one-device report answers whatever index is asked for
    single = {"devices": {0: {"model": 5 * G}}}
    assert placement.gpu_buffers(single, 1)["model"] == 5 * G
    assert placement.gpu_buffers(None) == {}


def test_plan_from_gguf_offloads_the_first_layers_and_the_output():
    model = {"layers": 4,
             "layer_bytes": {0: 100, 1: 100, 2: 100, 3: 100},
             "outside_layers": 50,
             "tensor_bytes": 450,
             "moe_layers": 4, "expert_bytes": 200}
    half = placement.plan_from_gguf(model, 2)
    assert half["gpu"] == 200 and half["cpu"] == 250
    assert half["layers_gpu"] == 2 and half["layers_total"] == 4
    # -ngl above the layer count means "all of it", embedding/output included
    everything = placement.plan_from_gguf(model, 999999)
    assert everything["gpu"] == 450 and everything["cpu"] == 0
    # --n-cpu-moe 2 keeps two layers' experts on the CPU
    moe = placement.plan_from_gguf(model, 999999, n_cpu_moe=2)
    assert abs(moe["gpu"] - 350) < 1e-9


def test_plan_from_gguf_needs_a_tensor_table():
    assert placement.plan_from_gguf(None) is None
    assert placement.plan_from_gguf({"layers": 4}) is None


def test_describe_names_the_split():
    report = placement.parse_load_report(LOG_WITH_PATH)
    text = placement.describe(report, 0)
    assert "21/65 layers on GPU" in text
    assert "model buffer 10.13 GB" in text
    assert "KV buffer 0.56 GB" in text


# ---------------------------------------------------------------------------
# The tiling that reads the report (measured_model_tiles exact mode)
# ---------------------------------------------------------------------------

def test_exact_split_keeps_both_slices_visible_on_a_full_card():
    """The Gemma case: a 15.64 GB MoE on an 8 GB card, 17.33 GB of KV in use.

    The measured block is 7.72 GB and the report says both buffers exist, so
    both must be visible. Neither may own the card: that is what drew this as
    "100% KV cache" before.
    """
    tiles = gpu_observe.measured_model_tiles(
        weights_total=15.64 * G, weights_gpu=15.64 * G, kv_gpu=6.0 * G,
        kv_used=17.33 * G, kv_pool=37.30 * G,
        vram_bytes=7.72 * G, shared_bytes=10.85 * G,
        vram_used=8.00 * G, vram_total=8.00 * G,
        ram_used=31.63 * G, ram_total=32.00 * G)
    assert tiles["weights_vram"] > 0.0                      # the model is on the card
    assert tiles["kv_vram"] > 0.0                           # and so is the cache
    assert abs(tiles["weights_vram"] + tiles["kv_vram"] - 7.72 * G) < MIB
    assert tiles["kv_host"] > 9.0 * G                       # the rest spills


def test_plan_only_shares_the_card_between_model_and_cache():
    """No report: both plans exceed the card, so neither may claim it alone."""
    tiles = gpu_observe.measured_model_tiles(
        weights_total=15.64 * G, weights_gpu=15.64 * G, kv_gpu=17.33 * G,
        kv_used=17.33 * G, kv_pool=37.30 * G,
        vram_bytes=7.72 * G, shared_bytes=10.85 * G,
        vram_used=8.00 * G, vram_total=8.00 * G,
        ram_used=31.63 * G, ram_total=32.00 * G)
    assert tiles["weights_vram"] > 1.0 * G
    assert tiles["kv_vram"] > 1.0 * G
    assert abs(tiles["weights_vram"] + tiles["kv_vram"] - 7.72 * G) < MIB


def test_exact_split_when_everything_fits():
    tiles = gpu_observe.measured_model_tiles(
        weights_total=4.45 * G, weights_gpu=4.45 * G, kv_gpu=0.58 * G,
        compute_gpu=0.30 * G, kv_used=0.58 * G, kv_pool=2.0 * G,
        vram_bytes=5.40 * G, shared_bytes=0.10 * G,
        vram_used=5.50 * G, vram_total=8.00 * G,
        ram_used=10.0 * G, ram_total=32.0 * G)
    assert abs(tiles["weights_vram"] - 4.45 * G) < MIB
    assert abs(tiles["kv_vram"] - 0.58 * G) < MIB
    # the remainder is the process's runtime (compute / graph buffers)
    assert abs(tiles["vram_runtime"] - 0.37 * G) < MIB


def test_exact_split_honours_no_kv_offload():
    tiles = gpu_observe.measured_model_tiles(
        weights_total=4.45 * G, weights_gpu=4.45 * G, kv_gpu=0.0,
        kv_in_vram=False, kv_used=0.58 * G, kv_pool=2.0 * G,
        vram_bytes=4.60 * G, shared_bytes=0.90 * G,
        vram_used=4.70 * G, vram_total=8.00 * G,
        ram_used=10.0 * G, ram_total=32.0 * G)
    assert tiles["kv_vram"] == 0.0
    assert abs(tiles["kv_host"] - 0.58 * G) < MIB


def test_without_a_report_the_old_estimate_still_runs():
    """No report: unchanged behaviour, so every existing caller keeps working."""
    tiles = gpu_observe.measured_model_tiles(
        weights_total=19.71 * G, weights_cpu=12.86 * G,
        kv_used=2.0 * G, kv_pool=6.10 * G,
        vram_bytes=11.97 * G, shared_bytes=10.04 * G,
        vram_used=13.24 * G, vram_total=15.98 * G,
        ram_used=42.0 * G, ram_total=63.90 * G)
    assert tiles["weights_vram"] > 0.0
    assert tiles["kv_vram"] > 0.0
