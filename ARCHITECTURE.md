# Architecture

GPU Observe is a PyQt6 window on top of a tiny C# sensor helper. The front
interface is one file (`gpu_observe.py`); the pure, testable logic - vendor
identity, GGUF parsing, server discovery, the memory-map split - lives in the
`modules/` package and is imported back, so the monolith never hard-codes a
brand or re-derives a rule.
This document is the map: what runs where, how data reaches the screen, and how
a release is built, installed and updated. Day-to-day rules for changing the
code live in [AGENTS.md](AGENTS.md); this file is the newcomer's tour.

---

## 1. What runs where

```
┌───────────────────────────── GPU-Observe.exe (PyQt6) ─────────────────────────────┐
│                                                                                   │
│  SensorHost (QThread) ── spawns ──▶ helper/sensor-host.exe (C#, x64, no window)    │
│        ▲  reads "DATA {json}" lines │  LibreHardwareMonitorLib: NVAPI/ADL/IGCL     │
│        │                            │  DXGI adapters + VRAM, PDH GPU counters      │
│  NvidiaSmi / PcieDmon (QThreads) ───┘  (one-shot queries / dmon streaming)         │
│                                                                                   │
│  SystemSampler (psutil)  ─┐                                                       │
│  LlmProbe (QThread)      ─┼──▶  MonitorWorker (QThread)                           │
│    HTTP /slots + cmdline ┘        merges adapters → cards, attaches processes,    │
│                                   emits one payload per interval (pyqtSignal)     │
│                                              │                                    │
│                                              ▼                                    │
│                                   MainWindow.on_data                              │
│                     charts · cards · memory maps · tables · model details         │
└───────────────────────────────────────────────────────────────────────────────────┘
```

There is **no kernel driver**. Everything the helper reads comes from vendor
user-mode APIs (NVAPI / ADL / IGCL) and Windows' own GPU performance counters.
The app is single-instance (a named mutex refuses a second window), and the
helper is a child process assigned to a Windows job with
`KILL_ON_JOB_CLOSE` - it dies with the app even on a crash or hard exit.

## 2. Repository map

| Path | Role |
|---|---|
| `gpu_observe.py` | The front interface: collector threads, widgets, updater, CLI (~5.3k lines). Pure logic with a natural seam now lives in `modules/` and is imported back; the monolith re-exports the names so `gpu_observe.<name>` still works |
| `modules/base.py` | The vendor-profile/sampler contract + shared primitives (`MIB`, `norm_name`, `generic_kind`) |
| `modules/{nvidia,amd,intel}.py` | Per-brand identity tables, sensor names, `kind()` classifiers, CLI samplers |
| `modules/gguf.py` | GGUF file parsing: header walk, tensor table, quant/vision/MoE-expert shares, KV geometry. Reports facts about a model file; never placement policy |
| `modules/servers.py` | Model-server discovery: one command-line parser for the whole llama.cpp family + KoboldCpp/TGI/vLLM, listening ports, `/slots` + Prometheus parsing |
| `modules/memorymap.py` | The two capacity bars: the one split rule (`measured_model_tiles`, `memory_map_tiles`, `owner_map_tiles`), `llm_segments`, `offload_split`, `normalize_process_vram`, `spill_state`, the SEG colour palette |
| `modules/placement.py` | llama.cpp's load report parser (`model/KV/compute buffer size`, `offloaded N/M layers`) + the GGUF layer plan |
| `helper/sensor_host.cs` | C# 5 collector; prints one `DATA {…}` JSON line per sample |
| `helper/sensor-host.exe` | Compiled collector (`/platform:x64`) |
| `helper/*.dll` | LibreHardwareMonitorLib and dependencies (MPL-2.0, unmodified) |
| `tools/build-helper.bat` | Compiles the helper with Windows' `csc.exe` |
| `tools/build-app.bat` | PyInstaller one-file build → `dist\GPU-Observe.exe` |
| `install/install.ps1` | Per-user installer: latest release, shortcuts, uninstall entry |
| `tests/test_gpu_observe.py` | Pure-function test suite (no GPU, no Qt window needed) |
| `tests/test_placement_invariants.py` | Sweeps the input space against the six placement invariants |
| `.github/workflows/build.yml` | CI: pyflakes + tests, build, verify x64, publish on `v*` tags |
| `docs/` | Screenshots used by the README |
| `AGENTS.md` | Working rules and gotchas for agents/contributors |
| `TESTING.md` | Manual checklist for handing a build to a tester |
| `CHANGELOG.md` | User-visible changes per release |

## 3. Data pipeline

1. **SensorHost** spawns `sensor-host.exe <interval-ms>` with
   `CREATE_NO_WINDOW`, reads stdout line by line and keeps the last sample.
   Lines not starting with `DATA ` are ignored (the library occasionally logs).
2. **NvidiaSmi** supplies values LHM does not expose on NVIDIA (power limit,
   PCIe link speed, driver version). **PcieDmon** streams PCIe byte counters.
   These vendor CLI classes - and each brand's identity table, sensor names and
   discrete/integrated classifier - live in the **`modules/`** package
   (`modules/{nvidia,amd,intel}.py`, contract in `modules/base.py`). The
   front interface pulls them from the `modules` registry and never hard-codes
   a brand; adding a vendor is one new module.
3. **MonitorWorker** runs on its own thread at the user's interval. It:
   - merges the helper's GPUs with the vendor data per adapter,
   - walks the per-process GPU counters into process rows (dedicated/shared
     bytes, GPU %), including the LLM process detection (`llama-server`,
     `vllm`, LM Studio's runtime). `dedicated` is the *resident* figure
     (`Local Usage`, falling back to `Dedicated Usage` on pre-1903 Windows) and
     `normalize_process_vram()` drops or fits any row the adapter's own usage
     contradicts, so the rows can never add up to more than the card,
   - reads the model GGUF header (`modules/gguf.py`), the optional `--mmproj`
     projector, the `--spec-draft-model` draft and the KV-offload flag
     (`--no-kv-offload`) - the command-line parsing itself is one parser for
     the whole server family in `modules/servers.py` - so the row carries
     text-weight, vision-encoder, draft and host-side KV placement separately,
   - asks **LlmProbe** for live server gauges over HTTP (`/slots`, else vLLM's
     `/metrics`),
   - emits **one payload** – see the contract in [AGENTS.md](AGENTS.md).
4. **MainWindow.on_data** groups identical adapters (SLI/NVLink), applies the
   selected view (`All GPUs` or one card), and updates the three tabs
   (Info, VRAM Insights, LLM Insights - the old Model tab is gone; its
   details live at the bottom of LLM Insights).

The UI never blocks on collection: every source is a thread, every update is a
signal, and missing values are dropped rather than shown as `--`.

## 4. UI structure

Three tabs, all driven by the same payload:

| Tab | What it answers |
|---|---|
| **Info** | "What is this card doing?" One chart per value the card broadcasts, in an adaptive grid that re-flows instead of scrolling. The VRAM chart is also the spill alarm: a solid "⚠ Warning: VRAM capacity exceeded" chip (the line itself stays blue) on a real spill - over 1 GiB of system-backed memory (`SPILL_WARNING`) **and** under 5% free, see `spill_state()`. |
| **VRAM Insights** | "Where did the VRAM go?" A live memory map broken up **per process** when no model is loaded: every owner over 1 GiB gets its own labelled slice, the rest is one grey "Other apps" block, and the system-RAM bar carries the measured **Shared GPU memory**. With a model loaded the same bar shows the model name, Vision, Draft model and KV cache instead. Either way the caption names the holders, and the tab needs no model, so it is never blank. |
| **LLM Insights** | "What is the model doing?" KV occupancy, throughput, the model's memory map (the model name / Vision / Draft model / KV cache, with the same colours on the VRAM and SYSTEM RAM rows), and the GGUF details panel at the bottom with its text-weight, vision and draft sizes. |

### Memory map maths

All of this lives in **`modules/memorymap.py`** (pure, unit-tested; the
tests import it through `gpu_observe.<name>` re-exports). Two tiling
functions produce the bars. `memory_map_tiles()` models the *loader's plan* - a model file, an `-ngl` split, a KV
pool - and fills the card even when the driver could not honour the plan.

Where the split *comes from*: `modules/placement.py` parses llama.cpp's own
load report (`model buffer size`, `KV buffer size`, `compute buffer size`,
`offloaded N/M layers`, per backend device) out of the server log, giving
exact per-card weights and cache. When no log exists - the current LM Studio
backend writes none - `plan_from_gguf()` computes the same allocation from the
tensor table's per-layer bytes, which is the arithmetic the loader itself runs.

`measured_model_tiles()` is what the UI actually draws,
and its split policy is stated once, in one place, as **the** rule: the cache
in use is resident at its size and the weights take the rest; a cache at least
as large as the whole card shares it in proportion. `tests/test_placement_invariants.py`
sweeps weights x cache x resident x shared across all three input paths and
asserts that neither slice can ever vanish - see *Placement: the rules* in
[AGENTS.md](AGENTS.md) before changing it.

It keeps the plan only for *names and shares* (which resident byte is weights,
which is the KV cache) but takes every total from the measurements - the
process's WDDM **Local Usage** for what is resident, **Non Local Usage** for
what is host-backed, the card's own usage, the machine's RAM. It takes a
`vision_cpu` argument so a CPU-resident vision encoder (`--mmproj-device none`)
cannot be silently put back on the GPU side by the aggregate `weights_cpu`.
It takes `weights_gpu` / `kv_gpu` when the load report has them (or the layer
plan when it does not), so the card is filled in the loader's own allocation
order instead of by a priority rule: weights first, then the cache, then
compute. With only a plan and both bigger than the card, the two share it
proportionally - claiming either first hides the other, which is the bug that
drew 15.64 GB of weights as 100% KV cache.

The placement flags (`--device none`, `--cpu-moe`, `--n-cpu-ffn`,
`--override-tensor`, `-nkvo`, both vision spellings) only decide what the
resident bytes are *called* and which notes are shown - the totals never
depended on them.

The two bars are scaled to their own capacities:

- **VRAM row** – the model (blue) + Vision (green) + the draft model
  (magenta) + the KV cache (red) + other apps (grey) + free. The fill uses the
  driver's measured dedicated usage; the model/vision/draft/KV *split* is
  derived because no driver reports it. Vision bytes come from the separate
  `--mmproj` GGUF (or vision tensors inside the model) – never from the
  architecture name. Draft bytes come from the `--spec-draft-model` GGUF.
- **SYSTEM RAM row** – the same entities when they spill + other apps + free,
  scaled to `system.ram_total`. The **colour follows the entity** across both
  rows (model blue, Vision green, draft magenta, KV cache red); the row and the ⚠ warning
  mark the spill. `--no-kv-offload` passes `kv_in_vram=False`, so the used KV
  stays on this row even when the card has room.

With no model loaded, `owner_map_tiles()` builds the same
two bars by **owner**: each process holding at least `PROCESS_SLICE_FLOOR`
(500 MB) becomes a named slice, the long tail is one grey "Other apps" block,
and the largest holder is always named so an idle desktop does not dissolve
into "Other apps". Its SYSTEM RAM row's GPU-sourced slice is the measured
**Shared GPU memory** - the WDDM shared counter summed across the card's
processes.

The card's capacity is the one exact number, so it is authoritative; the caption
always quotes the *measured* numbers (the driver pages some memory without
itemising it, so the two can differ slightly).

## 5. Build, release, update

### Local build

```bat
build.bat                  :: finds Python, installs deps, builds all three below
tools\build-helper.bat     :: C# helper -> helper\sensor-host.exe
tools\build-app.bat        :: PyInstaller one-file -> dist\GPU-Observe.exe, then the Setup EXE
tools\build-installer.bat  :: Inno Setup -> dist\GPU-Observe-<version>.<build>-Setup.exe
```

`build.bat` refuses to run on a dirty working tree: commit first (a local commit
is enough - nothing is pushed), then build. `GPU_OBSERVE_ALLOW_DIRTY=1` skips
that check for a throwaway build.

`build-installer.bat` reads `APP_VERSION` (via `tools/version.py`), needs Inno
Setup 6 (`ISCC.exe` on PATH or in Program Files; override with `ISCC=…`) and
refuses to run until the portable EXE exists. Both builds take the icon from
`assets/gpu-observe.ico` (`--icon` for PyInstaller, `SetupIconFile` for Inno).
Edit `assets/gpu-observe.svg` and re-export the ICO (16/24/32/48/64/128/256
frames) if you change it.

`build-app.bat` refuses a 32-bit interpreter: Qt 6 has no 32-bit Windows builds
and LibreHardwareMonitorLib is a PE32+ assembly. The EXE embeds the helper, Qt,
Python and the licence texts; it writes `gpu-observe.ini` and
`gpu-observe.log` next to itself on first run. It also bundles `assets/`
(`--add-data "assets;assets"`) - without it `icon_path()` finds no ICO in a
frozen build, `setWindowIcon` is never called, and the **taskbar button** shows
the default Windows icon (the desktop/Start-Menu icons still work, because
those come from the EXE's embedded `--icon` resource, a separate mechanism).

### The gate

`tools/preflight.py` is the single "is this ready to publish?" command. The git
hook, CI and the release flow all call it instead of re-implementing checks.

| Mode | Adds |
|---|---|
| `py -3.13 tools/preflight.py` | everything, including local git state (clean tree, in sync with `origin/main`) |
| `--ci` | drops the developer-machine checks - the step `build.yml` runs |
| `--release` | nothing uncommitted, `APP_VERSION` is the newest CHANGELOG section, the newest `v<version>.<build>` tag points at HEAD |
| `--artifacts` | `dist\GPU-Observe.exe` and the Setup EXE exist, report `APP_VERSION`, and are newer than their inputs |
| `--no-tests` | skips pyflakes + pytest (fast edit loop) |

Always checked: 64-bit interpreter, the files the build and release need,
version agreement (`APP_VERSION`, `version_info.txt`, CHANGELOG, README,
installer), **no stale version literal** (every `x.y.z` in the shipped text files
must be `APP_VERSION`, so an old release number cannot sit in the docs or the
Inno header after a bump; history, tests and third-party versions are
allowlisted), one repository slug everywhere, no build output or runtime state
in git, README links, code invariants (PyQt6 only, the diagnostics strings, the
x64 guard) and that `build.yml` still runs the gate and still attaches the
release assets.

`.githooks/pre-push` (installed by `tools\install-hooks.ps1`, which sets
`core.hooksPath`) runs the gate before every push, and switches to `--release`
when a `v*` tag is being pushed. Bypass once with `SKIP_PREFLIGHT=1 git push`.
The gate's own helpers are unit-tested in `tests/test_preflight.py`.

### CI

`.github/workflows/build.yml` runs the gate (`preflight.py --ci`, which includes
pyflakes and pytest) and the tag/version guard on every push/PR, builds
the EXE, verifies the PE machine type of both the app and the helper, takes a
`--once` snapshot, installs Inno Setup and builds the Setup EXE (kept for local
use), then renames the portable EXE to `GPU-Observe-<version>.<build>.exe` and
uploads that. On a `v*` tag it attaches that one EXE (what the updater
downloads), the PowerShell installer and the licence to a GitHub Release.

### Version and build numbers

The version is `major.minor.patch` and **the patch is the build number**, so
every build names itself: 1.1.1, 1.1.2, 1.1.3. `APP_VERSION` holds the release
line (`1.1`) and changes only for a minor/major release - which is also the only
moment CHANGELOG.md gains a section (`## [1.1]`), reused by every build of that
line as its release notes. Tags are `v<major>.<minor>.<build>` (v1.1.3).

`tools/version.py --next-build` reserves the number - from `GPU_OBSERVE_BUILD`
when CI sets it to `github.run_number`, otherwise from the gitignored
`.build-number` counter - and `--stamp N` writes three generated files:
`_build_stamp.py` (imported by the app: `VERSION_FULL`),
`.build/version_info.txt` (the version resource PyInstaller embeds; the patch
field carries N) and `.build/build-number.txt` (read by `build-installer.bat`,
so the Setup EXE carries the same build as the EXE it wraps). The log opens with
`1.1.N <when> (ci|local)` and the version chip reads `v1.1.N`. Nothing
generated is ever committed.

### Version bump

Only a **minor/major release** touches the version files (1.1 -> 1.2):

1. `APP_VERSION` in `gpu_observe.py` (`"1.2"`)
2. `version_info.txt` (the template stays `<line>.0.0` - the patch is stamped)
3. `CHANGELOG.md` - move Unreleased into the new section (`## [1.2]`)
4. `py -3.13 tools\preflight.py --release` - must end with `READY`
5. commit, then ask the user before publishing: `git tag -a v1.2.<build>` and
   push with `GPU_OBSERVE_PUSH_APPROVED=1`

Every other build needs no version edit at all: the patch moves by itself.

## 6. Auto-update

The app checks GitHub Releases **once, ~5 s after start** (frozen builds only;
`--shot` runs are marked headless and skip it). The version button in the header
(`v<version>`) triggers the same check manually.

```
GET api.github.com/repos/<GITHUB_REPO>/releases/latest
    tag_name newer than APP_VERSION?
        → ask the user
        → download assets[GPU-Observe-<version>.exe] to %TEMP%\GPU-Observe-update.exe
        → write %TEMP%\gpu-observe-update.ps1
        → quit the app; the script shows a determinate "Installing GPU Observe
          update..." window ("Waiting for GPU Observe to close..." → "Copying
          the new build..." → "Restarting GPU Observe..."), drops PyInstaller's
          _PYI_*/_MEIPASS2 variables, waits for our PID, copies over the exe,
          relaunches it and deletes itself
```

The environment cleanup matters: a one-file build exports
`_PYI_APPLICATION_HOME_DIR` (its `_MEI…` extraction folder) to children, so a
relaunch that inherits it reuses the old folder and dies with `Failed to load
Python DLL ... python313.dll` when the old bootloader deletes it. Builds up to
1.1.28 carry that bug in their own updater, so moving to a fixed build needs
one manual relaunch; 1.1.29 and newer relaunch cleanly.

`GITHUB_REPO` is baked in at build time: CI writes `_build_info.py` from
`${{ github.repository }}` before PyInstaller runs, so a released EXE always
checks the repository it came from (forks included). Local builds use the
default in the committed `_build_info.py`, and `GPU_OBSERVE_REPO` overrides at
run time.

The prompt offers **Yes / No / Skip this version** (`skip_update` is stored in
the ini and only suppresses that tag). Downloads run in a modal
`QProgressDialog` with a Cancel button that aborts mid-stream. Every step is
written to `gpu-observe.log` (`update: …`), so a failed check is diagnosable
without a debugger. Network failures are silent unless the user asked for the
check.

## 7. Installing

End users have three options:

- **Setup EXE**: `GPU-Observe-<version>.<build>-Setup.exe` (Inno Setup). Per-user by
default (no admin) into `%LOCALAPPDATA%\Programs\GPU-Observe`, Start Menu icon,
Desktop icon (checked by default in the wizard; untick it to skip), and a
standard uninstaller under
`HKCU\…\Uninstall\{B7E3B6A2-…}_is1`. `[UninstallDelete]` also removes the
app's `gpu-observe.ini` / `gpu-observe.log`. Administrators can pick an
all-users install in the wizard (`PrivilegesRequiredOverridesAllowed=dialog`).
`AppMutex=Local\GPU-Observe-single-instance` lets Setup see a running window;
`DisableFinishedPage=yes` plus a non-`postinstall` `[Run]` entry launches the
app and exits the wizard, so no `setup.tmp` process waits on a Finish page;
`SetupLogging=yes` writes a log to `%TEMP%`.
- **Portable**: download `GPU-Observe-<version>.<build>.exe` and run it.
  Nothing is written outside the app folder except
  `%LOCALAPPDATA%\GPU-Observe\app.log` when the folder is read-only.
- **Script**: `install\install.ps1` (PowerShell, no admin) downloads the latest
  versioned release if no portable EXE is beside it, copies it into place, creates
  shortcuts, writes `uninstall.ps1` beside the app and registers it under
  `HKCU\…\Uninstall\GPU-Observe`.

No path is code-signed, so SmartScreen may ask for "More info → Run anyway" on
first launch. The Setup EXE uses `assets/gpu-observe.ico` (`SetupIconFile`).

## 8. Invariants worth keeping

- **64-bit only.** Helper `/platform:x64`, build script refuses 32-bit Python,
  frozen builds refuse to start 32-bit.
- **PyQt6 only**, and no dependencies beyond PyQt6 + psutil (the helper carries
  the rest).
- **Vendor-neutral LLM data.** LLM Insights comes from the server's command
  line, the GGUF header, WDDM counters and `/slots` or `/metrics` — never from a
  vendor SDK.
- **Diagnostics are a feature.** Anything that stops silently must leave a line
  in `gpu-observe.log`.
- **One window, one helper.** A named mutex refuses a second GUI instance
  (`--once` bypasses it; `--shot` refuses non-modally while the app is open).
  The helper runs in a kill-on-close job, so a crash or `os._exit` cannot leave
  `sensor-host.exe` behind. The old test harness orphaned 23 helpers and maxed
  the CPU; keep both guards.
- **Pure functions are tested.** Parsing, tiling, version comparison and colour
  maths live as module-level functions so the suite runs without a GPU.

For the full list of traps (C# 5, GGUF array metadata, `/slots` n_ctx semantics,
locked binaries, …) read [AGENTS.md](AGENTS.md).
