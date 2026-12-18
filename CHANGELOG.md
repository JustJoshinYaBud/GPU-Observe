# Changelog

Notable changes to GPU Observe, newest first. This file is about what changes
for people using the app, not how it is built.

## [Unreleased]

### Fixed
- **A single card's view no longer blames the other card for KV cache spill.**
  With a model split across two GPUs, selecting one card drew that card's host
  memory as the KV cache: the cache in use is a server-wide number, so
  subtracting this card's share left the *other* card's share over, and it was
  painted on the SYSTEM RAM row - hiding the model and the green vision encoder
  that were really there. Every server-wide figure is now scaled to the card
  being drawn, so the single-card rows agree with *All GPUs*.

## [1.1] - 2026-12-01

> **Hotfix 1.1.30.** The update window now shows real progress, the VRAM
> warnings use the driver's measured Shared GPU memory instead of a theoretical
> KV overflow, and the installer exits cleanly instead of leaving `setup.tmp`
> copies behind.
>
> **Updating from 1.1.28 or older?** The bug is in the updater those builds
> carry, so the first update to a fixed build may still show "Failed to load
> Python DLL" after the new files are copied. The update **is** installed -
> dismiss the error and launch GPU Observe once. This build's updater
> relaunches correctly from then on.

### Added
- **Per-app VRAM breakdown.** With no model loaded, the memory map now gives
  every app using at least 500 MB its own labelled, coloured slice. Smaller
  apps are grouped as "Other apps", the biggest user is always named, and the
  legend names every block.
- **Vision and draft models get their own slices.** A multimodal model's vision
  encoder shows in green; a speculative draft model shows in magenta; both
  count toward the model's memory.
- **One window, one helper.** Starting a second copy now says it is already
  running, and closing the app (or a crash) always stops its sensor helper too.
- **More local LLM servers are understood.** llama.cpp, KoboldCpp, TGI and vLLM
  are recognised and queried on the port they actually listen on, so LLM
  Insights is not limited to LM Studio.

### Changed
- **A window stays up while an update installs, with real progress.** The app
  no longer just disappears when it restarts: a small "Installing GPU Observe
  update..." window remains on screen and steps through "Waiting for GPU
  Observe to close...", "Copying the new build..." and "Restarting GPU
  Observe...", then closes as the app reopens. If the swap fails, the window
  says so and points at the update log.
- **One EXE, named with its version.** Releases now publish
  `GPU-Observe-<version>.<build>.exe`; the duplicate unversioned download is
  gone, so every download says which build it is.
- **Shared GPU memory has its proper name.** The system-RAM slice now reads
  "Shared GPU memory", the same term Task Manager uses.
- **The spill warning is quieter.** It now needs more than 1 GB of shared GPU
  memory *and* a nearly full card, so an idle desktop or a game with a little
  shared memory no longer raises it.
- **The spill alarm moved off the graph.** The MEMORY value turns red and the
  warning chip stays; the VRAM line keeps its colour.
- **Both tabs show the same memory map.** VRAM Insights and LLM Insights draw
  one shared picture, so a loaded model cannot show two different totals.
- **The model block keeps its real size as the context fills.** The KV cache
  grows beside it instead of appearing to eat the model.
- **MoE models show their CPU experts as the model.** Experts kept in system
  RAM (LM Studio's "experts on system RAM", `--n-cpu-moe`) are named after the
  model instead of showing as an anonymous "Runtime buffer".
- **The model is named wherever its memory lives.** Spilled weights and CPU
  experts on the system-RAM row carry the model's name.
- **The KV cache is drawn where it lives.** The resident cache is a red slice
  on the card; `--no-kv-offload` keeps it on the system-RAM row even when the
  card has room.
- **Every LLM slice is named, and free space is honest.** A model's own runtime
  buffers no longer appear as someone else's "Other apps", and a full card no
  longer claims free VRAM it does not have.
- **Temperatures are colour-coded by heat.** Hot spot is bright red, core
  orange, memory yellow.
- **The window opens smaller and remembers where you put it.** It opens at 86%
  of your desktop (max 1500x980) and restores your last size and position if it
  still fits the screen.
- **Faster default refresh.** The window updates every 0.25 s instead of 0.5 s.
- **The memory-map legend uses plain labels.** Model, Vision engine, Draft
  model, KV cache; the bars themselves keep the real names.
- **Overlapping chart lines are both visible.** Coincident series are nudged
  apart by 2 px instead of hiding each other.
- **Multi-series charts are filled** like the single-line charts.
- **Compute and copy loads stop at 100%** instead of showing more than the card
  can do.
- **The installer offers the desktop icon by default.** The Start Menu shortcut
  is always created; the "Create a desktop icon" box is now checked, and
  unticking it skips the desktop icon.
- Internal housekeeping: GGUF parsing, server discovery and the memory map moved
  into `modules/` (no behaviour change).

### Fixed
- **The LLM timelines stay continuous.** KV-cache pool usage, generation speed
  and prompt processing no longer tear a gap in the graph whenever the server
  missed a reading (a long prompt keeping the GPU busy, a model reload). The
  last value is held until the next reading, and the lines fall to zero when
  the server stops.
- **KV figures are right on hybrid models.** The KV-cache estimate now sums
  each layer's own cache geometry (per-layer KV-head counts, sliding-window and
  recurrent layers, compress ratios) instead of one flat figure, which
  over-counted some hybrid models by more than 20x.
- **The one-card view keeps its share of the model.** Picking a single GPU now
  scales both the weights and the KV cache by that card's measured share of the
  server, so the server-wide KV figure can no longer claim the whole card.
- **Chart headers name the card in the All-GPUs view.** A narrow chart used to
  drop the series names and show bare values; names are now shortened to fit.
- **The installer no longer leaves temporary Setup copies behind.** The wizard
  now closes as soon as the files are in place and the app is launched, instead
  of keeping a `setup.tmp` / `SET*.tmp` process alive on a Finished page. It
  also detects a running GPU Observe through its single-instance mutex and
  writes a Setup log for diagnosis.
- **Warnings follow the measured map.** The LLM tab no longer warns that a KV
  pool is "backed by system memory" from the theoretical overflow when the
  driver reports only a small shared block, and the model details no longer
  call resident weights spilled. The KV warning appears only when the measured
  shared block itself is over 512 MB.
- **KV in system RAM now matches the measured shared memory.** A 265 MB shared
  GPU memory block on an NVIDIA laptop could be drawn as 1.44 GB of KV cache in
  system RAM. The map and the model details now cap the host KV at what the
  driver actually backs with RAM, after the model's own spilled weights.
- **An update can start the new build again.** The updater was handing the new
  process the old PyInstaller extraction folder, so it failed with "Failed to
  load Python DLL ... python313.dll"; those variables are now cleared before
  the relaunch.
- **AMD cards no longer invent VRAM or spills.** Per-process memory is read
  from the counter that reports what is actually in VRAM, so a 16 GB card no
  longer reports 22.7 GB for a 130 MB process or a phantom 6.7 GB spill.
- **VRAM Insights no longer sits blank for ~30 seconds.** The card's own usage
  appears within a couple of seconds while per-process details warm up, then
  the map fills in.
- **The VRAM chart's second line is named correctly.** It reads "Shared GPU
  memory", not "system RAM".
- **Shared memory is no longer painted red.** Red is the KV cache; shared GPU
  memory is amber.
- **The LLM map no longer invents system-RAM KV.** It uses the measured shared
  memory, so a 9B on an 8 GB card reads 0.27 GB instead of 3.09 GB.
- **The process list works on every Windows display language.** It was empty on
  non-English Windows because the GPU counters were read by a translated name.

## [1.0.1] - 2026-12-01

### Added
- **Every build shows its own number.** The version chip's tooltip and the log
  name the exact build, so a bug report can be matched to the binary that
  produced it.

## [1.0.0] - 2026-12-01

### Added
- **VRAM Insights tab** with a live memory map above the process list. It works
  without a model, so the tab is never blank.
- **Model details** moved to the bottom of LLM Insights. The old single bar and
  the system-memory strip were removed because the map already showed the same
  information.
- **App icon and Windows installer** with Start Menu and optional desktop
  shortcuts, plus a normal uninstaller in Apps & features.
- **VRAM spill warning** on the Info tab: shared GPU memory is charted, the
  MEMORY value shows `+X shared`, and a warning chip appears when the card
  overflows.
- **Better AMD sensor coverage** with an optional `amd-smi` fallback when ROCm
  is installed.
- **Opens on the discrete GPU** when an integrated adapter is also present;
  All GPUs is one click away.
- **Vendor colours** on the header badge, GPU-load card and utilisation line.
- **LLM Insights shows what is not on the GPU**: CPU-resident layers, KV cache
  in system RAM, and the memory split by placement.
- **Compute activity chart** for CUDA kernels, compute queues and the DMA copy
  engine.
- **Single-file portable EXE**, with the sampling interval remembered between
  launches.
- **AMD and Intel GPU sensors**, GGUF metadata, and detection of local LLM
  servers.

### Changed
- **64-bit only.** The app, its helper and the installer all require 64-bit
  Windows.
- **Brighter colours** for the model, KV cache and runtime slices, with better
  contrast on the dark panels.
- **Sensor-source labels name the vendor API** (`NVAPI`, `ADL`, `IGCL`) rather
  than a library name.

### Fixed
- **KV-cache occupancy is no longer divided by the slot count** when a server
  runs several slots in parallel.
- **A memory map replaces the per-layer histogram.** It shows how much of the
  model and cache fits on the card and how much is in system RAM.
- **Driver version works on every vendor**, not just NVIDIA.
- **The app no longer stops while an LLM loads** when a model stores some
  metadata as arrays.
- **Quantisation is correct for MoE models** (no more F32 for a Q4 file).
- **LM Studio's auto-fit context is read correctly**, so a 1M-token training
  context no longer becomes a 96 GB cache estimate.
- **Auto-fit servers show an estimated CPU-layer split** instead of a blank.
- **Crashes are logged** to `gpu-observe.log` instead of dying silently.
- **The Info tab reflows instead of scrolling**, and chart headers no longer
  overlap in narrow columns.
- **High refresh rates no longer stutter** the process table.
- **A GGUF that cannot be read is reported** instead of showing only a file
  name.
- **The KV-cache estimate respects `--cache-type-k` / `--cache-type-v`.**

## [0.2.0] - 2026-11-29

### Added
- **LLM Insights tab**: KV-cache occupancy, token throughput (decode and
  prefill), slots, prefix-cache hit rate, and a per-layer estimate.
- **Model tab**: GGUF metadata (architecture, quantisation, parameters, layers,
  context, KV per token), the server port and its flags.
- **Processes tab**: per-process VRAM (dedicated and shared), with each process
  classified as an LLM, game, browser or app.
- **Info tab**: rolling charts for every sensor the card broadcasts
  (temperatures, utilisation, clocks, power, voltage, fan, PCIe).
- **Multi-GPU combined view**: one series per card, a merged process list and a
  server-wide LLM view.
- **Command line**: `--gpu N`, `--once --out file.json` and
  `--shot PATH --tab N`.
- **Portable build** via PyInstaller, with no Python installation needed.

### Changed
- **Default refresh is 0.5 s** (0.1-5 s selectable).
- **Combined view by default**; SLI/NVLink cards are grouped.

### Fixed
- **Clean shutdown order**, so the sensor helper is not left running.
- **Missing sensor values show `--`** instead of crashing.

## [0.1.0] - 2026-11-28

### Added
- Basic GPU monitoring: temperature, utilisation, clocks, power and fan.
- NVIDIA support via `nvidia-smi`.
- A single-file portable EXE.
