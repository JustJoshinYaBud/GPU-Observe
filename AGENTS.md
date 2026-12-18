# AGENTS.md — cold start

Everything a fresh agent needs to work on GPU-Observe without re-deriving it.
If something here contradicts the code, the code wins — then fix this file.

## TL;DR

A PyQt6 GPU monitor (`gpu_observe.py`, the front interface, ~5.3k lines,
v1.1) plus a tiny C# helper (`helper/sensor_host.cs`) that does all the
measuring. The helper prints one JSON line per sample on stdout; Python reads
it and feeds the UI. The pure, testable logic lives in the `modules/` package
(vendor identity, GGUF parsing, server discovery, the memory-map split) and is
imported back into the monolith, which re-exports the names so
`gpu_observe.<name>` keeps working. No Python dependencies beyond **PyQt6**
and **psutil**, no kernel driver.
Everything is 64-bit: Qt 6 has no 32-bit Windows builds and the helper's
LibreHardwareMonitor assembly is PE32+.

* Run from source: `Run GPU-Observe.bat` (needs `pip install -r requirements.txt`)
* Build everything: `build.bat` - it finds a 64-bit Python, installs the pip
  dependencies, compiles the helper, then builds the app **and** the Setup EXE
  → `dist\GPU-Observe.exe` + `dist\GPU-Observe-<version>.<build>-Setup.exe`
  (`tools\build-app.bat` always chains the installer; `GPU_OBSERVE_NO_INSTALLER=1` skips it).
  Every stage skips itself when its inputs did not change - a no-change build is
  ~3 s - so `GPU_OBSERVE_FORCE_HELPER=1`, `GPU_OBSERVE_FORCE_APP=1` and
  `GPU_OBSERVE_FORCE_INSTALLER=1` rebuild a stage regardless. PyInstaller's
  workpath (`build\`) is its cache: never add `--clean` or delete it.
  The whole build (build.bat relaunches itself) runs at **low (idle)**
  priority, so PyInstaller's ~30 s of single-threaded CPU takes strictly third
  place: it only runs on cores nothing else wants, and gets them all back the
  moment the machine is idle - which also means a busy desktop can starve it.
  `GPU_OBSERVE_PRIORITY=belownormal` is the middle setting (yields, but keeps
  making progress under load); `normal` opts out.
* Quick health check: `dist\GPU-Observe.exe --once --out snap.json`
* Render any tab headless: `... --shot out.png --tab 0..2`
* Gate before any push: `py -3.13 tools/preflight.py` (also `--release`, `--ci`)
* Tests: `py -3.13 -m pytest tests -q` — 235, none need a GPU
* Every build is stamped `<APP_VERSION>.<build>`: CI uses `github.run_number`, local
  builds increment `.build-number` (`tools/version.py --next-build`)
* **Never push unless the user asks.** The pre-push hook refuses anything without
  `GPU_OBSERVE_PUSH_APPROVED=1`; local commits are always fine.
  "Build locally", "squash the history", "fix that" and "commit it" are NOT
  permission to push. Only an explicit "push"/"upload"/"release" is.
* **Never commit or build unless the user asks either.** Make the edits, then
  stop and report; the user decides when to commit and when to build. The order
  is always: edit -> user says commit -> commit -> user says build -> build.
  `build.bat` enforces the "commit first" half: it refuses to run with
  uncommitted changes (`GPU_OBSERVE_ALLOW_DIRTY=1` overrides for a throwaway
  local build), because an artefact must be reproducible from a commit.
* Smoke-testing an older build: `GPU_OBSERVE_NO_UPDATE=1` stops it updating itself
* **One window, one helper.** A named mutex (`Local\GPU-Observe-single-instance`)
  refuses a second GUI launch; `--once` bypasses it and `--shot` refuses
  non-modally. The helper runs in a Windows job with `KILL_ON_JOB_CLOSE`, so a
  crash or hard `os._exit` kills it too - no orphaned `sensor-host.exe` pile.

Shipping is **one EXE**. On first launch it writes `gpu-observe.ini` (interval)
and `gpu-observe.log` next to itself, and opens on the **primary discrete GPU**
(`All GPUs` is one click away in the dropdown). `TESTING.md` is the manual
checklist to hand to whoever tests a build.

## Cold start

1. `py -3.13 tools/preflight.py --ci` - the gate: the structural checks plus the
   235 tests. Green, or stop and read the named files.
2. `Run GPU-Observe.bat` - the real window. On this machine it opens on the
   discrete card with live numbers in ~2 s.
3. `dist\GPU-Observe.exe --once --out snap.json` (after a build) - `adapters`,
   `sensors` and `processes` must all be non-empty. That one command separates
   "the collector is broken" from "the UI is broken".
4. `gpu-observe.log` next to the exe is the only evidence when something stops:
   the first line names the build (`1.1.7 <when> (local)`), then any `update:`,
   `qt ...`, `thread crashed` or `sampler stopped` line.
5. Edit, then **stop and report** - the user decides when to commit and when to
   build (rules above; `build.bat` refuses a dirty tree).

**If the change touches LLM placement** (the memory map, the weights/KV split,
`measured_model_tiles`, `modules/placement.py`): read
[Placement: the rules](#placement-the-rules-read-before-touching-the-memory-map)
first. That section is a contract, not advice - it is the only area here that
has repeatedly regressed, and it is guarded by
`tests/test_placement_invariants.py`.

Tab order for `--shot out.png --tab N`: 0 Info, 1 VRAM Insights, 2 LLM Insights;
`--shot` grabs the window in-process and never steals focus. Close the
interactive app first: the single-instance mutex refuses `--shot` while it runs.

Current release: **v1.1.39** (one versioned EXE; tag at `7f29452`, CI green,
release notes = "Build 1.1.39 of the 1.1 release line" + the `## [1.1]`
CHANGELOG section). In-app updates from 1.1.29+ work normally; 1.1.28 and older
need one manual start after the known DLL error (see the auto-update notes
below).

## Where things stand (2026-12-18)

* **Published (2026-12-18):** `v1.1.39` (tag `7f29452`, built 1.1.39) is the
  latest GitHub release; CI green, and it attaches `GPU-Observe-1.1.39.exe`
  (39,429,286 bytes), `install.ps1` and `LICENSE`. `main` == `origin/main`
  (pushed as `38749d5..7f29452`). It carries the single-card KV fix below
  (code in `99f4cd9`) plus the CHANGELOG fold (`7f29452`).
* **Single-card KV attribution (2026-12-18, `99f4cd9`, in v1.1.39):** a
  single card's map painted its whole host block as **KV cache** while *All GPUs*
  called the same bytes model/mmproj. `_model_map()` scaled the weights plan
  and the KV plan to the card but not the cache in use, so `kv_host =
  kv_used - kv_vram` was the *other* card's resident share, capped only by
  this card's `shared_bytes`; the green Vision block vanished with it.
  `frame_share()` / `frame_kv()` now convert every server-wide figure to the
  frame before `measured_model_tiles()` (and `_render_model()`'s segments).
  Live 27B Q4 at 250k ctx, `--tensor-split 53,47`: 7800 XT `5.70 KV + 5.78
  model` on the card and `2.32 model (0.87 vision + 1.45 text)` in RAM, no KV;
  6900 XT `7.77 + 7.88`, RAM `1.23` - and *All GPUs* unchanged. 235 tests.
  `dist\GPU-Observe.exe` + `dist\GPU-Observe-1.1.39-Setup.exe` both report
  1.1.39; preflight `--artifacts` green. `.build-number` is 39, so the next
  local build is 40.
* **Previous release (2026-12-16):** `v1.1.38` (tag `38749d5`, built 1.1.38)
  is the build before this one; it attaches `GPU-Observe-1.1.38.exe`
  (39,429,218 bytes), `install.ps1` and `LICENSE`. The three fixes: continuous LLM timelines, per-layer KV geometry, and the
  one-card share. Commits: `ae1fb35` (code) and `38749d5` (release notes).
* **Earlier release:** `v1.1.37` (tag `01abb35`, built 1.1.37, published
  2026-12-09) attaches exactly `GPU-Observe-1.1.37.exe`, `install.ps1` and
  `LICENSE`. Builds 31-36 were local-only test builds, superseded by 37.
* **Module extraction (done, `76df0ab`):** GGUF parsing moved to
  `modules/gguf.py`, server discovery to `modules/servers.py`, and the memory
  map (the one split rule, the tilers, the SEG palette) to
  `modules/memorymap.py`. `gpu_observe.py` went 6,723 -> 5,275 lines; it
  imports the names back and re-exports them via `__all__` so
  `gpu_observe.<name>` and the 226 tests keep working. The split rule itself
  was moved verbatim - `tests/test_placement_invariants.py` passed untouched at
  every step. Tests for the private helpers (`_scalar_int`, `_is_vision_tensor`,
  `_kv_element_bytes`, `parse_server_flags`, `ports_from_connections`) now
  import `modules.gguf` / `modules.servers` directly.
* **Chart header fix (in 1.1.37):** in the All-GPUs view, narrow chart headers
  used to drop the series names and show bare values. `HistoryChart._header_plan`
  now squeezes first (`_squeeze_legend`/`_fit_name`: the card name is truncated
  with an ellipsis to fit); values-only is the last resort for genuinely tiny
  charts.
* **Local build 1.1.37 (build 37)** from `76df0ab`: `dist\GPU-Observe.exe`
  and `dist\GPU-Observe-1.1.37-Setup.exe` both report 1.1.37; preflight
  `--artifacts` green (226 tests, 60 checks). Verified live with
  Qwen4-35B-A3B (MoE, `--mmproj-device none`): both tabs render from the EXE,
  the map reads `Qwen4-35B-A3B 12.76 GB + KV + free 2.76 GB` identically on both
  tabs, the GGUF details panel is full (`/slots` live, Q4_K, 41 layers),
  `assets/` is in the PyInstaller TOC, and no `sensor-host.exe` is left behind.
  `.build-number` is 39, so the next local build is 40.
* **Docs/screenshots (2026-12-09):** `docs/info-tab.png`,
  `docs/vram-insights.png`, `docs/llm-insights.png` were retaken from the
  1.1.37 EXE with the model under load; the three stale PNGs
  (`memory-map-strip`, `memory-map-two-boxes`, `vram-alarm-example`) were
  deleted (`a0e00ee`). AGENTS.md/ARCHITECTURE.md layout tables document the
  three new modules; `CHANGELOG.md` `## [Unreleased]` is empty again and the
  1.1.37 entries live in `## [1.1]`.
* **Placement-flag audit (done, `82de065`):** every llama.cpp flag that moves
  weights off the card is now parsed - `--device none` (no offload at all),
  `--cpu-moe`/`-cmoe`, `--n-cpu-ffn`/`-ncffn`, `--override-tensor`/`-ot`,
  `-nkvo`/`-kvo`, and both vision spellings (`--no-mmproj-offload`,
  `--mmproj-device none`/`-mmdev`). The *totals* were never flag-dependent
  (measured Local/Non Local Usage); the flags only name the resident bytes and
  drive the notes. Deliberately NOT parsed: `-mg`/`--main-gpu`,
  `--split-mode`, `--numa`, `--rpc`, `--moe-cache-mib` (they pick *which* GPU,
  not CPU-vs-GPU; per-adapter measurement keeps totals right) and
  `LLAMA_ARG_*` env vars (invisible from a command line).
* **Placement module + the one rule (`modules/placement.py`,
  `tests/test_placement.py`, `tests/test_placement_invariants.py`):** the
  weights/KV split is *read* from llama.cpp's load report (`model buffer size` /
  `KV buffer size` / `compute buffer size` per device, `offloaded N/M layers`)
  and, where the backend logs none (current LM Studio), computed from the GGUF
  tensor table's per-layer bytes. The split itself is now one rule with no
  priority, swept over the input space so a slice can never vanish again - see
  *Placement: the rules*. 226 tests. Fixes the 15.64 GB MoE that drew as 100%
  KV cache with zero weights on an 8 GB card; `context.md` has the live numbers.
* **Taskbar icon fix:** `tools/build-app.bat` gains
  `--add-data "assets;assets"`. The desktop/Start-Menu icons always worked
  (PyInstaller `--icon` embeds the EXE resource), but the *taskbar button*
  icon comes from the running window's icon, set by
  `app.setWindowIcon(QIcon(icon_path()))` - and `icon_path()` found nothing in
  a frozen build because `assets/` was never bundled, so it returned `None`.
  The ICO itself is fine (9 frames, 16-256 px). Shipped in build 36: the
  PyInstaller TOC now lists `assets/gpu-observe.ico`.
* **Version:** release line `1.1`, latest published **`v1.1.39`** (tag
  `7f29452`); the local build is **`1.1.39` (build 39)** -
  `dist\GPU-Observe.exe` and `dist\GPU-Observe-1.1.39-Setup.exe` both report
  1.1.39.
  `.build-number` is 39, so the next local build is 40.
  `CHANGELOG.md` `## [Unreleased]` is empty; the 1.1-line notes (including the
  **Hotfix 1.1.30** blockquote) live in `## [1.1]`, which is the release body a
  `v1.1.<build>` tag reuses. (Build 21 was burned by a build that lost the
  race with a running app - PyInstaller could not overwrite the locked
  `dist\GPU-Observe.exe`; `taskkill //IM GPU-Observe.exe` closes it cleanly.
  The number is consumed because `--next-build` runs before PyInstaller, so a
  failed build leaves a gap - check `--artifacts` before handing one on.)
* **Verified:** all three tabs render from the built EXE on two very different
  machines. **NVIDIA** (RTX 4060 laptop + Intel UHD, last recorded on 1.1.13,
  39 process rows, COD holding the card at 76%, no model): the map sums to the
  card, the LLM host share is the measured WDDM shared counter (0.27 GB, not
  the 3.09 GB the estimate claimed), COD's 0.48 GB of shared memory paints
  amber with `shared by cod.exe 0.48 GB` and no alarm (1.9 GB free); the
  single-instance mutex and kill-on-close helper job were tested there. **AMD**
  (RX 7800 XT, Adrenalin 32.0.x, re-checked on 1.1.17): idle desktop with 27
  process rows - `2.93 GB of 15.98 GB` on the card, `dwm.exe 0.94 GB` as the top
  holder, `attributed 2.38 GB of 2.93 GB used`, 0.64 GB of shared memory (below
  the 1 GiB floor, so a healthy desktop cannot alarm), **no invented spill**, and
  `per-process memory counters: local` in the log. With a **19.71 GB model
  loaded** (Qwen3.6-35B-A3B Q4_K, llama-server, ctx 150k, generating at 137 W)
  both tabs draw the same map: VRAM row `Qwen 11.20 GB` + `KV cache 1.44 GB`
  (red, resident) + `Other apps 2.06 GB` + `free 1.28 GB`, summing to the
  card's `14.70 of 15.98 GB`; SYSTEM RAM row `Qwen 8.51 GB` (the model, named)
  + `Runtime buffer` + other apps + free. That machine is what proved the committed
  counters unusable (22.7 GB for a 130 MB process, 30 GB summed against 2.9 GB
  in use). The alarm itself is proven by tests, not by a run: `spill_state()`
  needs >1 GiB host-backed **and** the card under 5% free - the 35B spills
  10.14 GB with 1.11 GB free (7%), so it paints the amber block and names the
  spill in the caption but does not trip the ⚠ chip. That floor is the open
  question, not the numbers. **Window** (1.1.22): the built EXE opens
  `1500x980` on this desktop (was 1640x1080) and a 1234x777 size round-trips
  through `gpu-observe.ini` exactly. **KV split** (1.1.23): with Qwen3.8-9B
  loaded (6.19 GB file, 18.96 GB pool, 24.8% used) the map reads `6.19 GB model
  + 5.54 GB KV + 1.37 GB other apps + 2.88 GB free` on a `13.10 of 15.98 GB`
  card, identical on both tabs, and the model block stays at its file size as
  the context fills. **MoE CPU weights** (1.1.24): with the 19.71 GB 35B-A3B
  loaded under `-ngl 21 --n-cpu-moe 8` (LM Studio's experts-in-RAM setting),
  the map reads VRAM `Qwen 6.72 GB` + `KV cache 5.25 GB` + other apps + free,
  SYSTEM RAM `Qwen 10.04 GB` (blue, named) + other apps + free - the expert
  weights are the model, no longer a giant "Runtime buffer". `preflight` green:
  pyflakes clean, 174 tests. **Owner map** (1.1.26): the built EXE on this
  machine's idle desktop (2.06 of 15.98 GB, 26 process rows) draws the VRAM row
  as `dwm.exe 0.94 GB` (blue - nothing crosses the 1 GiB floor, so the
  top-holder fallback names it) + `Other apps 1.12 GB` (grey) + `free 13.93 GB`,
  with the legend `dwm.exe / Shared GPU memory / Other apps` and the caption
  `AMD Radeon RX 7800 XT: 2.06 GB of 15.98 GB VRAM in use · dwm.exe 0.94 GB ·
  0.48 GB shared GPU memory`; the SYSTEM RAM row carries the amber
  **Shared GPU memory** slice, and the MEMORY card reads `+0.48 GB shared GPU
  memory`. The Setup EXE `1.1.26` offers the Desktop icon checked by default
  and always writes the Start Menu shortcut. **500 MB floor** (1.1.27):
  `PROCESS_SLICE_FLOOR` is now `500 * MIB`; the built EXE on this idle desktop
  (2.03 of 15.98 GB, 26 process rows) still names `dwm.exe 0.94 GB` (it clears
  the new floor itself) + `Other apps 1.09 GB` + `free 13.96 GB`. The same
  commit adds `llms.txt`, `CLAUDE.md`, the README FAQ/keywords, and the
  Discoverability section above; `preflight` green: pyflakes clean, 175 tests.
  **Update hotfix** (1.1.29): the swap now shows a WinForms "Installing GPU
  Observe update..." window and strips `_PYI_APPLICATION_HOME_DIR` / `_MEIPASS2`
  / `_PYI_PARENT_PROCESS_LEVEL` from the relaunch, fixing `Failed to load
  Python DLL ... python313.dll`. Verified by running the actual script (window
  rendered, log `waiting -> copied -> relaunched`) and by reading the live
  process tree, which carries `_PYI_APPLICATION_HOME_DIR`. README screenshots
  were retaken from 1.1.29 with Qwen3.8-9B Q5 (6.19 GB model, 2.06 GB KV pool,
  4 slots, port 8123): Info charts, the per-app VRAM map, and LLM Insights
  (33 layers, Q5_K, 16,384 context). `preflight` green: pyflakes clean,
  177 tests. **Hotfix 1.1.30** (published build 30, tag `v1.1.30` at
  `c38edd5`; app code from `86f117b`): the update window now uses a
  determinate bar that steps through waiting/copying/
  restarting and stays up for at least 1.2 s; every LLM warning uses the map's
  capped `kv_host` and the process's `shared_bytes` (never `kv_placement()`'s
  theoretical overflow); `llm_segments()` uses the same weights-first split as
  `measured_model_tiles`, so resident weights are never called spilled; host KV
  is capped at `shared - model_ram`. Verified with the 1.1.29 -> 1.1.30
  simulation (window rendered, target 1.1.30.0, `start 1.1.30 frozen=True`) and
  a live Qwen3.8-9B run (`+0.32 GB shared GPU memory`, `0.12 GB in system RAM`,
  no warnings). **Real update** (v1.1.30): an exact 1.1.29 release EXE updated
  through the live GitHub release - `fetch_latest_release()` picked
  `GPU-Observe-1.1.30.exe`, `download_asset()` got 39,341,071 bytes, the updater
  window rendered, and the target became 1.1.30.0 with `start GPU-Observe
  1.1.30 ... frozen=True build=1.1.30 ... (ci)` in its log. The installer was
  also rebuilt with `DisableFinishedPage` / `AppMutex` / `SetupLogging`; its
  Setup process now exits after launch instead of waiting on a Finish page.
  180 tests; the built 1.1.30 EXE renders tab 1 with v1.1.30. The local 1.1.31
  test build (same app code) renders tab 1 with v1.1.31.
* **Open threads:** no code signing (SmartScreen on first run), AMD validated
  on one card only (RX 7800 XT: Qwen3.8-9B Q5 at 16k ctx / 4 slots, plus the
  35B Q4 run), Intel Arc still unvalidated, TGI has no live feed,
  `vllm serve <repo>` (positional model id) is unparsed, the chosen GPU view is
  not persisted,
  `--once` is a single raw sample. **A server with no `/slots`** (Ollama's
  runner on some builds, KoboldCpp, TGI) reports no token count, so `kv_used`
  is 0 and the LLM map draws no spill at all even when the driver reports one;
  the fix is to fall back to the measured host share when the estimate is
  unknown. The token estimate itself (summed across `--parallel` slots) can
  still over-count shared prefixes, which is why the map now trusts the
  measured counter instead.
* **New known blocker - collector under extreme spill:** with a 27B Q4 + 40k
  context on the 8 GB card, the helper's DXGI/PDH watcher sometimes returns
  **empty adapters/processes** while sensors still arrive. Windows'
  `Get-Counter` and `llm_process_info(pid)` work; a direct helper run filled
  156 process rows at ~18 s once. `--once` waits 15 s, so it can return empty.
  The app then says "No model detected" even though the server runs. Next real
  fix: log/retry/reinitialize the helper watcher and make `--once` wait for the
  first non-empty sample.


## Layout

| Path | What it is |
|---|---|
| `gpu_observe.py` | the front interface (collector threads, widgets, updater, CLI; no brand is hard-coded here). Pure logic lives in `modules/` and is imported back; an `__all__` re-export keeps `gpu_observe.<name>` working for the tests |
| `modules/` | the **vendor framework** the front interface pulls brands from: `base.py` (the `VendorProfile`/`VendorSampler` contract + the shared primitives `MIB`/`NO_WINDOW`/`norm_name`/`generic_kind`), `nvidia.py`/`amd.py`/`intel.py` (each brand's identity table, sensor names, `kind()` classifier and CLI sampler: `NvidiaSmi`/`PcieDmon`, `AmdSmi`/`parse_amd_smi`, `IntelIgpu`), `__init__.py` (the `REGISTRY` + `kind()`/`sampler_for()`/`samplers()` lookups). Drop in a new `qualcomm.py` and it joins with no other change |
| `modules/gguf.py` | **what is in a model file.** The GGUF header walk, tensor table, quant detection (by element count), vision-tensor and MoE-expert shares, `layer_bytes`, KV geometry (`estimate_kv_bytes_per_token` — per-layer: hybrid kv-head counts, sliding-window patterns, recurrent layers and compress ratios are read as arrays via `_layer_list`, not flattened to a max), `expert_cpu_bytes`. Facts about the file only - never placement policy. The MoE/vision predicates live here rather than in a separate module: they are name filters over the same tensor pass |
| `modules/servers.py` | **finding the server.** One command-line parser for the whole family (`parse_server_flags`: llama.cpp/LM Studio, KoboldCpp's positional model, TGI, vLLM; every weight-moving flag), `LLM_EXE_HINTS`, `llm_process_info`, `listening_ports`, `prometheus_values`/`metrics_sample` (vLLM), `kv_usage_percent` (the `/slots` pool is repeated per slot). No Qt, no GPU |
| `modules/memorymap.py` | **the two capacity bars.** The one split rule (`measured_model_tiles`), the loader-plan tiler (`memory_map_tiles`), the per-owner map (`owner_map_tiles`), `llm_segments`, `offload_split`, `kv_placement`, `normalize_process_vram`, `spill_state`, `pending_tiles`, the SEG/OWNER colour palette, `gb`/`GIB`. Guarded by `tests/test_placement_invariants.py` - see *Placement: the rules* below |
| `modules/placement.py` | **where the model actually lives.** Parses llama.cpp's own load report (`Vulkan0 model buffer size = … MiB`, `KV buffer size = …`, `compute buffer size = …`, `offloaded N/M layers`) into per-device buffers, and falls back to the loader's arithmetic on the GGUF tensor table (`layer_bytes`). Pure parsers + `find_load_report()`; no vendor code |
| `helper/sensor_host.cs` | the collector (C# **5** — see gotchas) |
| `helper/sensor-host.exe` | compiled collector (`/platform:x64`) |
| `helper/*.dll` | LibreHardwareMonitorLib + deps, unmodified (MPL-2.0) |
| `tools/build-helper.bat` | compiles the helper with Windows' `csc.exe` |
| `tools/build-app.bat` | PyInstaller **one-file** build → `dist\GPU-Observe.exe` (refuses 32-bit Python; honours `%PYTHON%`) |
| `build.bat` | **the build**: Python + pip deps + Inno Setup resolution, then helper → app → installer |
| `Run GPU-Observe.bat` | run from source (64-bit interpreter + PyQt6 check) |
| `install/gpu-observe.iss` | Inno Setup script → `dist\GPU-Observe-<version>.<build>-Setup.exe` |
| `install/install.ps1` | script installer (no EXE): latest release or local EXE, shortcuts, HKCU uninstall entry, uninstaller beside the app |
| `tools/build-installer.bat` | runs ISCC with the version read from `tools/version.py` |
| `tools/version.py` | prints `APP_VERSION`; `--next-build` / `--stamp N` write the build stamp |
| `_build_stamp.py`, `.build/`, `.build-number` | **generated per build, gitignored** - build number + stamped version resource |
| `tools/publish.ps1` | adds `origin`, pushes `main` + tags, prints the Actions/releases URLs |
| `tools/preflight.py` | the pre-push / pre-release gate (`--ci`, `--release`, `--artifacts`) |
| `.githooks/pre-push` + `tools/install-hooks.ps1` | run the gate on every `git push` (sets `core.hooksPath`) |
| `tests/test_gpu_observe.py`, `tests/test_preflight.py`, `tests/test_version.py`, `tests/test_modules.py` | pure-logic tests, the gate's own tests, build-stamp tests, the vendor-module framework |
| `assets/gpu-observe.svg` | icon source (editable vector) |
| `assets/gpu-observe.ico` | multi-size icon (16–256 px) used by PyInstaller, Inno Setup and source runs |
| `ARCHITECTURE.md` | newcomer's tour: threads, payload, tabs, build/release/update flow |
| `dist/` | build output (gitignored) — `GPU-Observe.exe` plus its ini/log |
| `docs/` | screenshots used by the README |
| `TESTING.md` | tester-facing checklist and bug-report instructions |
| `LICENSE`, `CREDITS.md`, `THIRD-PARTY-NOTICES.txt`, `licenses/` | GPLv3 + third-party texts (`licenses/pyqt6`, `licenses/pyqt6-sip`, `licenses/pyinstaller`) |

## Architecture

```
llama-server log        ──load report: model/KV/compute buffer size──▶  modules/placement.py
(gpu_observe.llm)                                                    │ per-device split
                                                                     ▼
  server cmdline ──▶ modules/servers.py ──▶ modules/gguf.py ──▶  modules/memorymap.py
  (flags, ports)     (llm_process_info)    (header, quant,       (the one split rule,
                                            vision/expert bytes)     two capacity bars)

helper/sensor-host.exe  ──stdout: "DATA {json}" every interval──▶  SensorHost (QThread)
      │ sensors (LibreHardwareMonitorLib: NVAPI/ADL/IGCL)               │ .gpus, .proc_rows,
      │ adapters (DXGI COM), VRAM (DXGI)                               │ .adapter_memory,
      │ process VRAM/% (Windows GPU perf counters, background thread)   │ .adapters_payload
      ▼                                                                 ▼
nvidia-smi / dmon (NvidiaSmi, PcieDmon)  ─────────────────────▶  MonitorWorker (QThread)
psutil (SystemSampler)                                            builds per-adapter cards,
LlmProbe /slots | /metrics (QThread)                             emits one payload per tick
                                                                        │ pyqtSignal(object)
                                                                        ▼
                                                             MainWindow.on_data → charts/cards/
                                                             tables/model/LLM insights
```

### Worker payload (the UI contract)

```python
{"when": float, "interval": float, "system": {...}, "llm_live": {...}, "error": None,
 "adapters": [{"index": int, "name": str, "vendor": "nvidia|amd|intel", "pci": None,
               "sensors": {temp, hot_spot, mem_temp, gpu_util, mem_util, video_load,
                           bus_load, compute_load, copy_load, power, power_limit,
                           voltage, sm_clock, mem_clock, fan, fan_rpm, mem_used,
                           mem_total, pcie_rx_mbps, pcie_tx_mbps, pcie_gen,
                           pcie_width, driver, name, sensor_source},
               "pcie": {"rx_mbps": float|None, "tx_mbps": float|None},
               "snap": {gpu, backend, driver, adapter, vram_used, vram_total,
                        processes: [{pid, name, kind, vram_bytes, shared_bytes,
                                     gpu_pct, llm?}], attributed, memory_note},
               "error": None}]}
```

* `sensors.mem_total` is the dedicated VRAM total — that is what `_group_vram()`
  reads to find the discrete card; the card dict has no `vram` key.
* `llm` (when a process looks like a model server) carries `flags`, `server`
  (`url`/`port`/`host`/`n_ctx`), `n_ctx`, `models` (GGUF metadata), `vision`
  (`bytes`, `text_bytes`, `source` = `mmproj`/`tensors`/`none`, `mmproj_path`,
  `mmproj_bytes`, `mmproj_name`), `draft` (speculative draft model: `path`,
  `name`, `size_bytes`, `quant`, `layers`, `ctx_train`, `kv_bytes_per_token`),
  `segments` (text weights / vision / KV / runtime), `kv_bytes_per_token`,
  `server_source`, `notes`.
* `compute_load` / `copy_load` come from the D3D engine counters (see UI model).

### Helper payload (stdout)

```
DATA {"time":ms,
      "gpus":[{"name","prefix","sensors":[{"id","name","type","value"}]}],
      "adapters":[{"index","name","vendor_id","vram","luid":"0x00012c33"}],
      "adapter_memory":{"0x00012c33": bytes},
      "processes":{"0x00012c33":[{"pid","dedicated","shared","gpu_pct"}]}}
```

* `type` is LibreHardwareMonitor's enum name (`Temperature`, `Load`, `Clock`,
  `Power`, `Voltage`, `Fan`, `SmallData` (MB), `Throughput` (KB/s)).
* LUIDs are **lower-cased hex**; DXGI adapters and PDH instances must match on
  the low 32 bits (`0x00012c33`). `GpuCounterSource.LuidOf` handles both
  `pid_…_luid_…` and `luid_…` instance shapes.
* Lines that do not start with `DATA ` must be ignored (the library occasionally
  writes stray output).

## UI model

* `MainWindow.on_data` builds **groups** (`group_adapters`: identical model names
  collapse — that is the SLI/NVLink case), picks the view (`None` = All GPUs,
  else a group id), merges (`merge_cards`), then calls the `_update_*` methods.
* **Default view = the primary discrete GPU** (`default_view()` +
  `gpu_kind()`); `_view_chosen` applies it once, so a dropdown choice sticks.
  `--gpu N` starts on one adapter.
* Charts are multi-series (`HistoryChart.set_series`); `_configure_chart_series`
  reconfigures only when the mode, the series labels or the brand colour change
  (`_series_sig`). **Combined mode**: one series per card. **Single mode**: the
  rich breakdown (GPU/Hot Spot/Memory temps, three engine loads).
* **Compute activity** is its own chart (`compute_load` / `copy_load`) from the
  helper's `D3D Compute_N` / `D3D Cuda` / `D3D Copy` loads - the Windows GPU
  Engine counters Task Manager graphs, so it covers NVIDIA and AMD/Intel compute
  queues alike. `map_gpu_payload()` clips them to 0-100 (`clamp_percent`): the
  library adds several engine instances up under one name, which is why the raw
  figure read 144% while the card was merely busy. The chart keeps a 100% floor
  (`min_top`); a utilisation axis must never run past its own 100%.
* Cards and charts disappear when the underlying value stops being reported
  (`_show_chart` + 6 s hysteresis; same for the card strip). Because a card can
  broadcast 4 values or 12, the chart area is an `AdaptiveGrid` that re-flows on
  resize and whenever a chart is shown/hidden - no scrolling, no gaps.
* **Brand tint**: the header badge, the GPU-load card and (single view) the
  utilisation line wear the vendor colour; `MIXED` falls back to neutral.
* **LLM Insights** draws **two capacity-scaled rows** (`MemoryMap`, tiled by
  `memory_map_tiles()`), like a pair of disk-usage bars: **VRAM** (the model
  blue / **Vision** green / **Draft model** magenta / the **KV cache** red /
  free) and
  **SYSTEM RAM** (the same entities when they spill / *other apps* / free).
  The slices are named by entity — the model name, **Vision**, the **draft
  model**, **KV cache** — and keep their colours on both rows; the SYSTEM RAM row and the ⚠ warning
  are what say "spilled", not a colour change. The **legend row above the bars
  stays generic** (`Model`, `Vision engine`, `Draft model`, `KV cache`, via
  `main_legend` / `vision_legend` / `draft_legend` in the tile dict): a long
  GGUF filename belongs in the bar and the caption, not beside the title. `--no-kv-offload` passes
  `kv_in_vram=False`, so the whole used KV stays on the RAM row even when the
  card has room. Each row is
  scaled to its own total, so the gutter carries the capacity and fill
  percentage; the shared palette is what links them. The VRAM row uses the
  driver's measured dedicated usage for its fill (so a 96%-full card shows a
  free sliver) but the *split* is derived from the capacity, while the RAM row
  uses the measured `kv_host` (WDDM shared memory) and `system.ram_used` /
  `ram_total`, so "other apps" is what the OS reports minus the model. The
  caption keeps the measured numbers; a ⚠ warning appears when either spill
  happens. The weight split is estimated from VRAM residency for auto-fit
  servers, labelled `≈` and never painted as a confident block.
* **Every LLM slice on the VRAM row is named.** The LLM map is fed *one*
  process's dedicated usage, so the remainder it holds beyond the GGUF file and
  the KV estimate (CUDA context, llama.cpp's compute/graph buffers for a big
  `--batch-size`) is that process's own runtime and is drawn as its own slice:
  `other_kind="runtime"` → the block and the legend entry read **Runtime
  buffer** in `SEG_ACTIVATION` (the near-white the Model-details segments
  always used for `runtime`), with dark label text. The blue model block keeps
  the model's real file size. The generic VRAM-Insights map is fed the whole
  adapter, where the same remainder really is other apps, so it stays grey
  **Other apps**. `free_vram` is
  `card - max(named parts, measured dedicated)`, never `card - named parts`:
  the old form let a saturated card sum to 8.26 GB on an 8 GB bar and quote
  2.57 GB of free space on a 96%-full card.
* **The host share is measured, not derived - and it belongs to one frame.**
  One process's VRAM spans every card the model is on, so a single-card map
  must convert every server-wide figure (the `/slots` cache in use, the layer
  plan) with `frame_share()`/`frame_kv()` before `measured_model_tiles` sees
  it. When `shared_bytes` is known the drawn split is
  `kv_host = min(shared - weights_cpu, kv_used)` and
  `kv_vram = min(kv_used - kv_host, room)` - the correction works in both
  directions, so a KV estimate that over-reports (slots sharing a cached
  prefix, `--ctx-checkpoints`, a reserved rather than filled pool) can no
  longer paint system-RAM KV the driver never recorded. Before this, KV could
  only be pulled back into VRAM when the card had room left, so on a full card
  the map showed gigabytes of phantom spill while the Info tab's `+X shared`,
  Task Manager and the driver all said ~0.3 GB.
* **VRAM Insights = memory map + processes.** With a model loaded
  `self.vram_map` is fed the model's own map (below), so both tabs draw the
  same picture. With no model it is fed `owner_map_tiles()`: the card broken
  up **by owner**, where every process holding at least `PROCESS_SLICE_FLOOR`
  (500 MB) gets its own slice from `OWNER_COLORS` and the long tail is one grey
  "Other apps" block. The largest holder is always named, so an idle desktop
  still reads `dwm.exe` rather than dissolving into "Other apps"; the legend
  names every hue and adjacent same-colour slices keep a 1 px seam. The SYSTEM
  RAM row carries the **Shared GPU memory** slice - the WDDM shared counter
  summed across the card's processes, Windows' own name for video memory that
  lives in system RAM - in **amber** (`SEG_CPU`), never red: red is the KV
  cache's colour everywhere, and a whole-adapter map's shared slice is
  host-visible memory (D3D staging/upload heaps), not the cache. Whether it is
  a *spill* is a separate question, answered by `spill_state()`: over
  `SPILL_WARNING` (1 GiB) **and** the card out of room (under 5% free, floored
  at 256 MiB), summed across the card's processes. WDDM hands out system-backed
  memory on request and keeps ~0.6 GB of it mapped on an idle desktop, so size
  alone proves nothing. The alarm lives in the MEMORY card, the chart chip and
  the caption - not in the slice's hue. The caption names the owners and the
  shared total (`chrome.exe 3.60 GB, game.exe 2.40 GB  ·  0.80 GB shared GPU
  memory`).
  **One map, two projections.** `_compute_memory_map()` builds the tiles once
  per payload (`_top_holder_map` for the frame the VRAM tab describes, the
  model's own process for LLM Insights) and both tabs draw them unchanged -
  same slices, same caption. Every total is a measurement (`measured_model_tiles`:
  the subject's Local Usage for what is resident, Non Local Usage for what is
  host-backed, the card's own usage, the machine's RAM); the loader's plan only
  decides what the resident bytes are *called*. The split follows **the one
  rule** in *Placement: the rules*: the in-use cache is resident at its size and
  the weights take the rest; a cache at least as large as the whole card shares
  it in proportion. Never by occupancy: splitting by occupancy made the model
  block shrink from ~11.8 GB to ~8 GB while the context filled, which no file
  on disk does. Whatever did not fit is drawn blue and named after the
  model on the SYSTEM RAM row, KV in use with no resident slice is red there,
  and host-backed bytes the plan cannot explain stay grey as the process's
  runtime. The old
  split - the LLM tab sizing its bars from the model *file* (a 19.71 GB model
  drawn as 15.98 GB at "100% used") and the VRAM tab measuring - is gone, as is
  the anonymous amber "shared in system RAM" block for a model. It needs no
  model, so the tab is never blank.
* **Model details live at the bottom of LLM Insights**, below a vertical
  splitter (`charts + memory map` above, `model_page` below, 2:2 stretch). The
  old `SegmentBar` and its legend are gone - the two capacity bars already show
  placement, so the single bar duplicated them and `_render_model` no longer
  builds a legend. The grid carries **Text weights**, **Vision** and **Draft**
  cells (tooltips name the mmproj and the draft); the old Process picker is
  gone - the page shows the top-VRAM LLM process, and double-clicking an LLM
  row pins it until it disappears. `model_page` has no inner scroll area, its
  content is the page's minimum height.
* **No system-memory strip under the tabs.** It duplicated the map's RAM row and
  the Info tab's system chart; `SystemInfoCard` and `_update_system()` are
  deleted. The status bar still carries `RAM x / y · CPU n%`.
* **The VRAM chart is the spill alarm - but the line keeps its colour.**
  `chart_mem` carries two series, *VRAM used* (`#60a5fa`) and *shared GPU
  memory* (`SEG_CPU` amber, sum of per-process `shared_bytes`). The second one
  is the GPU's working set that lives in system RAM - never machine-RAM
  utilisation, which the "System memory used" chart next door answers (calling
  it *system RAM* put `0.65 GB` beside `19.8 GB` and read as a lie). On a real
  spill - over `SPILL_WARNING` (1 GiB) **and** under 5% free, see
  `spill_state()` - the axis grows to fit the spill if it exceeds the card,
  `set_warning()` draws a solid red chip in the plot's top-right corner
  ("⚠ Warning: VRAM capacity exceeded"), and **the MEMORY card's number turns
  red** with `+X shared` under the total. The line itself stays blue:
  recolouring it made it look like a third series next to the amber one.
  Everything clears the moment the spill stops (empty string - no timer, no
  flicker). `_mem_spill` is computed once per payload in `_update_charts` and
  drives the number and the chip.
* **Every chart is filled**, not only the single-line ones. Multi-series charts
  (temperatures, engine loads, compute, PCIe RX/TX) get a lighter gradient
  (alpha 34 vs 70), and all the fills are painted before any line so one
  series' area cannot hide another series' line. Series that land on the same
  row are then nudged apart by `HistoryChart._separate` (2 px per collision,
  drawn only - the values stay exact and the header legend shows them), because
  GPU and memory temperatures are routinely identical and the later line used
  to paint the earlier one out entirely.
* **The window sizes itself to the desktop it opens on.** `window_size()` is
  pure and unit-tested: 86% of `availableGeometry()`, capped at 1500x980 with a
  980x640 floor clamped to the screen (94% read as "the app took the whole
  screen" on a 1080p laptop, and one fixed size is wrong on both a laptop and a
  4K monitor). `closeEvent` saves `saveGeometry()` into the ini and
  `_place_window()` restores it when it still fits the current screen; a restore
  that does not fit is dropped, not clamped, so a stale position cannot strand
  the window off-screen. The same ini that carries `interval`.
* The card strip is hidden on the Info tab (it would duplicate the charts).
* LLM Insights is **vendor-neutral** - it comes from the server's command line
  (psutil), the GGUF header on disk, the WDDM per-process counters and the
  server's own `/slots` (llama.cpp family) or `/metrics` (vLLM) over HTTP. No
  vendor tool or driver library is involved, so an AMD card running a
  ROCm/Vulkan/CUDA llama-server fills it in identically; only the Info tab's
  device sensors (LHM → ADL/IGCL/NVAPI) are vendor-dependent.
* **Both memory maps follow the selected view.** The LLM Insights map and the
  VRAM-Insights model section use the same frame as the rest of the UI: pick one
  card and the bars show that card's share of the model; pick *All GPUs* and
  they show the merged frame. (The server gauges above the LLM map - KV %, tok/s,
  slots - stay server-wide facts, because there is one server.)

## Placement: the rules (read before touching the memory map)

This is the one area that has regressed repeatedly. Each regression was the
same mistake wearing a different hat: **giving one allocation priority over the
other**, which made a slice vanish on some input and the bar lie. The rules
below are not style advice - they are enforced by
`tests/test_placement_invariants.py`, which sweeps the whole input space
through all three input paths.

### 1. There is exactly one split rule

`measured_model_tiles()` - in **`modules/memorymap.py`** since the module
extraction - owns it. In one sentence: **the KV cache in use is
resident at its in-use size and the weights take the rest; if the cache alone
is at least the whole card, neither can be "first", so the two share the card
in proportion.**

That is the entire policy. Do not add:

* "weights claim first" - hides the cache (a 35B-A3B on a 16 GB card drew a
  KV-less map);
* "cache claims first" - hides the weights (`kv_vram = min(kv_used, resident)`
  drew a **15.64 GB MoE on an 8 GB card as 100% KV cache, zero model**);
* any `if model_name == ...`, `if is_moe`, or brand-specific branch.

If a case does not fit the rule, the input is wrong (see 2), not the rule.

### 2. Evidence ladder - in this order, never skipping a step

| # | Source | What it is | Label in the UI |
|---|---|---|---|
| 1 | `modules/placement.find_load_report()` | llama.cpp's own per-device `model/KV/compute buffer size` + `offloaded N/M layers`, from the server log | `llama.cpp load report: …` |
| 2 | `modules/placement.plan_from_gguf()` | the loader's arithmetic on the GGUF per-layer byte sums (`-ngl`, `--n-cpu-moe`) | `GGUF layer plan: …` |
| 3 | `offload_split()` on the flags | last resort, no GGUF - **must still satisfy the invariants** | `≈` on the slice |

`kv_used` comes from `/slots` (tokens x KV/token) and is a **server-wide**
number: it spans VRAM **and** system RAM. Never treat it as a GPU-only figure -
that is precisely what `min(kv_used, resident)` did. On a single card, scale it
to that frame **first** (`frame_share()` / `frame_kv()` in
`modules/memorymap.py`, as `_model_map()` does): a card-local `kv_vram`
subtracted from a server-wide `kv_used` leaves the *other* card's share, which
`kv_host` then paints as host-backed cache (1.1.38 shipped exactly that).

### 3. Invariants (in `tests/test_placement_invariants.py`)

1. no slice is negative, and `weights + kv + runtime <= resident`;
2. the card row sums to the card's total;
3. **`weights_vram > 0` whenever the model has weights and the card is not
   empty** - a running model is never drawn as absent;
4. **`kv_vram > 0` whenever the cache is in use, offload is on, and the card is
   not empty** - the cache is never drawn as absent either;
5. `kv_vram <= kv_used`; `weights_vram <= weights_total`;
6. with `--no-kv-offload`, `kv_vram == 0` and the cache is on the RAM row.

All three input paths are swept against all six, over a grid of
weights x cache x resident x shared sizes. 235 tests total.

### 4. Change protocol (this is the anti-whack-a-mole part)

* **Write the failing case into the sweep first**, then change the code. Never
  edit the rule to make one screenshot look right.
* If a change makes an invariant test fail, the change is wrong - do not relax
  the invariant.
* A test that asserts one allocation gets priority ("the cache keeps its size
  even when it does not fit") is itself the bug. Replace it with an invariant,
  never with another priority.
* `preflight` runs the suite; a green build with a red invariant is impossible.

### 5. Stop rule (for the agent reading this)

If you have made **two** changes to the split for the same report and it is
still wrong, stop editing. Re-read this section, run
`py -3.13 -m pytest tests/test_placement_invariants.py -q`, and print the actual
inputs (`weights_total`, `kv_used`, `resident`, `shared`, and whichever of the
report/plan is present) before touching the rule again. Repeatedly adjusting a
priority rule is the failure mode, not the fix.

## Gotchas (ranked by how likely they are to bite)

1. **A multimodal model is two allocations.** The vision tower/projector lives
   in a separate `--mmproj` GGUF in the llama.cpp family (LM Studio passes it),
   so that file's size is the vision share. Some conversions bundle vision
   tensors in the main file instead; `read_gguf()` detects those by tensor name
   (`v.` / `mm.` / `vision_tower` / `multi_modal_projector` / …). Never infer
   vision from the architecture name, and never add a mmproj size to a main-file
   vision size - they are alternatives. `--no-mmproj-offload` (llama.cpp) or
   `--mmproj-device none` (LM Studio's spelling, `-mmdev`) puts the projector
   on the CPU (green on the SYSTEM RAM row); a text-only model stays `--`.
   `parse_server_flags()` maps both spellings to the same `no_mmproj_offload`
   flag, and `measured_model_tiles()` takes a `vision_cpu` argument so the
   aggregate `weights_cpu` cannot silently put the encoder back on the GPU side.
2. **GGUF metadata is not always scalar.** `attention.head_count` (and friends)
   are legal *arrays* in some architectures - Inkling-2-Mini stores them per
   layer. Always run metadata through `_scalar_int()`; a raw list in the KV maths
   is exactly what used to kill the sampler whenever that model loaded.
3. **The helper is C# 5.** Only `csc.exe` from
   `%WINDIR%\Microsoft.NET\Framework64\v4.0.30319` is guaranteed here — no string
   interpolation, no expression-bodied members, no `nameof`, no tuples. Compile
   with `tools\build-helper.bat`.
4. **Windows locks running binaries.** `copy`/`move` of `sensor-host.exe` or
   `GPU-Observe.exe` fails with "Device or resource busy" if any instance (or
   the helper it spawned) is alive. Kill `sensor-host.exe` first; when the target
   exe is busy, build with `--name GPU-Observe-next` and swap when it frees up.
5. **Performance-counter startup is slow** (seconds on a cold session). The
   helper samples them on a background thread and swaps snapshots under a lock;
   never move that back into the sensor loop — it delayed the first sample by
   ~10 s once.
6. **GPU counters are read through PDH, by English path.** `GpuCounterSource`
   uses `PdhAddEnglishCounterW` (what Task Manager uses) against
   `GPU Process Memory` / `GPU Engine` / `GPU Adapter Memory`, so the process
   table works on any UI language. Never go back to
   `System.Diagnostics.PerformanceCounter`: it resolves category names through
   the UI language *and* cannot see the PerfLib v2 providers the GPU counters
   live in, which left the table empty even on English Windows (106 rows
   returned the moment it was replaced). `Pdh.Collect()` throttles to 200 ms
   because rates need two samples, so the first sample reads 0 - that is
   expected. `PDH_MORE_DATA` is `0x800007D2` (the off-by-two cost a round).
   **Which counters:** the per-process figure comes from `Local Usage` /
   `Non Local Usage` (resident bytes, Windows 10 1903+), never from
   `Dedicated Usage` / `Shared Usage`. The committed pair counts what a process
   has *committed*, not what sits in VRAM: Microsoft documents the drift
   (KB4490156) and warns that Task Manager's Details pane shares the bug, and on
   AMD's WDDM provider an idle 16 GB RX 7800 XT reported 22.7 GB for a 130 MB
   process and 30 GB across all processes against the 2.9 GB the card itself
   reported. The resident pair sums to the adapter's own counters. The helper
   falls back to the committed pair on old builds and names what it used
   (`proc_memory_source` → `local` / `committed`), `normalize_process_vram()`
   catches a driver that over-reports anyway, and the generic map caps its block
   at `vram_total` — the tile maths "sheds" an oversized block into a CPU spill,
   which is how that card came to claim 6.7 GB of system RAM it never used.
   **Do not chart the shared counters.** The helper also emits `adapter_shared`
   (adapter-level `Shared Usage`) for diagnosis, and on this driver it is
   unusable as a rate: it swings ±16 GB between one-second samples (190 MiB →
   16,451 MiB → 6,166 MiB → 190 MiB) because the D3D shared segment is
   mapped/unmapped wholesale by the runtime, not paged. A |Δ| chart of it is
   noise, not paging. There is no PCIe byte counter in user mode on AMD
   Windows — ADL/ADLX expose link speed/width at most, the HIP runtime exposes
   nothing, and `amd-smi` on Windows reports link state, not bandwidth. The only
   real source is ETW (`Microsoft-Windows-DxgKrnl` paging/DMA events, what WPA
   graphs), which needs a native ETW consumer and counts paging/DMA, not every
   byte on the bus. That is why the PCIe chart hides itself on AMD and NVIDIA
   keeps its `nvidia-smi dmon -s t` one.
7. **Not every card broadcasts everything.** No fan RPM / hot spot / PCIe byte
   counters on many laptops; Intel iGPUs often report nothing through LHM, and
   `D3D Compute_*` / `D3D Cuda` / `D3D Copy` are absent where the driver exposes
   no engine counters (the Compute activity chart then hides itself). The UI is
   designed to drop those silently — do not "fix" it by showing `--`.
8. **`/slots` reports the whole pool on every slot.** `n_ctx` is the unified KV
   capacity, identical on all `--parallel` slots, so summing the capacities for
   an occupancy percentage divides it by the slot count (a 21% cache read as
   5%). `kv_usage_percent()` uses the largest capacity as the denominator and
   sums the tokens. Cross-check against the process's `shared_bytes`: for a
   llama-server it usually equals tokens x KV/token minus the VRAM that fits.
9. **A silent stop must leave a trace.** `gpu-observe.log` records
   `start … build=YYYY-MM-DD HH:MM`, `default view:`, `llm view:`,
   `window closing`, `event loop finished`, `qt <level>: …`, `thread crashed`,
   `sampler stopped`, `skipping a process row`, `vendor tools:` (AMD/Intel),
   `per-process memory counters: local|committed`.
   Ask a tester for that file first: a *missing* log means the binary never ran,
   an `event loop finished` tail means a normal close, and anything else is the
   crash. PyQt6 aborts on an unhandled exception in a slot, so `sys.excepthook`
   runs (and logs) first.
10. **Shutdown ordering.** `closeEvent` stops the worker *then* the helper;
    `MonitorWorker.run` refuses to spawn a helper once `_stop` is set. Reversing
    that order resurrects a helper after exit.
11. **Logs** go to `gpu-observe.log` next to the exe (falls back to
    `%LOCALAPPDATA%\GPU-Observe\app.log` when the folder is read-only).
12. `--shot` grabs the window in-process (no focus stealing) — use it to verify
    UI changes while a game is running. Tab order: 0 Info, 1 VRAM Insights,
    2 LLM Insights.
13. **A C# change dirties the tracked helper.** csc is not reproducible (a
    fresh MVID/timestamp every run), so recompiling an unchanged `sensor_host.cs`
    would change `helper/sensor-host.exe` bytes even with no edit - which is why
    `build-helper.bat` skips the compile while the .cs is older than the exe.
    When the C# *does* change, commit the new binary after the build (it is the
    exact one embedded in the EXE you just produced), or `preflight --release`
    fails on a dirty tree. Do not "fix" it by untracking the binary: `--once`,
    the tests and the PyInstaller bundle all expect it to be there. (Also the
    reason a skipped helper matters: new helper bytes force PyInstaller to
    repack the whole single-file EXE, ~30 s; unchanged bytes let it run in
    ~1 s.)

## Troubleshooting a blank window

"Cards show `--`, memory 0.00 GB, no processes" has three independent causes that
look identical. Diagnose in this order; `--once` settles the first two:

1. **The helper reported no adapters** (`"adapters": []`): DXGI enumeration
   failed. Sensors still arrive (they come from LHM), so the header shows the
   card while the cards strip and the process table stay empty. Nothing logs it
   yet - re-run `--once` before touching code (it was transient on this machine).
2. **The counters returned nothing** (`"processes": {}` **and**
   `"adapter_memory": {}`): the PDH layer broke. Cross-check with
   `Get-Counter '\GPU Adapter Memory(*)\Dedicated Usage'`; if PowerShell lists
   the cards, the bug is ours, not Windows'.
3. **There is no model server**: LLM Insights is *supposed* to be empty and says
   "No LLM process found on any GPU".

If a 27B/40k spill is running, the helper watcher can take ~18 s or return
empty while sensors still arrive; `Get-Counter '\GPU Adapter Memory(*)'` and
`llm_process_info(pid)` still work. Re-run `--once` after a few seconds (or let
the app tick); this is a collector gap, not a UI/render bug.

## Decisions already made — don't redo them

* **gputaskman was removed** (it is GPL-3.0; this project is GPLv3, so it was
  compatible, but the dependency was unnecessary). Its collectors were replaced
  by DXGI + the Windows GPU performance counters — the same numbers Task Manager
  shows, verified against `Get-Counter`. Do not re-add it: checked against its
  own docs (PyPI, 0.4.5), on **Windows** gputaskman's AMD path is **ADL** — the
  very library LibreHardwareMonitorLib already uses for us — and its Intel path
  is only the **WDDM counters**, which we read directly. Re-linking it would
  duplicate telemetry (no new sensors), add a GPL-3.0 Python dependency and a
  second sampling stack. The only ideas worth borrowing are (a) reading the
  driver version from the *exact PnP device* key (we match the display-class
  `DriverDesc` instead) and (b) the optional AMD SMI fallback, which exists only
  where someone installed ROCm — hence the `vendor tools:` log line.
* **The LibreHardwareMonitor GUI is not shipped.** It needed a window and UAC.
  The helper links the MPL-2.0 *library* only, runs unelevated (vendor
  user-mode APIs), and is a child process that dies with the app.
* **No kernel driver.** Motherboard/CPU sensors would need PawnIO; deliberately
  out of scope. GPU sensors are the limit of what we show.
* **Discrete-by-default, combined on demand.** `gpu_kind(name)` classifies an
  adapter by *identity*: NVIDIA always discrete; Intel "Arc(TM) Graphics" (Core
  Ultra) and UHD/Iris integrated while "Arc A770/B580" are cards; AMD discrete
  only for RX / Radeon Pro / FirePro / VII / Instinct. That matters because an
  APU reports its BIOS carve-out as *dedicated* VRAM, so a size-only rule sees
  two real cards. `default_view(groups)` opens on the discrete card with the most
  dedicated VRAM, falling back to the VRAM spread only when nothing identifies as
  discrete. `_view_chosen` applies it once; SLI grouping by normalised model name
  is unchanged. **The per-brand rules live in the vendor modules** (each
  `modules/{nvidia,amd,intel}.py` owns a `kind()`); `gpu_observe.gpu_kind` is now
  a thin wrapper over `modules.kind()`, which the registry dispatches by name and
  falls back to `modules.base.generic_kind` (the VRAM-size rule) for a name no
  vendor claims. Add a vendor's classifier in its own module, not the monolith.
* **The version is `major.minor.patch`, and the patch is the build.**
  `APP_VERSION` is the release line (`1.1`) and moves only for a minor/major
  release - the only time CHANGELOG.md gains a section (`## [1.1]`), which
  every build of that line reuses as its release notes. Each build stamps its
  own patch: `tools/version.py --next-build` returns `GPU_OBSERVE_BUILD` when
  set (CI passes `github.run_number`, monotonic per repository) and otherwise
  increments `.build-number`; `--stamp N` writes `_build_stamp.py` (imported
  by the app as `VERSION_FULL = "1.1.N"`), `.build/version_info.txt` (patch
  field, handed to PyInstaller) and `.build/build-number.txt` (reused by
  `build-installer.bat`, so the app and the Setup EXE report the same build).
  All three are gitignored, so a build never dirties the tree. The log opens
  with `1.1.N <when> (local|ci)` and the version chip reads `v1.1.N`.
  `--artifacts` fails if the EXE's patch field is 0 or disagrees with the stamp.
* **0.25 s default interval** (`DEFAULT_INTERVAL`, the same value the dropdown
  lists); sensors follow it (helper floor 100 ms), while
  `nvidia-smi` (≤2/s) and process counters (2/s) are decoupled so 0.1 s is
  cheap. A saved `interval` in the ini still wins over the default - the default
  only seeds a first run or a cleared setting.
  The choice persists in `gpu-observe.ini` (per-user `QSettings` if read-only).
* **GGUF is parsed from the header only** (`read_gguf`): arch, layers, heads,
  embedding, params, quant, train context. Tensor data is never read. Large
  metadata arrays (tokenizer tokens/merges, 100k+ entries) must be consumed in
  full — truncating them desynchronises the whole header. Parses are memoised per
  `(path, mtime, size)` because the poller re-checks processes often. Quant is
  the dominant tensor type **by element count** (a MoE file is not "F32" just
  because it has many tiny F32 tensors).
* **Context length** prefers `--ctx-size` / `--fit-ctx` (LM Studio auto-fit) and
  only falls back to the trained context from the GGUF.
* **Driver version comes from the exact PnP device.** `nvidia-smi` wins on
  NVIDIA. Otherwise `windows_driver_version()` enumerates the *present* display
  devices under `Enum\PCI` (removed cards and stale drivers are not listed),
  follows each device's `Driver` pointer into the display class key and matches
  by device description — `_resource_desc()` unwraps the `@oem12.inf,%x%;Name`
  strings, and the PCI instance itself rarely carries `DriverVersion`, which is
  why `_class_driver_version()` exists. The display-class name scan is the
  fallback; both are cached per adapter, and only if both miss does the header
  say `Driver --`. Formats differ (registry `32.0.16.2140` vs `nvidia-smi`
  `621.40`) — the smi value wins so NVIDIA keeps its familiar form.
* **ROCm on Windows is a runtime, not a toolset.** LM Studio really does run AMD
  cards on Windows through a ROCm/HIP backend - it downloads
  `llama.cpp-win-x86_64-amd-rocm-avx2-*` plus a vendor package carrying
  `amdhip64_7.dll`/`rocblas.dll`, so no HIP SDK install is required. That is a
  runtime: it puts neither `rocm-smi` nor `amd-smi` on `PATH`, and our monitoring
  does not care which backend the model runs on. AMD's own Windows component
  table lists **`hipInfo`** as the HIP SDK's system-management tool (Linux gets
  ROCm SMI/RDC/rocminfo); `rocm-smi` is deprecated and no longer built even on
  Linux; `amd-smi` is documented Linux-first with limited Windows monitoring in
  recent ROCm. So `nvidia-smi` stays the only vendor CLI we shell out to: an
  adapter gets an `smi_index` only when its PCI bus/device/function matches a row
  from `nvidia-smi`'s own GPU list, which AMD/Intel can never do. Their telemetry
  comes from the driver libraries through LHM (ADL / IGCL). When `amd-smi` *is*
  present (a ROCm install), `AmdSmi` uses it as a gap-filler - gfx/mem activity,
  edge and hotspot temperature, socket power, GFX clock, fan - never overriding
  LHM, with a 5 s cache, a 2 s timeout and self-disable after 3 failures; the
  source label then reads `amd-smi + ADL`. `parse_amd_smi()` is deliberately
  lenient about ROCm's schema drift and ignores memory (unit changes).
  **Both now live in `modules/amd.py`** (the AMD vendor module), behind the
  `VendorSampler` contract in `modules/base.py`; the worker drives them through
  `modules.samplers()` and never names them. The
  worker also logs `vendor tools: amd-smi=… rocm-smi=… hipInfo=… xpu-smi=…`
  once per session on AMD/Intel hardware. The only NVIDIA-only values
  are power limit, PCIe link (gen/width) and the dmon-fed PCIe byte chart - and
  that chart also accepts LHM `Throughput` sensors, so a vendor that reports
  them gets it for free.
* **Sensor-source labels name the vendor API** (`NVAPI`/`ADL`/`IGCL`, plus
  `nvidia-smi` when it contributes), not the linked library. Keep it that way in
  UI text; the library attribution lives in CREDITS.md.
* **The portable build is one 64-bit file.** `helper_exe()` checks `sys._MEIPASS`
  first (the helper lives in the unpacked bundle), then the app folder.
* **One window, one helper.** `acquire_single_instance()` takes a named mutex
  in `MainWindow.__init__`; a second GUI launch shows "already running" and
  exits. `--once` never creates a window; `--shot` is refused non-modally while
  the app is open. `SensorHost._spawn()` assigns the helper to a job object with
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, so even a crash or `os._exit` takes the
  helper with us. Do not remove either guard: the old test harness left 23
  orphaned helpers and maxed the CPU.
* **x64 only, deliberately.** Three layers: `tools\build-helper.bat` compiles the
  helper with `/platform:x64` (LibreHardwareMonitorLib is a 64-bit assembly, so a
  32-bit host could never load it), `tools\build-app.bat` aborts unless
  `platform.architecture()[0] == '64bit'`, and `require_64bit()` refuses to start
  a *frozen* build that ended up 32-bit (`--once` exits 2, no dialog). Source
  runs on a 32-bit interpreter only warn. This machine has a 32-bit Python first
  on `PATH`, so the scripts default to `py -3.13` and accept
  `set PYTHON=C:\path\to\python.exe`; note `py -V:3.13` cannot take a script
  path, only `-c`/`-m`, so the scripts use `py -3.13`.
* **PyQt6, not PyQt5.** Scoped enums (`Qt.AlignmentFlag.*`,
  `QPainter.RenderHint.*`, `QHeaderView.ResizeMode.*`), `QShortcut` from
  `QtGui`, `QAbstractItemView.*` for table modes, `QFontMetrics.horizontalAdvance`
  instead of `width()`, `QSettings.Format.IniFormat`, no `AA_*HighDpi*`
  attributes (Qt 6 scales by default). Do not add PyQt5 imports back.
* **The Info tab fits itself, it never scrolls.** `grid_columns(count, w, h)`
  (pure, unit-tested) picks the column count: rows may never be shorter than
  `AdaptiveGrid.MIN_HEIGHT` (Qt paints children outside their cell instead of
  clipping, so an over-tall grid overlaps charts), and among the column counts
  that fit it picks the cells closest to a 2:1 aspect. Chart headers degrade in
  three steps - legend beside the title, legend on a second line, values only.
* **Brand tint.** `BRAND_COLORS` (NVIDIA `#76b900`, AMD `#f05252`, Intel
  `#2f8fe0`, `BRAND_NEUTRAL` for MIXED) feeds `_apply_brand()`, which only
  restyles when the colour changes so it costs nothing at 0.1 s refresh.
* **Two different spills are drawn, and they are not the same thing.**
  `offload_split(flags, layers)` reads llama.cpp's `-ngl`; the Model-details
  segments paint weights beyond it orange (`SEG_CPU`) and the caption says
  `N/M layers on CPU`. That is the *weights* case. Separately, the KV cache can
  exceed the VRAM left after the weights while every weight layer stays on the
  GPU (LM Studio auto-fit: `-ngl 999999` with a 150k context on 8 GB).
  `kv_placement()` computes the headroom and the theoretical overflow, but the
  host share actually drawn comes
  from the measured `shared_bytes` (WDDM shared GPU memory) capped at the used
  KV, because untouched pool pages cost no RAM. Both maps now apply the same
  ceiling: the model's spilled weights claim the measured host block first, and
  `kv_host = min(kv_used - kv_vram, shared - model_ram)`. Without that cap a
  265 MB shared block on an NVIDIA laptop painted 1.44 GB of KV in system RAM.
  Every warning uses the same measured tiles (`tiles["kv_host"]`, the process's
  `shared_bytes`), never `kv_placement()`'s theoretical overflow, so the notes,
  the caption and the bars cannot disagree. `llm_segments()` follows the same
  weights-first rule, so a resident model is never labelled as spilled. The Insights map tiles the KV
  block against the card's capacity instead (`memory_map_tiles()`, pure and
  unit-tested; boundary = the view's `vram_total` - exact for the single-card
  LLM view, summed under *All GPUs*), and its second row puts the model's RAM
  footprint next to *other apps* on a bar scaled to `system.ram_total`, so a
  spill reads as "this much of my 32 GB" rather than a floating number. The old
  per-layer histogram is gone: its 32 bars were identical whenever the model was
  uniform. LM Studio's auto-fit passes no `-ngl`, so
  once serving, the weight split is estimated from VRAM residency *minus the
  resident KV* (not the whole pool - that used to claim zero GPU layers) and
  labelled `≈`; without a ready server or a layer count, `known=False`.
  `kv_usage_percent()` exists because `/slots` repeats the whole `n_ctx` on every
  slot (see gotcha 7). `llm_segments()` still computes the same split and the
  model details panel uses it for its `weights on CPU` / `KV in system RAM`
  notes, but the old stacked bar is gone: the two capacity rows are the picture,
  and a second bar only duplicated them.
* **The weights/cache split is read, not inferred.** Windows gives per-process totals (Local / Non Local Usage) and nothing about which allocation sits where, so the map used to derive the split from `-ngl` + the file size - and mis-derived it badly on big models (a 15.64 GB MoE on an 8 GB card drew as 100% KV cache with zero weights, because `kv_vram = min(kv_used, resident)` handed the cache the whole card when `kv_used` exceeded it). llama.cpp publishes the real split at load: per device `model buffer size`, `KV buffer size`, `compute buffer size` and `offloaded N/M layers`. `modules/placement.py` reads it (LM Studio `~/.lmstudio/server-logs`, llama-swap logs, or any extra path); `measured_model_tiles(weights_gpu=…, kv_gpu=…)` uses it. Current LM Studio backends write **no** buffer lines to their log, so `plan_from_gguf()` supplies the same numbers from the tensor table's per-layer byte sums (exact for the allocation, not an estimate). **The split itself is one rule with no priority** - see *Placement: the rules*; `tests/test_placement_invariants.py` holds it. `kv_used` is a server-wide number (GPU+RAM); never treat it as a GPU-only figure.
* **Vision is measured, not guessed.** A multimodal model is text weights plus
  the multimodal projector. llama.cpp passes the projector as a separate
  `--mmproj` GGUF, so its file size is the vision share; when a conversion
  bundles the vision tower in the main file, `read_gguf()` sums the tensors
  matching `v.` / `mm.` / `vision_tower` / `multi_modal_projector` and friends.
  `memory_map_tiles()` draws it as its own green slice (`SEG_VISION`) and the
  model details add **Text weights** / **Vision**. `--no-mmproj-offload` or
  LM Studio's `--mmproj-device none` moves it to the SYSTEM RAM row; a text-only
  model shows `--`, never a fabricated encoder.
* **A speculative draft model is a second allocation.** `--spec-draft-model`
  (plus `--draft-model` / `-md`) is parsed, its GGUF header is read, and the map
  draws it as its own magenta slice (`SEG_DRAFT`) next to the target; the model
  details add a **Draft** cell. It lives in the same process but is a separate
  entity/legend entry.
* **KV placement follows the flag, not free VRAM.** `--no-kv-offload` means
  the cache is on the CPU. `memory_map_tiles(kv_in_vram=False)` keeps the used
  KV on the SYSTEM RAM row even when the card has room, and `llm_segments()`
  puts it in `kv_host`. The map labels slices by entity (model name, Vision,
  draft model, KV cache) and keeps their colours on both rows; the SYSTEM RAM row and the ⚠
  warning mark the spill. `SEG_CPU` / `SEG_KV_HOST` remain for the Model-details
  segments and the generic "shared" block, not the LLM map. Never infer KV
  placement from free VRAM alone.
* **Model servers are discovered, not assumed.** `parse_server_flags()` reads one
  command line for the whole family - llama.cpp (`-ngl`, `-c`, `-m`), KoboldCpp
  (`--gpulayers`, `--contextsize`, a *positional* `model.gguf`), TGI
  (`--model-id`, `--max-total-tokens`) and vLLM (`--model`, `--max-model-len`).
  Every llama.cpp flag that moves weights off the card is recognised, because
  the map's names and notes depend on them: `--device none` (no offload at all;
  `offload_split()` returns every layer on the CPU), `--cpu-moe`/`-cmoe` (all
  MoE experts on CPU), `--n-cpu-ffn`/`-ncffn`, `--override-tensor`/`-ot`,
  `--no-kv-offload`/`-nkvo`, and `--no-mmproj-offload` / `--mmproj-device none`.
  The *totals* never depended on these - they are measured (Local / Non Local
  Usage); the flags only decide what the resident bytes are called and which
  notes are shown.
  `listening_ports()` fills the row's `ports` from
  `psutil.Process(pid).net_connections()`, so a server that never passes
  `--port` (Ollama's runner) is still reachable, and `LlmProbe` walks bases x
  endpoints: `/slots` first (llama.cpp: slots, tokens, KV occupancy), then
  `/metrics` (vLLM: `kv_cache_usage_perc`, `num_requests_running`, and tok/s
  from the `*_tokens_total` deltas). The winner is cached until it stops
  answering, so a dead server re-discovers on the next tick. vLLM has no slot
  count (`slots_total` stays None); a `/slots` answer must be a JSON *list*.
* **Segment colours are shared.** `SEG_WEIGHTS` / `SEG_VISION` / `SEG_DRAFT` /
  `SEG_KV` / `SEG_KV_HOST` / `SEG_CPU` / `SEG_ACTIVATION` / `SEG_UNKNOWN`
  (with
  `segment_color()`) drive the LLM-Insights memory map. They are deliberately
  saturated (a test asserts ≥ 4.5:1 contrast on the `#131418` panel).
* **Diagnostics are part of the product.** Qt messages, thread crashes, sampler
  failures, LLM/native/default-view transitions and the build stamp all go to
  `gpu-observe.log`. Keep it that way: when a tester says "it just stopped", that
  file is the only evidence we get.

## Distribution & updates

* **Auto-update** (`UpdateCheck` / `UpdateDownload` / `install_update`) checks
  `api.github.com/repos/<GITHUB_REPO>/releases/latest` once, 5 s after start, in
  frozen builds only. A newer tag shows a Yes / No / *Skip this version* prompt
  (the skip is stored as `skip_update` in the ini), then a modal
  `QProgressDialog` streams the EXE to `%TEMP%\GPU-Observe-update.exe` with a
  working Cancel, then a detached `gpu-observe-update.ps1` shows a small
  "Installing GPU Observe update..." window (WinForms, started with `-Sta`;
  keep the script ASCII-only because Windows PowerShell 5.1 reads the UTF-8
  file as ANSI), waits for our PID, copies over `sys.executable`, relaunches
  and deletes itself. **Before the relaunch, drop PyInstaller's `_MEIPASS2` /
  `_PYI_*` variables** (`clean_update_env()` and the script's own `Remove-Item`):
  a one-file build inherits them, reuses the old `_MEI...` folder, and dies with
  `Failed to load Python DLL ... python313.dll` when the old bootloader deletes
  it. **Bootstrap note:** builds up to 1.1.28 carry the `_PYI_` bug in their
  own updater, so moving *to* a fixed build must be a one-time manual
  download/run; from **1.1.29** on, the updater relaunches correctly. The
  updater window is a determinate bar that steps through waiting, copying and
  restarting.
  Every step logs
  `update: …`, including the repository slug. `--shot` runs set
  `window.headless`. **`GITHUB_REPO` comes from `_build_info.py`, which CI
  rewrites with the real `github.repository` before building**, so forks and
  renames self-target; local builds keep the committed default and
  `GPU_OBSERVE_REPO` overrides at run time. Source runs skip the check.
* **Installer (EXE, Inno Setup)** `install/gpu-observe.iss`, built by
  `tools\build-installer.bat` → `dist\GPU-Observe-<version>.<build>-Setup.exe`.
  Per-user by default (`PrivilegesRequired=lowest`,
  `{localappdata}\Programs\GPU-Observe`), a Start Menu shortcut plus a Desktop
  icon (checked by default in the wizard - untick it to skip), `[UninstallDelete]`
  removes
  `gpu-observe.ini` / `gpu-observe.log`; `SetupIconFile` reuses
  `assets/gpu-observe.ico`. `AppId` is a fixed GUID
  `{B7E3B6A2-…}` so upgrades replace instead of stacking. Verified silent
  install → uninstall (files, shortcuts, HKCU key) on this machine.
  `AppMutex=Local\GPU-Observe-single-instance` lets Setup see a running window
  even when Restart Manager cannot; `DisableFinishedPage=yes` plus a
  non-`postinstall` `[Run]` entry launches the app and exits the wizard, so no
  `setup.tmp` process is left waiting for a Finish click; `SetupLogging=yes`
  writes a log to `%TEMP%` for diagnosis.
  **Gotcha:** from Git Bash, prefix `/VERYSILENT`-style args with
  `MSYS_NO_PATHCONV=1` or they get rewritten as Windows paths and the wizard
  opens interactively.
* **Script installer** (`install/install.ps1`) does the same without Inno for
  people who prefer a script: latest release or local EXE, shortcuts,
  `uninstall.ps1` beside the app, `HKCU\…\Uninstall\GPU-Observe`. Its `-Repo`
  default is `JustJoshinYaBud/GPU-Observe` and is *not* rewritten by CI, so a fork must
  edit that line (or pass `-Repo owner/name`) — the Setup EXE has no such
  limitation because its updater slug is baked at build time.
* **One version, three files, three guards.** `APP_VERSION` in `gpu_observe.py`
  is the source of truth; `tools/version.py` reads it for the build scripts.
  The version test plus the gate's "Version" and "No stale versions" sections
  fail if `version_info.txt` (`1.1.0.0`), the CHANGELOG section, the README
  chip, the installer defaults or any old `x.y.z` literal in a shipped file
  disagree, and CI's `Tag is a build of APP_VERSION` step refuses a tag that is
  not `v<APP_VERSION>.<build>`. Never hard-code a version fallback in a script:
  read it from the binary or the release tag (that is how `install/install.ps1`
  ended up writing a year-old version into *Apps & features*).
* **A tag build stamps the tag's patch.** CI's `Build number` step overrides
  `GPU_OBSERVE_BUILD` with the last component of `v*` (`v1.1.6` -> build 6), so
  the published EXE reports the version the tag promised; every other run keeps
  `github.run_number`. A patch release therefore bumps nothing else - the tag
  *is* the version.
* **Release assets** come from CI on `v*` tags:
  `GPU-Observe-<version>.<build>.exe` (the only EXE - the Setup EXE is still
  built and verified but no longer attached), `install/install.ps1`, `LICENSE`.
  The updater and the script installer look for the versioned name and fall back
  to the old unversioned `GPU-Observe.exe` for earlier releases. The upload
  step stages the portable under `dist/release/` first, so the Setup EXE cannot
  be swept up by the glob (the first v1.1.28 run attached it; the extra asset
  was deleted from the release). **Transitional alias:** v1.1.28 also carries a
  byte-identical `GPU-Observe.exe` so pre-1.1.28 installs, whose updater only
  knows that name, can update; remove it from a later release once those
  installs have moved (the release page otherwise shows two EXEs again). The
  release body is the matching `## [<version>]` section of CHANGELOG.md
  (extracted by a workflow step into `release-notes.md`), and the title is
  `GPU Observe <tag>`. Bump `APP_VERSION`, `version_info.txt` and CHANGELOG
  before tagging.
* **Publishing** is `tools/publish.ps1 -Repo owner/GPU-Observe` after creating
  the empty repo: it adds `origin`, pushes `main` and the tags. The first push
  is where Git Credential Manager asks for the GitHub sign-in.
* **.gitignore policy:** `build/`, `dist/`, `*.spec`, caches, runtime state
  (`gpu-observe.ini`, `gpu-observe.log`, `_*.png`) and **`context.md`** are
  never published. `docs/*.png` are part of the repo.

## Discoverability (repo settings + files)

Search engines and coding agents find a GitHub repo through its name, About
line, topics, README and any `llms.txt` / `AGENTS.md`. The files live in the
repo; the About line and topics are repository settings (Settings → General),
so only the maintainer can change them.

* **About description** (under the repo name): `Open-source Windows GPU monitor:
  per-process VRAM, Shared GPU memory, temps and LLM placement (llama.cpp,
  LM Studio, vLLM) on NVIDIA, AMD and Intel.`
* **Topics** (About → gear): `gpu-monitor`, `vram`, `gpu-memory`, `windows`,
  `nvidia`, `amd`, `radeon`, `intel-arc`, `rocm`, `llama-cpp`, `lm-studio`,
  `vllm`, `gguf`, `kv-cache`, `moe`, `pyqt6`, `hardware-monitoring`,
  `task-manager`, `gpu-utilization`. With the GitHub CLI:
  `gh repo edit JustJoshinYaBud/GPU-Observe --add-topic gpu-monitor ...`
  (that edits the remote, so the user runs it).
* **Social preview** (Settings → General): the VRAM Insights screenshot, so a
  shared link shows the product instead of a grey rectangle.
* **In-repo files:** `README.md` carries the keyword-led intro, the FAQ
  (question headings are what people search for) and a Keywords section;
  `llms.txt` is the machine-readable summary; `AGENTS.md` is the coding-agent
  entry point and `CLAUDE.md` points at it.
* **Off-repo** moves ranking further than file edits: a release announcement
  with both screenshots, a GitHub Pages landing page with
  `SoftwareApplication` JSON-LD, and listings in awesome-gpu / awesome-windows /
  Task-Manager-alternative lists. Backlinks from real pages are the strongest
  signal; GitHub topics are the first filter humans and agents use.

## The gate: preflight.py

One command replaces the old prose checklist. `tools/preflight.py` checks, in
this order: 64-bit interpreter → required files → version agreement
(`APP_VERSION`, `version_info.txt`, CHANGELOG section, README chip, both
installers) → **no stale version literal anywhere** (every `x.y.z` in the
shipped text files must be `APP_VERSION`; history, tests and third-party
versions are allowlisted) → one repository slug everywhere → junk in git +
`.gitignore` coverage → code invariants (PyQt6 only, the log strings
`event loop finished` / `window closing` / `sys.excepthook`, `require_64bit`) →
build stamping (both build scripts and the app actually use the stamped files) →
the workflow still runs the gate and still attaches the release assets → git
state → lint and tests.

| Invocation | Use it for |
|---|---|
| `py -3.13 tools/preflight.py` | before a push; `--ci` drops the git-state checks (what CI runs) |
| `--release` | before creating/pushing a `v*` tag: clean tree, version is the newest CHANGELOG section, tag points at HEAD |
| `--artifacts` | before handing a build to a tester: `dist\*.exe` exists, reports `APP_VERSION`, newer than its inputs |
| `--no-tests` | fast loop while editing |

`.githooks/pre-push` runs it on every push and adds `--release` when a `v*` tag
is pushed. Pushing itself is opt-in: the hook **refuses** anything without
`GPU_OBSERVE_PUSH_APPROVED=1` (so ask the user first - local commits need no
approval), and `SKIP_PREFLIGHT=1` additionally skips the checks. The hook is **opt-in per
clone** - run `tools\install-hooks.ps1` once (it sets `core.hooksPath`). The
gate's own helpers are tested in `tests/test_preflight.py`, so it is not
untested code guarding tested code.

## Verifying a change

1. `py -3.13 tools/preflight.py` — the gate runs pyflakes and the 235 tests
   itself, so one command replaces the old two. Use the 64-bit interpreter:
   the 32-bit one on `PATH` has no PyQt6.
2. `Run GPU-Observe.bat` (or `py -3.13 gpu_observe.py`) → opens on the discrete
   card, Info shows charts, VRAM Insights lists real processes, the dropdown switches
   views; close it and confirm **no `sensor-host.exe` or `GPU-Observe.exe` is
   left** (`Get-Process sensor-host`), and that the log ends with
   `event loop finished`.
3. `--once --out snap.json` → adapters, processes and sensors must all be
   non-empty (adapters appear within ~1 s; the wait is 15 s max). `--once` is a
   raw sample: it has no UI-shaped `snap`/`llm` per process.
4. `build.bat` → close any running app, then run
   `dist\GPU-Observe.exe --shot t.png --tab 1` and eyeball the PNG (the Setup
   EXE lands next to it, same build number).
5. If you touched the helper: confirm `--once` still returns `adapters` (the
   watcher thread fills them asynchronously) and that a 0.1 s interval does not
   peg a CPU core.

### Before handing a build to a tester

- [ ] `py -3.13 tools/preflight.py --artifacts` green (pyflakes, 235 tests, EXE version)
- [ ] helper + app rebuilt; `dist\GPU-Observe.exe` timestamp matches the source
- [ ] `--once` returns adapters, processes and sensors
- [ ] all three tabs render (`--shot --tab 0..2`)
- [ ] log has no `qt warning`, `crashed`, `thread crashed` or `sampler stopped`
- [ ] no `sensor-host.exe` left running afterwards
- [ ] `TESTING.md` travels with the build (or a link to it does)

## Known gaps / natural next steps

* **Coverage is not equal across servers.** LM Studio / llama-server /
  llama-swap / llamafile fill everything (`/slots`). vLLM fills KV%, running
  requests and tok/s (`/metrics`) but has no slot count. Ollama's runner and
  KoboldCpp are found by process + listening port; whether `/slots` answers
  depends on the build, and without it they fall back to the GGUF/VRAM
  estimate. `vllm serve <repo>` (model as a positional argument) is not
  parsed - only `--model` / `--model-id` are.
* **Draft-model coverage is weight-only.** `--spec-draft-model` size/quant/
  layers are itemized; the draft's own KV pool and runtime stay in the process
  residual. MoE expert weights *are* itemized now: `read_gguf()` sums the
  `ffn_*_exps` tensors (`expert_bytes` / `moe_layers`) and `--n-cpu-moe N`
  converts to `N x per-layer` bytes on the CPU (`expert_cpu_bytes`), which is
  what makes the map's model/RAM split match the loader on a 35B MoE.
* **Collector under extreme spill.** On a 27B Q4 + 40k/8 GB config the helper's
  DXGI/PDH watcher can take ~18 s or return empty while sensors still arrive;
  `--once` waits 15 s and can come back empty. `Get-Counter` and
  `llm_process_info(pid)` still work. Next fix: retry/log/reinitialize the
  watcher and wait for the first non-empty sample in `--once`. Partially fixed
  (1.1.24): the helper publishes the adapter-level counters on their own pass
  and the map shows the card's measured usage with a `collecting…` caption
  while per-process attribution warms up, instead of ~30 s of blank map.
* Per-process engine attribution: the Processes table has per-process GPU %, the
  Compute activity chart is adapter-wide.
* The chosen view is not persisted — only the interval is.
* **AMD LLM validation** — validated on the RX 7800 XT with Qwen3.8-9B Q5
  (16k context, 4 slots, 2.06 GB pool) and the 35B Q4 spill runs: the LLM map,
  the `shared`/KV split and the warnings all agreed with the measured counters.
  Intel Arc is still unvalidated. The per-process counters are settled:
  `Local Usage`/`Non Local Usage`, never `Dedicated Usage`/`Shared Usage`.
* No code signing: a fresh download may trip SmartScreen, so testers should use
  "More info → Run anyway".
* `--once` is intentionally simple (one helper sample); a proper CLI JSON dump
  of everything the UI shows would be nicer.

