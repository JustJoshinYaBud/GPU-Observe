# GPU-Observe

Live observability for one or more GPUs on Windows: **every value the cards
broadcast** as a rolling chart, per-process VRAM (dedicated **and** shared),
PCIe traffic, and a view *inside* a running LLM — KV-cache occupancy, token
throughput, GGUF metadata, weights/KV footprint.

![Info tab](docs/info-tab.png)

**Status:** 0.2.0 · Windows 10 1903+ / 11 · NVIDIA tested · AMD implemented via
the same code paths but not yet exercised on retail Radeon hardware · not
affiliated with TechPowerUp (GPU-Z), LibreHardwareMonitor or LM Studio.

## Install

**Setup EXE (recommended).** Download `GPU-Observe-<version>-Setup.exe` from
the latest release and run it. It installs per-user by default (no admin) to
`%LOCALAPPDATA%\Programs\GPU-Observe`, adds a Start Menu shortcut (Desktop
optional), and registers a normal uninstaller in *Apps & features*.
Administrators can choose an all-users install in the wizard.

Build it yourself with `tools\build-installer.bat` (needs [Inno Setup 6](https://jrsoftware.org/isinfo.php);
CI installs it automatically).

**Portable.** Grab `GPU-Observe.exe` from the latest release and run it.
Nothing to install — Python, Qt, psutil and the sensor helper are embedded in
the EXE; copy it anywhere. Settings live in `gpu-observe.ini` next to it.

**Script installer (no EXE).** For a per-user install without downloading the
Setup EXE:

```powershell
powershell -ExecutionPolicy Bypass -File install\install.ps1
```

It uses `GPU-Observe.exe` if it sits next to the script, otherwise downloads the
latest release. Same result as the Setup EXE: shortcuts plus an *Apps & features*
entry. `-NoDesktopShortcut`, `-InstallDir` and `-Repo` are available.

**From source:**

```bat
pip install -r requirements.txt
Run GPU-Observe.bat
```

Needs 64-bit Python 3.13 (Qt 6 no longer supports 32-bit Windows builds).

## Updates

The installed build checks GitHub Releases about five seconds after launch and,
if a newer `v*` release exists, offers to download and restart into it. The
version chip in the header (`v0.2.0`) runs the same check on demand. Forks can
set `GPU_OBSERVE_REPO=owner/name` to point at their own releases. Every step is
logged as `update: …` in `gpu-observe.log`.

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — how the pieces fit: threads, payload,
tabs, build, release and update flow
- [AGENTS.md](AGENTS.md) — working rules, invariants and the trap list
- [TESTING.md](TESTING.md) — the manual checklist for a build
- [CHANGELOG.md](CHANGELOG.md) — what changed per version

## Build

```bat
tools\build-helper.bat    :: compiles helper\sensor_host.cs (needs Windows' csc)
tools\build-app.bat       :: PyInstaller one-file EXE (helper + licences embedded)
```

The app is shipped as **x64 only**: the helper is compiled with
`/platform:x64` (LibreHardwareMonitorLib is a 64-bit assembly) and the UI runs on
64-bit Python + **PyQt6/Qt 6**. `build-app.bat` needs a 64-bit Python 3.13 with
PyQt6, `psutil` and `PyInstaller`, and refuses to build with a 32-bit
interpreter. It uses `py -3.13` by default; point it elsewhere with
`set PYTHON=C:\Python313\python.exe`.

```bat
pip install PyQt6 psutil pyinstaller pytest pyflakes
```

Both scripts are idempotent. Close any running GPU-Observe.exe / sensor-host.exe
first — Windows locks the binaries.

Tests (no GPU needed — use the same 64-bit interpreter that can import PyQt6):

```bat
py -3.13 -m pytest tests -q
```

## Testing a build

What to exercise and what to send back is in [TESTING.md](TESTING.md). Short
version: run the EXE, and if anything looks wrong attach the `gpu-observe.log`
that sits next to it — it names the build, the model servers it saw and any
warning or crash.

## What it shows

| Tab | Contents |
|---|---|
| **Info** | One rolling chart per broadcast value — utilisation, VRAM, temperatures (GPU / hot spot / memory junction), engine loads, compute activity (CUDA / compute queue, plus DMA copy), clocks, board power, voltage, fan, system memory, PCIe RX/TX. Values the card doesn't report have no chart, and the grid re-flows to fit the window, so nothing needs scrolling |
| **VRAM Insights** | Where the VRAM went: a live memory map (the biggest VRAM user against every other process, VRAM bar above a system-RAM bar) and every process on the GPU — click a row for details, double-click an LLM row for its model |
| **LLM Insights** | KV-cache occupancy, tokens cached, gen/prefill tok/s, slots, prefix-cache hit rate, the model's memory map (weights / KV in VRAM / KV in system RAM against the card and against total RAM), and the loaded model's details at the bottom: architecture, quantisation, params, layers, context, KV bytes per token |

![LLM Insights: KV-cache occupancy and the VRAM / system-RAM memory map](docs/llm-insights.png)

The header badge and the GPU-load readout wear the card maker's colour (green
NVIDIA, red AMD, blue Intel; neutral for "All GPUs").

`Alt+1…4` switches tabs; hover any chart for a crosshair with the exact value.
Polling: **0.5 s by default**, 0.1–5 s selectable; your choice is remembered
for the next launch.

## Multiple GPUs

All adapters are sampled at once. On any mix of integrated and discrete
graphics — Intel UHD + NVIDIA, an AMD APU + a Radeon RX, Intel Arc graphics +
anything — the app opens on the **primary discrete card** (the one with the most
dedicated VRAM). *All GPUs* in the header dropdown merges everything into one
set of charts (one series per card), one process list and one server-wide LLM
view, while picking a single card gives its rich sensor breakdown. Identical
cards (SLI / NVLink) are grouped into one entry and one series. `--gpu N` starts
on a single adapter.

## Where the numbers come from

| Data | Source |
|---|---|
| Device sensors (temps, clocks, loads, power, voltage, fan, engine loads, PCIe throughput) | `helper/sensor-host.exe` → LibreHardwareMonitorLib → NVAPI / ADL / IGCL |
| Adapters, VRAM totals, per-process dedicated + shared VRAM, GPU % | `helper/sensor-host.exe` → DXGI + Windows GPU performance counters |
| CUDA / compute-queue and copy-engine activity | `helper/sensor-host.exe` → Windows GPU Engine counters (`D3D Compute_*`, `D3D Cuda`, `D3D Copy`) — the same per-engine graph Task Manager draws, so it works for NVIDIA, AMD and Intel |
| Driver | `nvidia-smi` on NVIDIA; the Windows display-class registry on AMD/Intel |
| Power limit, PCIe link, PCIe RX/TX | `nvidia-smi` / `nvidia-smi dmon` (NVIDIA only — the PCIe byte chart hides elsewhere) |
| RAM / CPU | psutil |
| KV cache, tok/s, slots | llama.cpp `/slots` |
| Model metadata | GGUF header parsed in-process |

The helper is silent: no window, no tray icon, no administrator rights, no
kernel driver — and it exits with the app.

## Licence & credits

GPL-3.0-or-later — see [LICENSE](LICENSE). Bundled components and the projects
this owes its ideas to are listed in [CREDITS.md](CREDITS.md).

## Known limits

* GPU sensors only — motherboard/CPU sensors would need a kernel driver, which
  this project deliberately avoids.
* The Windows performance-counter *categories* are English-only, so on a
  non-English Windows the Processes table can stay empty (sensors unaffected).
* vLLM's Prometheus metrics are not parsed (llama.cpp `/slots` is).
* The memory map's capacity line is exact, but the split it implies is a
  schematic: the driver pages some of the spill without itemising it, so the
  red slice can differ from the measured "backed by system RAM" figure in the
  caption.
