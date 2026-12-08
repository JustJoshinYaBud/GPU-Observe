"""Model-server discovery: command lines, listening ports, Prometheus metrics.

One parser for the whole llama.cpp family (llama-server, LM Studio, llama-swap,
llamafile), plus KoboldCpp, TGI and vLLM: each invented its own flag spellings
for the same concepts, and the UI only cares about the values. This module turns
a process command line into the values the memory map needs (``modules.gguf``
reads the files they name), finds the server's HTTP port, and folds ``/slots``
or ``/metrics`` answers into one shape.

Nothing here touches Qt or the GPU: it is all psutil + the standard library, so
it is trivially testable and the worker drives it without knowing any server's
name.
"""

from __future__ import annotations

import os

import psutil

from .gguf import estimate_kv_bytes_per_token, read_gguf

LLM_EXE_HINTS = ("llama-server", "llama.cpp", "llamafile", "vllm", "ollama",
                 "koboldcpp", "llama-cli", "text-generation-launcher",
                 "lm studio", "lmstudio")


def _int_or_none(text):
    try:
        return int(str(text).strip())
    except Exception:
        return None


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

