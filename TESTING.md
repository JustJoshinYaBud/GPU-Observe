# Testing GPU-Observe

Thanks for trying it. This is the short path to a useful bug report.

## What you should have

A single `GPU-Observe-<version>.<build>.exe` (~37.5 MB). Nothing to install —
Python, Qt, the sensor helper and the licence texts are inside it. Windows 10
1903+ or 11, 64-bit. There is also a Setup EXE if you prefer Start Menu/desktop
shortcuts.

Double-click it. It writes two files next to itself:

| File | What it is |
|---|---|
| `gpu-observe.ini` | your polling interval, restored on the next launch |
| `gpu-observe.log` | start/stop lines, model-server changes, warnings, crashes |

If the folder is read-only (e.g. `C:\Program Files`), the log falls back to
`%LOCALAPPDATA%\GPU-Observe\app.log`. **Copy the EXE to a normal folder** —
Desktop or a USB stick — and that never happens.

## First five minutes

1. **Header** — your card's name, a coloured vendor badge (green NVIDIA, red AMD,
   blue Intel) and the driver version. On a laptop with an integrated GPU the app
   opens on the **discrete card**; `All GPUs` is the first entry in the dropdown.
2. **Info tab** — one chart per value your card broadcasts. Every chart should
   have a live number in its top-right corner. Values your card does not report
   have no chart (that is deliberate, not a bug).
3. **VRAM Insights** — the memory map on top (each process holding at least
   500 MB gets its own slice; smaller apps group as **Other apps**, with the
   largest holder always named), then a row per process using the GPU, sorted by
   VRAM. Click a row for details.
4. **LLM Insights** — only fills in when a model server is running (see below);
   until then it says so. With a model loaded it shows KV occupancy, throughput,
   the model's memory map, and the model's details at the bottom.
5. **Close it.** Then check Task Manager: no `GPU-Observe.exe` and no
   `sensor-host.exe` should be left behind.

## Installing and updating

- **Setup EXE:** the Start Menu shortcut is always created, the Desktop icon is
  checked by default, and the wizard closes as soon as it launches the app.
  After it exits, Task Manager must show no lingering `setup.tmp` or `SET*.tmp`
  processes.
- **In-app update:** the app offers a newer release, downloads it with a
  progress dialog, then shows a small **Installing GPU Observe update...**
  window. It steps through *Waiting for GPU Observe to close...*, *Copying the
  new build...* and *Restarting GPU Observe...*, then the app reopens by itself.
  The updater log is `%TEMP%\gpu-observe-update.log`.
- **Coming from 1.1.28 or older:** the old updater may show "Failed to load
  Python DLL" after copying the new files. The new build is already installed -
  dismiss the error and launch GPU Observe once. 1.1.29 and newer update cleanly.
- **Version chip:** the header should read the release you installed
  (`v1.1.N`).

## Worth exercising specifically

- **A local LLM.** Start one in LM Studio / llama.cpp / vLLM (LM Studio and
  llama.cpp give the fullest picture; vLLM fills the KV-cache %, running
  requests and tok/s from its `/metrics`; Ollama and KoboldCpp fill in as far as
  their build exposes `/slots`), then open the app (or load the model while it
  is running). Expected: LLM Insights fills in with
  KV occupancy, tok/s, the memory map and the GGUF metadata at the bottom, and
  the Info tab grows a **Compute activity** chart. If the model is
  bigger than VRAM, the memory map's SYSTEM RAM row shows the spilled KV in red
  and the CPU-resident model in blue — the same colours as the VRAM row. That is
  the feature working, not a failure.
- **A multimodal model.** Load a model with a vision projector (LM Studio
  shows the `mmproj` next to the model; Gemma / Qwen-VL / LLaVA builds have
  one). Expected: LLM Insights' memory map draws a **green vision encoder**
  slice beside the blue text weights, the caption reads `X text + Y vision`,
  and the model details show **Text weights** and **Vision** sizes (hover the
  Vision cell for the mmproj name). A text-only model shows `--` for Vision.
  Start the server with `--no-mmproj-offload` and the green slice moves to the
  SYSTEM RAM row.
- **Speculative draft model.** Enable draft-model speculative decoding (LM
  Studio's speculative decoding setting) and point it at a small GGUF, e.g.
  Qwen3.5-0.8B. Expected: the map draws the target model in blue and the draft
  in **magenta** as separate slices, the model details gain a **Draft** cell,
  and the caption reads `target + Draft <name> <size>`. If the draft spills,
  its magenta slice appears on the SYSTEM RAM row too.
- **KV cache on the CPU (`--no-kv-offload`).** Start a model server with the
  KV cache deliberately off GPU (LM Studio's load settings can do this).
  Expected: the SYSTEM RAM row shows the **model name** (blue) and the **KV
  cache** (red) — the same colours they have on the VRAM row — with the
  caption saying `KV cache on CPU`. The spill warning stays. Fill the context
  with a long prompt and the KV slice should grow; the always-on VRAM Insights
  map should show the same split, not a single "shared" block.
- **A game or any big app near the VRAM limit.** Expected: the MEMORY card's
  number turns **red**, a solid "⚠ Warning: VRAM capacity exceeded" chip appears
  in the VRAM plot's top-right corner, and the amber **shared GPU memory**
  series keeps plotting the host-backed part; the VRAM line itself stays blue.
  VRAM Insights' SYSTEM RAM row puts the block in an amber **Shared GPU memory**
  slice (red is reserved for the LLM KV cache). A card that is merely full,
  without spilling, keeps the normal blue line and no chip.
- **Per-card sanity (especially on AMD).** On an idle desktop the MEMORY card
  and the VRAM Insights map must agree: the map's VRAM row carries the same
  used/total as the card (`2.9 GB of 15.98 GB`), the SYSTEM RAM row holds only
  the small `shared` block, and no process row is larger than the card. Where a
  driver over-reports, the affected rows read `--` (hover for why) or a
  `~`-prefixed figure with "estimated" in the caption. A 22 GB row on a 16 GB
  card, or gigabytes of "spill" on an idle machine, is the bug this replaced.
- **The GPU dropdown.** Switch between `All GPUs` and each card. Charts should
  re-label (per-card series vs the single card's detailed breakdown) and the
  header badge should follow the selected card.
- **Window resizing.** Drag it small and large. The Info tab should keep every
  chart on screen by re-flowing into more/fewer columns — no scrollbar.
- **High refresh.** Set the interval to `0.1 s`. The numbers should update
  smoothly without the UI becoming sluggish or the labels flickering.
- **Close and reopen.** Your interval should come back.
- **A second launch.** Start the app twice. The second copy should say
  "GPU-Observe is already running" and exit, not open another window. Close
  the first and confirm no `sensor-host.exe` is left behind.
- **Two screens / a game running**, if you have them.

## What to send back

The most useful thing is always **`gpu-observe.log`** — it names the build
(`start ... build=1.1.7 2026-12-02 17:39 (local)`), every model server it saw, and any warning
or crash. Along with it:

- what you did and what you expected (a screenshot helps),
- GPU model(s) and driver version (the header line is enough),
- Windows version.

If the window vanished, the log should end with either `window closing` /
`event loop finished` (a normal close) or a traceback / `qt critical:` line (a
real crash). If the log is empty, the app never started — say which file you ran
and where it came from.

## Things that are known limitations, not bugs

- Motherboard/CPU sensors are out of scope (they would need a kernel driver).
- Intel iGPUs often report very little through the sensor library — an almost
  empty Info tab on an Intel-only laptop is expected.
- AMD is validated on an RX 7800 XT (idle desktop and Qwen3.8-9B Q5 LLM
  runs); Intel Arc is still unvalidated. On an AMD card expect sensors via ADL,
  per-process VRAM, the compute chart and the driver version to work; the
  **PCIe RX/TX chart hides itself**, because those byte counters come from
  `nvidia-smi`. If you have ROCm installed and `amd-smi` is on `PATH`, the Info
  caption reads `source: amd-smi + ADL` and edge temperature / socket power may
  appear as well - that is the optional fallback, not a requirement.
- Intel is fine for adapters/processes/compute; iGPUs rarely broadcast
  temperatures, clocks or power through the sensor library.
