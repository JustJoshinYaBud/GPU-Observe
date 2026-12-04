# Changelog

All notable changes to GPU-Observe will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Machine-readable project summaries.** `llms.txt` gives AI agents and search
  crawlers a concise description with the canonical links, and `CLAUDE.md`
  points Claude Code at `AGENTS.md`. The README gained a keyword-led intro, a
  FAQ with the questions people actually search for (per-process VRAM, Shared
  GPU memory, why a model spills, AMD/Intel support) and a Keywords section;
  `AGENTS.md` records the repo About line, topics and social-preview settings
  that GitHub's own search ranks on.

### Changed
- **The setup wizard offers the Desktop icon by default.** The Start Menu
  shortcut was always created, but the "Create a desktop icon" task started
  unticked, so a normal install quietly skipped it. The task is now checked, so
  the app lands in the Start Menu *and* on the Desktop, and the box in the
  wizard is the opt-out. The script installer already defaulted to both
  (`-NoDesktopShortcut` skips the Desktop one).
- **The VRAM Insights map is per process.** With no model loaded the row was
  one blue "VRAM used" block plus an anonymous grey remainder, which read as a
  half-explained bar. `owner_map_tiles()` now names every process holding at
  least 500 MB (`PROCESS_SLICE_FLOOR`) in its own coloured slice and lumps the
  long tail into one labelled "Other apps" block; the largest holder is always
  named, so an idle desktop still reads `dwm.exe` instead of dissolving into
  "Other apps". The legend names every hue, and adjacent same-colour slices keep
  a 1 px seam so a split bar cannot read as one block.
- **Video memory backed by system RAM is called by its Windows name.** The
  generic map's SYSTEM RAM slice read `shared in system RAM`, which describes
  where the memory is rather than what it is; it now reads **Shared GPU memory**
  (the WDDM shared counter, summed across the card's processes). The model map's
  KV-cache slice keeps its `KV cache` label.
- **The Temperatures chart carries the heat in its colours.** Hot Spot is bright
  red (`#ef4444`, the app's red), the core is orange (`#fb923c`) and the memory
  junction stays yellow (`#facc15`) - the order that matters, since the hot spot
  is what throttles. The three live in `TEMP_HOT` / `TEMP_GPU` / `TEMP_MEM`,
  used both where the chart is built and by `_configure_chart_series`, so a view
  switch cannot drift the palette back.
- **The window opens smaller, and remembers where you left it.** It opened at
  94% of the desktop (up to 1640x1080), which on a 1080p laptop is effectively
  the whole screen, and it forgot any resize on the next launch. `window_size()`
  now gives 86% of the available area capped at 1500x980 (floor 980x640, and
  clamped to the screen so a small or high-DPI display can never make the window
  taller than the desktop), centred, and `closeEvent` stores the geometry in
  `gpu-observe.ini`: the next launch reuses it as long as it still fits the
  screen it opens on - a window sized on a 4K display is discarded rather than
  clamped when it opens on a laptop.
- **The VRAM spill warning starts at 1 GiB** (`SPILL_WARNING`), up from 256 MiB
  via 512: WDDM keeps 0.3-0.7 GB of shared GPU memory mapped when nothing is
  wrong - 0.64 GB measured on an idle RX 7800 XT with 13 GB of VRAM free - so
  both earlier thresholds lit up a healthy desktop. The chart chip, the red
  MEMORY value and the VRAM-Insights "spilling out of VRAM" caption all use the
  one constant, and the alarm still needs the card out of room as well, not just
  a sizeable block.
- **The default polling interval is 0.25 s** (`DEFAULT_INTERVAL`), down from
  0.5 s, so the window updates four times a second out of the box. A saved
  `interval` in `gpu-observe.ini` still wins, and the dropdown keeps 0.1-5 s.
- **The memory-map legend is a plain descriptor again.** The legend row above
  the bars reads `Model`, `Vision engine`, `Draft model`, `KV cache`; the bars
  themselves still carry the real model and draft names, so a long GGUF
  filename can no longer crowd the legend out of the panel.
- **The memory-map palette is spread out and follows the entity.** The model
  stays blue, Vision green and the KV cache red on both rows; the generic
  Shared GPU memory block is amber (host-visible memory, not the cache) and the
  Model-details CPU/CPU-KV segments keep their warning colours. The previous blue / teal / violet run read as one cool
  smear on the dark panel, especially with a small `mmproj` slice between the
  text and KV blocks.
- **The map names slices by what they are.** The model slice is labelled with
  the model name, the projector **Vision**, and the cache **KV cache**. A spill
  is the same entity on the SYSTEM RAM row, in the same colour; the row and
  the ⚠ warning are what mark it, not a recolour.

### Fixed
- **The VRAM Insights map no longer sits blank for ~30 s on a cold session.**
  The map is driven by per-process counters, and a cold PDH session needs tens
  of seconds to enumerate a game's instances (hundreds of engine/adapter
  instances; a direct helper run once filled 156 process rows at ~18 s). The
  helper published nothing until that whole snapshot was done, so the map sat
  on its "waiting" panel even though the card's own usage was already measured.
  The helper now publishes the adapter-level counters on their own pass (a
  handful of instances, ~1 s), and while per-process rows have not arrived the
  map draws the card's measured usage unattributed - `in use 5.6 GB` + free,
  with `per-process counters still collecting…` in the caption - upgrading to
  the attributed view the moment rows arrive. The process table's caption says
  the same.
- **MoE CPU weights are the model, not "runtime".** With `--n-cpu-moe` (LM
  Studio's experts-on-system-RAM setting) the map hid the loader's planned CPU
  weights entirely - `ram_text` only carried unplanned spill - so ~9.7 GB of a
  35B MoE showed as a giant grey "Runtime buffer" block and the model seemed to
  have vanished. `read_gguf()` now itemizes the expert FFN tensors
  (`expert_bytes`, `moe_layers`), `--n-cpu-moe N` converts to `N x per-layer`
  bytes on the CPU, and the SYSTEM RAM row draws them blue and named after the
  model. The VRAM row then shows the model's real GPU share - 6.72 GB of a
  19.71 GB file with `-ngl 21 --n-cpu-moe 8` - beside a KV cache that finally
  has room (5.25 GB resident of the 6.10 GB pool).
- **A filling context no longer shrinks the model block.** The map split the
  process's resident block by KV *usage* (`kv_vram = min(kv_used, resident)`,
  weights take the rest), so every prompt moved bytes off the model - ~11.8 GB
  of weights became ~8 GB while the context filled, and the cache looked like it
  was eating the file. It splits by *allocation* now: the weights claim their
  file size first, the cache gets the room that is left capped at its pool, and
  KV that is in use with no resident slice is drawn red on the SYSTEM RAM row.
  Occupancy moves with every prompt, allocation does not - so the model block
  stays at its real size, and on a card this full the cache has no resident
  room of its own to take in the first place.
- **Coincident chart series are drawn side by side.** The GPU and memory
  temperatures are routinely identical, and the later series painted straight
  over the earlier one - the red GPU line simply was not there, just the yellow
  line and the legend. `HistoryChart._separate` nudges each later series down
  2 px where it lands on a line already drawn, so both edges stay visible; the
  values are untouched and the header still shows them exactly. This is the
  Info tab's Temperatures chart, and every other multi-series chart with it.
- **One memory map, projected onto both tabs.** VRAM Insights and LLM Insights
  each built their own two bars from different numbers - the LLM tab from the
  loader's plan (model file, `-ngl`, KV pool), the VRAM tab from measurements -
  so one loaded model read as `15.98 GB in VRAM, 100% used` on one tab and
  `12.64 GB, 92%` on the other. `_compute_memory_map()` now builds the tiles
  once per payload and both tabs draw them unchanged; `_llm_model_inputs()` is
  the single reader of the server's flags, the GGUF header and `/slots`.
- **The model is named wherever its memory sits.** The host-backed block was
  an anonymous amber `shared in system RAM`; for an over-committed model most
  of it is the model itself, so the SYSTEM RAM row now draws it blue and named
  (`Qwen3.6-35B-A3B 8.51 GB`) with the unexplained remainder - staging heaps,
  command buffers - as a grey `Runtime buffer` slice.
- **The KV cache is drawn where it lives.** The cache in use is resident first
  (it sits beside the attention kernels), so it is a named red slice on the
  VRAM row; and the model details no longer charge the model's spilled weights
  to the cache - `KV in system RAM` was the old name for bytes that were
  weights.
- **Per-process VRAM is read from the resident counters, so AMD cards stop
  inventing VRAM and spills.** The helper summed
  `\GPU Process Memory(*)\Dedicated Usage`, which counts bytes a process has
  *committed*, not bytes that are in VRAM - a counter Microsoft documents as
  over-reporting (KB4490156) and warns that Task Manager's Details pane shows
  too. On a 16 GB RX 7800 XT it read **22.7 GB for AMDRSServ** (a 130 MB
  process) and 30 GB across all processes, while the card itself reported
  2.9 GB in use; the VRAM Insights map then drew a full card and "shed" the
  impossible remainder into a **6.7 GB system-RAM block**, a spill that never
  happened. The helper now reads `Local Usage` / `Non Local Usage` (Windows 10
  1903+, resident bytes; their sums match the adapter's own counters) and only
  falls back to the committed pair on older builds, naming what it used in the
  log (`per-process memory counters: local`). `normalize_process_vram()` covers
  a driver that still over-reports: a row claiming more than the whole adapter
  is dropped from the totals and shown as `--` with the reason in its tooltip,
  and rows that still overshoot are fitted to the card, marked `~` and
  captioned "estimated". The generic map also caps its block at `vram_total`,
  so no driver figure can become a fabricated CPU spill again.
- **The Info tab's VRAM chart stops calling shared VRAM "system RAM".** The
  second series on "VRAM usage" is the WDDM shared figure - the part of the
  GPU's working set that lives in system RAM - but it was labelled and coloured
  like machine-RAM utilisation, so it read `system RAM 0.65 GB` beside a
  "System memory used" chart saying `19.8 GB` of 64 GB. It is now **shared GPU
  memory**, in the map's amber (`SEG_CPU`), so both tabs use one word and one
  colour for one quantity.
- **VRAM Insights paints shared memory amber, and names its holders.** The
  biggest-process map used the KV-red spill colour for any host-visible block,
  so an idle card with a game (cod.exe: 6.06 GB VRAM, 0.48 GB shared) showed a
  red bar on the SYSTEM RAM row as if something had gone wrong. Red now means
  the KV cache and nothing else; the shared block wears `SEG_CPU` (amber), and
  the caption lists who holds it (`shared by cod.exe 0.48 GB`, `+N more`). The
  legend also stops listing "Other apps" twice when both rows have grey.
- **Shared GPU memory is only an alarm when the card is actually full.** WDDM
  hands out system-backed memory on request (D3D staging and upload heaps), so
  a game can hold 0.5 GB of it with 1.9 GB of VRAM free - which the 512 MiB
  rule alone called a spill. `spill_state()` now needs both halves: over
  `SPILL_WARNING` **and** under 5% free (floored at 256 MiB), summed across
  the card's processes. The MEMORY number, both chart chips and the caption
  all use it; the slice's colour no longer doubles as the alarm.
- **The KV cache's "in system RAM" figure now matches the driver.** The LLM
  map's host share is the measured WDDM shared counter (the same number as the
  Info tab's `+X shared` and Task Manager's shared GPU memory) and the VRAM
  share is whatever the card has room for. A KV estimate that over-reports -
  slots sharing a cached prefix, `--ctx-checkpoints`, a pool that is reserved
  rather than filled - is no longer painted as system RAM just because the
  card could not take it back; on a 9B in 8 GB the map claimed 3.09 GB
  host-side against a measured 0.27 GB.
- **Every LLM slice on the VRAM row is named, and a full card tells the
  truth about free space.** The LLM map is fed one process's dedicated usage,
  so the bytes that process holds beyond the GGUF file and the KV estimate
  (CUDA context, compute buffers) used to be painted as a grey *Other apps*
  slice - on a card where nothing else held VRAM - and `free` was computed
  without them, so the row summed to 8.26 GB on an 8 GB bar. The remainder is
  now its own named slice, **Runtime buffer**, in the same near-white the
  Model-details segments use for `runtime` (the blue model block keeps the
  real file size; the caption still says `+X runtime in VRAM`), and `free`
  comes from the driver's measured figure. The whole-adapter map still shows
  real other apps, now with a truthful free figure.
- **KV-on-CPU is now explicit.** `--no-kv-offload` is parsed, so the KV cache
  stays on the SYSTEM RAM row even when the card has free space; the caption
  says `KV cache on CPU`. The map labels the slices by entity (model name,
  Vision, KV cache) and keeps their colours on both rows, instead of one
  undifferentiated "shared" block. The always-on VRAM Insights map reuses the
  same split. A tiny non-zero slice also gets a 2 px minimum so it cannot
  vanish. The parser now records `--n-cpu-moe`, `--load-mode` and
  `--spec-type` as well.

### Added
- **One window, one helper.** A named mutex
  (`Local\GPU-Observe-single-instance`) refuses a second GUI launch with an
  "already running" message; `--once` is unaffected and `--shot` refuses
  non-modally. The sensor helper is assigned to a Windows job object with
  `KILL_ON_JOB_CLOSE`, so a crash or hard `os._exit` cannot orphan
  `sensor-host.exe`.
- **Speculative draft models are their own slice.** `--spec-draft-model` (plus
  `--draft-model` / `-md`) is parsed, the draft GGUF header is read, and the
  map draws the draft in **magenta** next to the blue target model. The model
  details gain a **Draft** cell and a note with the draft name, quantisation and
  size; the target/draft totals are both included in the memory math.
- **The model is now split into text weights and its vision encoder.** A
  multimodal llama.cpp-family server passes its projector as a separate
  `--mmproj` GGUF, so that file's size is the vision allocation; when a model
  bundles vision tensors instead, the GGUF reader classifies them (`v.` / `mm.`
  / `vision_tower` / `multi_modal_projector`, …) and sums their bytes. The LLM
  Insights memory map draws the **vision encoder** as its own green slice beside
  the text weights, the caption reads `X text + Y vision`, and the model
  details gain **Text weights** and **Vision** cells (the tooltip names the
  mmproj). `--no-mmproj-offload` moves the vision slice to the SYSTEM RAM row;
  a text-only model still reads `5.38 GB` / `--`, with no guesswork.

## [1.1] - 2026-12-01

### Added
- **Pushing is opt-in.** `.githooks/pre-push` now refuses any push that does not
  carry `GPU_OBSERVE_PUSH_APPROVED=1`, so a build or a local commit can never
  publish itself to GitHub by accident. Local commits are unaffected; when a
  push is wanted, run `GPU_OBSERVE_PUSH_APPROVED=1 git push`.
- **The patch number is the build number.** `APP_VERSION` is the release line
  (`1.1`); every build stamps its own patch (`1.1.1`, `1.1.2`, ...) from the
  same counter, so the app, the EXE, the Setup EXE and the release tag all name
  the same build. CHANGELOG.md only gains a section when the release line
  changes (`## [1.1]`), and any build of that line reuses it as its release
  notes.
- **`GPU_OBSERVE_NO_UPDATE=1`** disables the startup update check, so smoke
  testing an older build can never download and swap itself mid-test.
- **The gate fails if any shipped file still names another version.** Every
  `x.y.z` literal in the shipped text files must belong to the current release
  line (CHANGELOG history, tests and quoted third-party versions are
  allowlisted), so a release can no longer go out with an old number still
  sitting in `AGENTS.md`, in `ARCHITECTURE.md` or in the Inno Setup header. It
  runs in every mode, including `--release`.
- **Other local LLM servers are understood now, not just LM Studio.** One
  command-line parser covers llama.cpp (`-ngl`, `-c`, `-m`), KoboldCpp
  (`--gpulayers`, `--contextsize`, a positional `model.gguf`), TGI
  (`--model-id`, `--max-total-tokens`) and vLLM (`--model`,
  `--max-model-len`). The worker reads the ports the server is **listening
  on** (it used to read a `ports` key nobody filled), so a server that never
  passes `--port` - Ollama's runner, for one - is probed instead of guessing
  8080. The probe speaks two protocols: llama.cpp `/slots` (slots, tokens, KV
  occupancy) and, when that is absent, vLLM's `/metrics` (KV-cache %, running
  requests, tok/s from the counters), so LLM Insights fills in on a vLLM box.

### Removed
- The GPU-Z credit in `CREDITS.md`, the non-affiliation note in the README and
  the "Provenance" section: that screenshot was a brainstorming reference, no
  code, asset or idea from it is used, and it does not belong in the credits.

### Fixed
- **The process list works again - on every UI language.** The collector read the
  Windows GPU counters through `System.Diagnostics.PerformanceCounter`, which
  resolves category names through the UI language and cannot see the PerfLib v2
  providers the GPU counters live in. It returned nothing at all, so the VRAM
  Insights table was empty even on English Windows. `GpuCounterSource` now uses
  PDH's `PdhAddEnglishCounterW` - the API Task Manager uses - on the English
  paths `GPU Process Memory` / `GPU Engine` / `GPU Adapter Memory`, so
  localisation is a non-issue and the rows come back.
- `AGENTS.md`, `ARCHITECTURE.md` and `install/gpu-observe.iss` still quoted the
  previous release number in prose and in the ISCC example; they now follow the
  current one, and the build-stamp examples read `<version>.<n>` so a bump does
  not strand them.
- The listening-port fallback for the model server was dead code (`ports` was
  read in three places, written nowhere); it works now.

### Changed
- **The spill alarm moved off the graph.** The VRAM line no longer turns red -
  the MEMORY card's number does, and the warning chip is unchanged. Red on top
  of the red system-RAM line read as a third series rather than an alarm.
- **Multi-series charts are filled too.** Temperatures, engine loads, compute
  and PCIe RX/TX now have the same gradient as the single-line charts, lighter
  when several series share the plot, with every fill drawn beneath the lines.
- **Compute and copy loads are clipped to 100%.** The sensor library adds
  several engine instances up under one name, which is why the chart read 144%
  during a llama.cpp generation; a utilisation axis that runs past its own 100%
  makes no sense.
- **A build starts from a commit.** `build.bat` refuses to run when the working
  tree has uncommitted changes (`GPU_OBSERVE_ALLOW_DIRTY=1` overrides), so an
  artefact always corresponds to a commit - local is enough, nothing is pushed.
- **`build.bat` is the whole build.** One portable script finds a 64-bit
  Python, installs the pip dependencies, installs Inno Setup per-user when it
  is missing (winget, else the official installer), then builds the collector,
  the portable EXE **and** the Setup EXE - no admin rights, no machine-specific
  paths. `tools/build-app.bat` now always chains the installer
  (`GPU_OBSERVE_NO_INSTALLER=1` opts out), so the two artifacts cannot drift.
- Version bumping: `APP_VERSION` (`major.minor`) and the CHANGELOG section move
  only for a minor/major release; each build takes the next patch. Tags are
  `v<major>.<minor>.<build>` and the release body comes from the release-line
  section.

## [1.0.1] - 2026-12-01

### Added
- **Every build now carries a build number.** `APP_VERSION` changes only when a
  release is cut; the build number changes on every build. `tools/version.py
  --next-build` reserves it (CI uses `github.run_number`, local builds increment
  a gitignored `.build-number` counter), and it is stamped into the EXE's file
  version (`1.0.1.42`), the Setup EXE (same number, so the pair can be matched)
  and the app itself - `gpu-observe.log` opens with
  `build=1.0.1.42 2026-12-01 20:44 (ci)` and the version chip's tooltip shows
  it. Two builds of the same release can no longer be confused in a bug report.
- **`tools/preflight.py` - one gate before every push and release.** It checks
  the 64-bit interpreter, the files the build needs, version agreement
  (`APP_VERSION`, `version_info.txt`, CHANGELOG, README, both installers), that
  every repository URL names the same owner, that no build output or runtime
  state is tracked, that README links resolve, the code invariants (PyQt6 only,
  the diagnostics strings, the x64 guard), that the workflow still runs the gate
  and still attaches the release assets, the local git state (`--release`: clean
  tree, tag at HEAD, newest CHANGELOG section), optionally the built EXE
  (`--artifacts`), and finally pyflakes + pytest.
- **A pre-push hook** (`.githooks/pre-push`, installed with
  `tools\install-hooks.ps1`) that runs the gate on every push and switches to
  `--release` mode when a `v*` tag is being pushed. `SKIP_PREFLIGHT=1 git push`
  bypasses it once.
- The gate runs in CI too: `build.yml` replaced its separate lint and test steps
  with `python tools/preflight.py --ci`.
- `tests/test_preflight.py` proves the gate catches what it claims (stale
  repository owner, build output in git, dead README screenshot, missing
  CHANGELOG section) rather than trusting it.

### Fixed
- `install/install.ps1` no longer carries a hard-coded version fallback. It used
  to write `0.2.0` into *Apps & features* whenever the installed EXE did not
  expose a `FileVersion`, which made a 1.0.0 install look like an old build; it
  now falls back to the release tag it downloaded.

### Changed
- `install/gpu-observe.iss` pointed `AppURL` at `github.com/zambo/gpu-observe`;
  the installer's links now go to the real repository (caught by the new slug
  check).
- A release can no longer be published from a tree labelled with an older
  version. A test asserts that `APP_VERSION`, `version_info.txt`, the top
  CHANGELOG section, the README version chip and the installer script all agree,
  and CI (`Tag matches APP_VERSION`) refuses to build a `v*` tag that does not
  match `APP_VERSION`.

## [1.0.0] - 2026-12-01

### Added
- **The Processes tab is now "VRAM Insights", with a live memory map above the
  table.** The map works without a model, so the tab is never blank: it picks
  the process holding the most GPU memory, draws it against the card's capacity
  and shows any system-backed (shared) memory in red on a SYSTEM RAM row scaled
  to real RAM, next to every other app.
- **The model details moved to the bottom of LLM Insights**, under a splitter
  that keeps the KV/throughput charts at their height. The single
  weights/KV/runtime bar and its legend are gone - the two capacity bars show
  placement more clearly, so the bar only duplicated them.
- **The system-memory strip under the tabs is gone.** It repeated the memory
  map's RAM row and the Info tab's system chart; the status bar still carries
  `RAM x / y · CPU n%`.
- **App icon.** `assets/gpu-observe.svg` (blue tile, card, fan, PCIe fingers)
  renders to a multi-size `assets/gpu-observe.ico` used by PyInstaller
  (`--icon`), by Inno Setup (`SetupIconFile`) and by source runs
  (`icon_path()` + `setWindowIcon`).
- **Windows installer.** `install/gpu-observe.iss` builds a proper Setup EXE
  with Inno Setup (`tools\build-installer.bat`): per-user by default, Start Menu
  and optional Desktop shortcuts, a normal *Apps & features* uninstaller, and
  cleanup of the app's `gpu-observe.ini` / `gpu-observe.log` on uninstall. CI
  builds it on every run and attaches it to tagged releases.
- **VRAM spills are called out on the Info tab.** The VRAM chart plots
  system-backed GPU memory as a second, red (`#f87171`) series. Once more than
  256 MiB spills the VRAM line itself turns red, the axis grows to fit the spill
  if it is larger than the card, and a "⚠ Warning: VRAM capacity exceeded" chip
  appears in the plot's top-right corner, solid until the spill clears. The
  MEMORY card adds `+X shared` under the total.
- Optional **amd-smi fallback** for AMD machines with ROCm installed: when the
  tool is on `PATH` it fills what ADL leaves blank (gfx/memory activity, edge and
  hotspot temperature, socket power, GFX clock, fan) without overriding the
  helper's values, cached 5 s, 2 s timeout, auto-disabled after three failures.
  The Info caption then reads `source: amd-smi + ADL`.
- `TESTING.md`: a tester-facing checklist (what to exercise, what to send back)
  plus a refreshed `AGENTS.md` covering the diagnostics in `gpu-observe.log`,
  the default-view rules and a pre-handoff checklist.
- The app opens on the **primary discrete GPU** whenever an integrated adapter is
  also present (Intel UHD/Iris, AMD APU Radeon, Core Ultra Arc) - including AMD
  APU + Radeon RX machines, where the APU's BIOS carve-out makes its memory look
  "dedicated". With two discrete cards the one with the most VRAM wins, and
  *All GPUs* stays one click away in the dropdown.
- The header badge, the GPU-load readout and (single-card view) the utilisation
  chart now wear the card maker's colour - green NVIDIA, red AMD, blue Intel,
  neutral for a mixed "All GPUs" view. The brand colours are lightened just
  enough to clear 4.5:1 contrast on the dark panels, and a test enforces it.
- LLM Insights shows how much of the model is *not* on the GPU: the per-layer
  histogram draws CPU-resident layers in amber, the caption reports
  "N/M layers on CPU (~X GB in system RAM)", and a ⚠ warning appears in the
  notes when llama.cpp's `-ngl` leaves layers behind or when the process has
  more than 512 MiB of VRAM backed by system memory.
- The **Model tab's memory bar is placement-aware** (`llm_segments()`): it splits
  into weights / *weights on CPU (N/M layers)* (amber, from `-ngl` only - a
  residency estimate would paint a confident block the Insights tab labels `≈`),
  *KV in VRAM* (violet) / *KV in system RAM* (red, the measured shared bytes,
  capped at the live occupancy from `/slots`) / *KV reserved* (dim - allocated
  pool not touched yet) / runtime. The legend quotes bytes and percentage per
  segment, and a ⚠ note appears when either spill exceeds 512 MiB.
- A **Compute activity** chart on the Info tab: CUDA kernels (NVIDIA) and the
  compute queues on AMD/Intel, plus the DMA copy engine, read from the Windows
  GPU Engine counters (`D3D Compute_N` / `D3D Cuda` / `D3D Copy`) that the helper
  already collected but discarded. Measured at 94% while generating with
  llama.cpp on an RTX 4060. The axis is 0-100% but grows past it, because the
  counters sum every queue (144% peak observed).
- Single-file portable build (`dist/GPU-Observe.exe`): the sensor helper, Qt,
  Python and the licence texts are embedded and unpacked at run time.
- The sampling interval is remembered between launches (`gpu-observe.ini`
  next to the EXE, or the per-user store when the folder is read-only).
- Support for Intel GPU sensors via IGCL (Intel Graphics Command Center)
- AMD GPU sensor support via ADL libraries (untested on retail hardware)
- GGUF model metadata parsing from header only (no weights read)
- LLM server detection and model introspection (llama.cpp `/slots`, LM Studio, vLLM, etc.)

### Changed
- The app is now **64-bit only**, enforced in three places: `tools\build-helper.bat`
  compiles the helper with `/platform:x64` (matching LibreHardwareMonitorLib,
  which only ships as a 64-bit assembly), `tools\build-app.bat` aborts unless the
  interpreter is 64-bit, and a packaged build that somehow ends up 32-bit refuses
  to start (`require_64bit()`, `--once` exits with status 2). Source runs on a
  32-bit Python only warn, since they simply get no sensors.
- Migrated the GUI from **PyQt5 to PyQt6 / Qt 6**: scoped enums, `QShortcut`
  moved to `QtGui`, `QFontMetrics.horizontalAdvance`, `QSettings.Format`,
  table modes from `QAbstractItemView`, and the removed high-DPI attributes
  dropped (Qt 6 scales by default). Qt 6 is the maintained line and, like
  PyQt5, GPLv3 — the licence texts now ship in `licenses/pyqt6` and
  `licenses/pyqt6-sip`. The Processes table also keeps a readable width for the
  process-name column, which Qt 6 had started eliding.
- Brighter, higher-chroma colours for the weights / KV-cache / runtime split in
  the Model tab and LLM Insights. The old pastel blue and violet and the dark
  slate grey washed together on the `#131418` panels; the Model legend now also
  colours each swatch and label to match its segment, and every segment colour
  is checked for WCAG contrast in the test suite.
- Replaced `gputaskman` dependency with native Windows APIs: DXGI for adapter info,
  Windows GPU performance counters (`GPU Process Memory`, `GPU Engine`, `GPU Adapter Memory`)
  for per-process VRAM and utilization.
- The sensor-source label now names the vendor API actually used
  (`NVAPI` / `ADL` / `IGCL`, with `nvidia-smi` when it contributes) instead of
  the linked library, which is only an implementation detail.
- Sensor helper rewritten in C# 5 (no string interpolation, no expression-bodied members)
  to ensure compatibility with Windows' `csc.exe` from the .NET Framework 4.x runtime.

### Fixed
- **KV-cache occupancy is no longer divided by the slot count.** Every llama.cpp
  `/slots` entry reports the *whole* (unified) `n_ctx`, so with `--parallel 4`
  the four 150k figures were summed into a 600k denominator and a 21% cache
  showed as 5%. Occupancy now uses the largest capacity and the summed tokens,
  which matches the driver's own `shared_bytes` column.
- **The per-layer histogram is now a memory map: two capacity bars.** Thirty-two
  identical bars said almost nothing - every layer has the same weights and the
  same KV slice - and a large context can exceed the VRAM left after the weights,
  which WDDM then backs with system RAM even though every weight layer is on the
  GPU; the old chart drew that case exactly like a perfectly resident model. LLM
  Insights now draws a **VRAM** bar (weights blue / the KV it holds violet / free)
  and a **SYSTEM RAM** bar scaled to total memory (the model's spill - KV in red,
  CPU-resident weights in amber - then *other apps* and free), each labelled with
  its capacity and fill percentage. So you can see at a glance that only ~2.5 GB
  of KV fits on the card after the weights, that ~3.5 GB of it is parked in RAM,
  and how that compares with everything else running.
  The tiling is `memory_map_tiles()` (pure, unit-tested; RAM uses the measured
  shared bytes and `system.ram_used`, VRAM the driver's dedicated usage); a ⚠
  warning appears when either spill happens, and the auto-fit layer estimate
  counts only the *resident* KV instead of subtracting the whole pool, which used
  to claim every layer was on the CPU.
- The driver version works on every vendor and now comes from the **exact PnP
  device**: `nvidia-smi` still wins on NVIDIA; otherwise the present display
  devices under `Enum\PCI` are read through each device's `Driver` pointer (the
  PCI instance itself rarely carries `DriverVersion`), with the display-class
  name scan as the fallback. Present-only means a removed card's stale driver
  can no longer answer, and only if both lookups miss does the header say
  `Driver --`. NVIDIA keeps its familiar `nvidia-smi` form (`621.40`).
- The app no longer stops while an LLM is loading. Some GGUFs store metadata we
  assumed was scalar as *arrays* - Inkling-2-Mini keeps
  `attention.head_count` per layer - which raised inside the sampler's KV maths
  (`embedding // heads` on a list) and killed collection. `_scalar_int()` now
  normalises those fields, one unreadable process is skipped and logged instead
  of stopping the worker, and a sampler failure writes its traceback to
  `gpu-observe.log` (the packaged build has no console to print to).
- Quantisation comes from the dominant tensor type by *element count*, so MoE
  checkpoints no longer report `F32` for a `Q4_K` file.
- LM Studio's `--fit-ctx` is read as the running context, so a model whose
  trained context is 1M no longer produces a 96 GB KV-pool estimate.
- LLM Insights: with auto-fit servers (which pass no `-ngl`) the CPU-layer split
  is estimated from VRAM residency and labelled `≈… (estimated from VRAM)`
  rather than staying blank.
- Silent deaths are a thing of the past: Qt warnings/criticals and uncaught
  thread exceptions are appended to `gpu-observe.log`, an `LLM view:` line
  records which model servers the Model tab picked up, and the start line
  carries the executable's build time so two builds can be told apart.
- The Model-tab picker could render a stale server when several appeared at
  once: `setCurrentIndex()` was called with signals unblocked while
  `_llm_procs` still held the previous list.
- The Info tab no longer needs scrolling. Cards broadcast anything from four to
  a dozen values, and the old fixed 2x6 grid pushed the last rows below the
  fold. Charts now re-flow into 1-5 columns based on the window size (rows never
  shorter than 104 px, cells aimed at a 2:1 aspect), so every chart stays on
  screen when you resize - including at the 980x640 minimum window size.
- Chart headers no longer paint over each other in narrow columns: the legend
  moves to a second line when it doesn't fit beside the title, and drops to
  values only when even that is too wide.
- The driver version and sensor-source label no longer flash: an inventory
  refresh used to drop the `nvidia-smi` index for one tick, and a failed
  `nvidia-smi` call blanked the cached values.
- High refresh rates no longer make the UI stutter: the process table updates
  cells in place instead of rebuilding every row, and unchanged labels/bars are
  no longer repainted on every tick.
- GGUF header parsing no longer desynchronises on large metadata arrays
  (tokenizer vocabularies and merge tables have 100k+ entries). Previously the
  whole parse was abandoned, leaving the Model tab with dashes for
  architecture, quantisation, parameters, layers and KV size.
- GGUF headers are now memoised per file (path + mtime + size), so the live
  poller no longer re-reads a multi-GB model header every few seconds.
- KV-cache size estimates honour `--cache-type-k/-v` (for example `q8_0`)
  instead of always assuming an fp16 cache.
- The Model tab notes when a GGUF header cannot be read, instead of silently
  showing only the file name and size.

### Removed
- `gputaskman` as a Python dependency — its collectors were replaced by native APIs.
- The LibreHardwareMonitor GUI application (no longer needed; only the library is used).

## [0.2.0] - 2026-11-29

### Added
- **LLM Insights tab**: KV-cache occupancy, token throughput (decode/prefill), slot utilization,
  prefix cache hit rate, per-layer weight/KV footprint estimate.
- **Model tab**: GGUF model metadata — architecture, quantisation, parameters, layers, heads,
  context size, KV bytes-per-token, server port and runtime flags.
- **Processes tab**: Per-process VRAM breakdown (dedicated + shared), kind detection (LLM/game/browser/app).
- **Info tab**: Rolling charts for every sensor value the GPU broadcasts — temperature (GPU/hot spot/memory),
  utilisation, clocks, power, voltage, fan, PCIe RX/TX.
- Multi-GPU "combined" view: one chart series per card, merged process list, server-wide LLM view.
- CLI flags: `--gpu N` (isolate one adapter), `--once --out file.json` (debug snapshot),
  `--shot PATH --tab N` (save a screenshot of the UI).
- Portable build support via PyInstaller (`dist/GPU-Observe.exe`) — runs without Python installed.

### Changed
- Default polling interval: **0.5 s** (configurable 0.1–5 s via `--interval`).
- Sensor sampling floor: **100 ms** (the helper never goes below this, even if the UI requests faster).
- Combined-by-default multi-GPU mode; SLI/NVLink cards are grouped by normalised model name.

### Fixed
- Shutdown ordering: worker thread stops *before* the sensor helper to prevent zombie processes.
- Performance counter categories are English-only — on localised Windows, the Processes table may stay empty.
  (A workaround would be `PdhAddEnglishCounter` via P/Invoke.)
- Not all cards broadcast every sensor; missing values now render as `--` instead of crashing.

## [0.1.0] - 2026-11-28

### Added
- Basic GPU monitoring: temperature, utilisation, clocks, power, fan.
- NVIDIA-only via `nvidia-smi`; AMD/Intel support added in 0.2.0.
- Single-file portable EXE build.
