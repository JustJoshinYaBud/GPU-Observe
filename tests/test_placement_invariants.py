"""The placement invariants: the guard against this bug class coming back.

Every failure in this area has been the same mistake: giving one allocation a
*priority* over the other, so on some input one slice silently became zero and
the bar lied. "Weights first" hid the cache; "cache first" hid the weights.
`measured_model_tiles` now has exactly one rule (cache resident at its in-use
size, weights take the rest; a cache bigger than the whole card shares it in
proportion), and these tests sweep the input space to prove the consequences
of that rule hold everywhere - not just on the example that was reported.

If you change the split, these must stay green. If you need a new case, add it
to the sweep first and let it fail.
"""

from itertools import product

import pytest

import gpu_observe
from modules import placement

G = gpu_observe.GIB
EPS = 1.0          # one byte: these are exact arithmetic, not estimates

# Sizes chosen around the real cases: a card smaller than the model, bigger,
# equal; a cache idle, filling, and larger than the whole card.
CARD = 8 * G
WEIGHTS = [0.0, 1.0 * G, 4.0 * G, 8.0 * G, 15.64 * G, 33.59 * G]
CACHE = [0.0, 0.1 * G, 3.0 * G, 7.72 * G, 17.33 * G]
RESIDENT = [0.0, 1.0 * G, 4.0 * G, 7.72 * G, 13.21 * G]
SHARED = [0.0, 1.0 * G, 10.85 * G]


def _tiles(weights=0.0, cache=0.0, resident=0.0, shared=0.0, **kw):
    """Build tiles through one of the three input paths.

    ``mode`` picks how the split is supplied: ``legacy`` (no plan at all),
    ``plan`` (GGUF layer plan) or ``report`` (llama.cpp's per-device buffers).
    All three feed the same rule, so all three are held to the same invariants.
    """
    mode = kw.pop("mode")
    common = dict(weights_total=weights, weights_cpu=0.0,
                  kv_used=cache, kv_pool=cache * 2,
                  vram_bytes=resident, shared_bytes=shared,
                  vram_used=resident, vram_total=CARD,
                  ram_used=16 * G, ram_total=32 * G)
    if mode == "plan":
        common.update(weights_gpu=weights, kv_gpu=cache)
    elif mode == "report":
        common.update(weights_gpu=weights, kv_gpu=cache, compute_gpu=0.2 * G)
    return gpu_observe.measured_model_tiles(**common)


def _check(tiles, weights, cache, resident):
    """The invariants every frame must satisfy, whatever the input."""
    parts = ("weights_vram", "kv_vram", "vram_runtime", "vram_other",
             "free_vram", "ram_text", "ram_kv", "ram_runtime", "ram_other")
    for key in parts:
        assert tiles[key] >= -EPS, f"{key} went negative: {tiles[key]}"

    # the card row is exactly the card (only meaningful when the resident block
    # fits the card - the driver cannot report more resident than the card has)
    if resident <= CARD:
        assert (abs(tiles["weights_vram"] + tiles["kv_vram"]
                    + tiles["vram_runtime"] + tiles["vram_other"]
                    + tiles["free_vram"] - CARD) < EPS)

    # nothing resident is larger than the resident block
    assert tiles["weights_vram"] + tiles["kv_vram"] <= resident + EPS
    assert tiles["kv_vram"] <= cache + EPS

    # THE BUG: a slice that exists vanishes because the other claimed the card
    if weights > 0 and resident > 0:
        assert tiles["weights_vram"] > 0, "model weights vanished from VRAM"
    if cache > 0 and resident > 0:
        assert tiles["kv_vram"] > 0, "KV cache vanished from VRAM"


@pytest.mark.parametrize("mode", ["legacy", "plan", "report"])
def test_every_input_path_obeys_the_invariants(mode):
    for weights, cache, resident, shared in product(
            WEIGHTS, CACHE, RESIDENT, SHARED):
        tiles = _tiles(weights, cache, resident, shared, mode=mode)
        _check(tiles, weights, cache, resident)


@pytest.mark.parametrize("mode", ["legacy", "plan", "report"])
def test_a_cache_bigger_than_the_card_never_owns_it(mode):
    """The reported failure: 15.64 GB of weights, 17.33 GB of cache, 7.72 GB card."""
    tiles = _tiles(15.64 * G, 17.33 * G, 7.72 * G, 10.85 * G, mode=mode)
    assert tiles["weights_vram"] > 0
    assert tiles["kv_vram"] > 0
    assert tiles["weights_vram"] + tiles["kv_vram"] <= 7.72 * G + EPS


@pytest.mark.parametrize("mode", ["legacy", "plan", "report"])
def test_an_idle_cache_does_not_shrink_the_model(mode):
    """A nearly empty cache must leave the model its bytes (the 35B-A3B case)."""
    tiles = _tiles(33.59 * G, 0.1 * G, 13.21 * G, 0.31 * G, mode=mode)
    assert abs(tiles["kv_vram"] - 0.1 * G) < EPS
    assert tiles["weights_vram"] > 12.0 * G


@pytest.mark.parametrize("mode", ["legacy", "plan", "report"])
def test_no_offload_put_all_the_cache_on_the_ram_row(mode):
    weights = 4.0 * G
    common = dict(weights_total=weights, weights_cpu=0.0,
                  kv_used=3.0 * G, kv_pool=6.0 * G, kv_in_vram=False,
                  vram_bytes=4.0 * G, shared_bytes=3.0 * G,
                  vram_used=4.5 * G, vram_total=CARD,
                  ram_used=16 * G, ram_total=32 * G)
    if mode != "legacy":
        common.update(weights_gpu=weights, kv_gpu=3.0 * G)
    tiles = gpu_observe.measured_model_tiles(**common)
    assert tiles["kv_vram"] == 0.0
    assert abs(tiles["kv_host"] - 3.0 * G) < EPS


def test_zero_inputs_stay_empty_instead_of_inventing_memory():
    for mode in ("legacy", "plan", "report"):
        tiles = _tiles(0.0, 0.0, 0.0, 0.0, mode=mode)
        assert tiles["weights_vram"] == 0.0
        assert tiles["kv_vram"] == 0.0
        assert tiles["vram_runtime"] == 0.0


# ---------------------------------------------------------------------------
# The parser half: it must never turn a missing report into a fabricated one
# ---------------------------------------------------------------------------

def test_a_log_without_buffers_yields_no_report():
    """The current LM Studio backend writes no buffer lines - say so, don't guess."""
    assert placement.parse_load_report(
        "[DEBUG] load_model: loading model 'C:\\m\\a.gguf'\n"
        "[DEBUG] load_hparams: n_layer = 30\n") is None


def test_a_report_never_reports_more_than_the_blocks_it_parsed():
    report = placement.parse_load_report(
        "loading model 'C:\\m\\a.gguf'\n"
        "load_tensors: Vulkan0 model buffer size = 100.00 MiB\n"
        "llama_kv_cache: Vulkan0 KV buffer size = 50.00 MiB\n")
    card = placement.gpu_buffers(report, 0)
    assert set(card) == {"model", "kv"}
    assert card["model"] > card["kv"] > 0
