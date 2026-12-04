# GPU Observe

[![Release](https://img.shields.io/github/v/release/JustJoshinYaBud/GPU-Observe?label=release)](https://github.com/JustJoshinYaBud/GPU-Observe/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/JustJoshinYaBud/GPU-Observe/total)](https://github.com/JustJoshinYaBud/GPU-Observe/releases)
![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D4)
![Licence](https://img.shields.io/badge/licence-GPL--3.0--or--later-3da639)

A Windows app that shows **everything your GPU is doing** — every sensor the
card broadcasts, where the VRAM actually went, and what a running LLM is doing
inside it. One portable EXE, no installer required, no administrator rights, no
kernel driver, no telemetry.

![Info tab](docs/info-tab.png)

It is built for the questions Task Manager can't answer: *which process is
holding my VRAM — and is it spilling into system RAM?* and *why is my model so
slow — how much of it is on the CPU?*

## Screens

**VRAM Insights** — a memory map of the biggest VRAM user against everything
else, plus every process on the card.

![VRAM Insights](docs/vram-insights.png)

**LLM Insights** — live KV-cache occupancy and throughput from the model
server, the model's memory map, and its GGUF details.

![LLM Insights](docs/llm-insights.png)

## Highlights

- **Every sensor, charted.** Utilisation, VRAM, GPU / hot-spot / memory-junction
  temperatures, engine loads, CUDA or compute-queue activity, clocks, board
  power, voltage, fan, PCIe throughput. Values your card doesn't expose simply
  have no chart.
- **Per-process VRAM, including system-backed memory.** Dedicated and shared
  bytes per process, and a VRAM chart that calls a spill out without shouting:
  the MEMORY value turns red, a solid "VRAM capacity exceeded" chip appears in
  the plot, and the shared series keeps drawing what is backed by system RAM.
- **A memory map, not a number.** Two capacity-scaled bars — the card and system
  RAM — show what the model (or the biggest game) occupies, what is spilled, and
  what everything else is using. Slices are named by entity — the model itself,
  **Vision**, the speculative **draft model**, **KV cache** — and keep the same
  colour on both rows, so a spill is the same entity on the SYSTEM RAM bar
  rather than a new colour. The spill warning stays. Works with or without a
  model loaded.
- **Inside the LLM.** KV-cache occupancy, tokens cached, prompt/decode tok/s,
  slots and prefix-cache hits from the server's `/slots` (or vLLM's `/metrics`);
  GGUF metadata (architecture, quantisation, layers, context, KV per token);
  the model split into **text weights**, its **vision encoder / multimodal
  projector** (from `--mmproj` or bundled vision tensors) and its **speculative
  draft model** (`--spec-draft-model`); per-layer placement with CPU-resident
  layers and spills called out, including when the KV cache itself is on the CPU
  (`--no-kv-offload`).
- **Multi-GPU that behaves.** Opens on the primary discrete card on any mix of
  integrated and discrete graphics (Intel UHD + NVIDIA, AMD APU + Radeon,
  Core Ultra Arc, …). *All GPUs* merges everything into one set of charts;
  identical cards (SLI/NVLink) collapse into one series.
- **Quiet by design.** The sensor helper is a child process with no window, no
  tray icon, no elevation and no driver; it exits with the app.
- **One window, one helper.** A second launch is refused with an "already
  running" message, and the helper is bound to a kill-on-close job, so even a
  crash cannot leave it orphaned.

## Install

**Setup EXE (recommended).** Grab `GPU-Observe-<version>.<build>-Setup.exe` from the
[latest release](https://github.com/JustJoshinYaBud/GPU-Observe/releases/latest)
and run it. Per-user by default (no admin) into
`%LOCALAPPDATA%\Programs\GPU-Observe`, with a Start Menu shortcut, a Desktop
shortcut (checked by default - untick it in the wizard to skip it), and a
normal uninstaller in *Apps & features*. Administrators can choose an all-users
install in the wizard.

**Portable.** Download `GPU-Observe.exe` from the
[releases page](https://github.com/JustJoshinYaBud/GPU-Observe/releases) and run
it — Python, Qt, psutil and the sensor helper are embedded. Copy it anywhere; settings live in
`gpu-observe.ini` next to it.

**Script installer (no EXE).**

```powershell
powershell -ExecutionPolicy Bypass -File install\install.ps1
```

Uses a local `GPU-Observe.exe` when present, otherwise downloads the latest
release. `-NoDesktopShortcut`, `-InstallDir` and `-Repo` are available.

**Requirements:** Windows 10 (1903+) or Windows 11, 64-bit. The EXE needs
nothing else installed. No code signing, so SmartScreen may ask for
*More info → Run anyway* on first launch.

**From source** (64-bit Python 3.13):

```bat
pip install -r requirements.txt
Run GPU-Observe.bat
```

## Updates

The installed build checks GitHub Releases about five seconds after launch and,
if a newer `v*` release exists, offers **Yes / No / Skip this version**; the
download runs in a progress dialog with a Cancel button, then the app swaps the
EXE and restarts itself. The version chip in the header (`v1.1.6`) runs the
same check on demand. Override the target with `GPU_OBSERVE_REPO=owner/name`.
Every step is logged as `update: …` in `gpu-observe.log`.

## What the tabs show

| Tab | Contents |
|---|---|
| **Info** | One rolling chart per broadcast value: utilisation, VRAM (+ system-backed memory and the spill warning), temperatures, engine loads, compute activity, clocks, board power, voltage, fan, system memory, PCIe RX/TX. Hover for a crosshair with exact numbers. |
| **VRAM Insights** | The always-on memory map and every process on the GPU: dedicated VRAM, shared memory, GPU %, and the model attached to an LLM process. Click a row for details; double-click an LLM row to open its model. |
| **LLM Insights** | KV-cache occupancy, tokens cached, prompt/decode throughput, slots, prefix-cache hit rate, the model's memory map (the model name / Vision / Draft model / KV cache against the card and against total RAM, with the same entity colours on both rows), and the model's GGUF details with its text-weight, vision and draft sizes. |

`Alt+1…3` switches tabs. Polling is **0.25 s by default** (0.1–5 s selectable) and
the choice is remembered between launches.

## Where the numbers come from

| Data | Source |
|---|---|
| Device sensors (temps, clocks, loads, power, voltage, fan, engine loads, PCIe throughput) | `helper/sensor-host.exe` → LibreHardwareMonitorLib → NVAPI / ADL / IGCL |
| Adapters, VRAM totals, per-process dedicated + shared VRAM, GPU % | `helper/sensor-host.exe` → DXGI + Windows GPU performance counters |
| CUDA / compute-queue and copy-engine activity | Windows GPU Engine counters (`D3D Compute_*`, `D3D Cuda`, `D3D Copy`) — the same per-engine data Task Manager draws, for NVIDIA, AMD and Intel |
| Driver version | `nvidia-smi` on NVIDIA; the display-class registry on AMD/Intel |
| Power limit, PCIe link, PCIe byte counters | `nvidia-smi` / `nvidia-smi dmon` (NVIDIA only; those charts hide elsewhere) |
| RAM / CPU | psutil |
| KV cache, tok/s, slots | llama.cpp-family `/slots`, else vLLM `/metrics` |
| Model metadata | the GGUF header, parsed in-process (tensor data is never read) |
| Vision encoder size | the `--mmproj` GGUF (llama.cpp family) or vision tensors inside the model GGUF |
| Draft model size | the `--spec-draft-model` GGUF header (speculative decoding) |

The LLM data is **vendor-neutral**: command line + GGUF header + Windows
counters + `/slots`, so an AMD card running a ROCm/Vulkan llama-server fills the
same panels as an NVIDIA one.

## Privacy

No telemetry, no accounts, no analytics. The only network traffic is the release
check (one unauthenticated GitHub API call, unless you ask for it), the model
server's local `/slots` endpoint, and the download itself when you accept an
update. Everything runs locally.

## Building from source

```bat
build.bat                  :: everything below, on a fresh machine too
tools\build-helper.bat     :: C# helper -> helper\sensor-host.exe
tools\build-app.bat        :: PyInstaller one-file -> dist\GPU-Observe.exe (then the Setup EXE)
```

x64 only, deliberately: Qt 6 has no 32-bit Windows builds and
LibreHardwareMonitorLib is a 64-bit assembly, so `build-app.bat` refuses a
32-bit interpreter. Dependencies: PyQt6, psutil, PyInstaller (and Inno Setup 6
for the installer).

```bat
pip install PyQt6 psutil pyinstaller pytest pyflakes
py -3.13 -m pytest tests -q
```

Before pushing or tagging, run the repository gate — version agreement, the
repository slug, junk in git, README links, the CI workflow, then lint and
tests. `tools\install-hooks.ps1` wires it into `git push`.

```bat
py -3.13 tools\preflight.py             :: before a push
tools\install-hooks.ps1                :: install the pre-push hook
py -3.13 tools\preflight.py --release  :: before a v* tag
```

Pushing is a deliberate step: the hook refuses anything without
`GPU_OBSERVE_PUSH_APPROVED=1 git push`.

Close any running `GPU-Observe.exe` / `sensor-host.exe` first — Windows locks
the binaries.

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — threads, payload, tabs, build, release and
  update flow
- [AGENTS.md](AGENTS.md) — working rules, invariants and the trap list
- [TESTING.md](TESTING.md) — the manual checklist for a build
- [CHANGELOG.md](CHANGELOG.md) — what changed per version
- [CREDITS.md](CREDITS.md) — bundling and attribution

## Known limits

- GPU sensors only — motherboard/CPU sensors need a kernel driver, which this
  project deliberately avoids.
- Windows performance-counter *categories* are English-only, so on a non-English
  Windows the process list can stay empty (device sensors are unaffected).
- vLLM publishes no slot count, so that card reads `--` on a vLLM box. TGI
  has no live feed yet (its metrics use `tgi_*` names).
- The memory map's capacity line is exact, but the split it implies is a
  schematic: the driver pages some of the spill without itemising it, so the red
  slice can differ slightly from the measured "backed by system RAM" figure in
  the caption.
- AMD support shares the same code paths as NVIDIA but has not yet been exercised
  on retail Radeon hardware; the log line `vendor tools: …` records what was
  found.

## Licence & credits

GPL-3.0-or-later — see [LICENSE](LICENSE). Bundled components and the projects
this owes its ideas to are listed in [CREDITS.md](CREDITS.md). Not affiliated
with LibreHardwareMonitor, LM Studio or any GPU vendor.
