# Credits

GPU-Observe stands on other people's work. None of the components below are
modified except where noted, and each keeps its own licence.

## Data sources and prior art

**gputaskman** — https://pypi.org/project/gputaskman/ — GPL-3.0
The project GPU-Observe grew out of. Its per-process VRAM attribution, adapter
ordering and LLM/model inspection shaped the design; the current build no
longer links it, and its collectors were replaced by the native Windows APIs
described below. Thanks to its author for showing what the data could look
like.

**LibreHardwareMonitor** — https://github.com/LibreHardwareMonitor/LibreHardwareMonitor —
MPL-2.0 (see `helper/LICENSE-MPL-2.0.txt`, `helper/NOTICE.txt`)
`LibreHardwareMonitorLib.dll` and its dependencies ship unmodified inside
`helper/`; `helper/sensor_host.cs` is our own code that links against them to
read GPU sensors from NVAPI (NVIDIA), ADL (AMD) and IGCL (Intel).

**llama.cpp / ggml** — https://github.com/ggml-org/llama.cpp — MIT / Apache-2.0
The `/slots` endpoint and the GGUF container format come from this project.
GPU-Observe speaks both as a client; no llama.cpp code is bundled.

**GPU-Z (TechPowerUp)** — https://www.techpowerup.com/gpuz/
Design inspiration only: the idea of listing every sensor a card broadcasts,
with a value and a small bar. No code, assets, logo or branding from GPU-Z is
used, and GPU-Observe is **not affiliated with or endorsed by TechPowerUp**.

**Windows GPU performance counters / DXGI** — Microsoft
`GPU Process Memory`, `GPU Engine` and `GPU Adapter Memory` are the documented
counters Task Manager reads; DXGI provides adapter identity. Both are public
platform APIs.

## Runtime libraries

| Component | Licence | Where |
|---|---|---|
| PyQt6 / Qt 6 | GPLv3 | bundled in the EXE, texts in `licenses/pyqt6` |
| PyQt6-sip (binding runtime) | BSD-style (Riverbank) | bundled in the EXE, `licenses/pyqt6-sip` |
| Python 3.13 (x64) | PSF licence | `PYTHON-LICENSE.txt` |
| psutil | BSD-3-Clause | bundled in the EXE |
| PyInstaller (bootloader) | GPLv2 with exception | `licenses/pyinstaller` |

The shipped executable is 64-bit only: Python, PyQt6/Qt6 and the sensor helper
are all x64, and `tools\build-app.bat` refuses to produce a 32-bit build.

## Notes on reuse

* GPU-Observe as a whole is GPL-3.0-or-later (see `LICENSE`) — the same family
  as PyQt6, so combining them is fine.
* LibreHardwareMonitorLib is MPL-2.0, which the FSF treats as compatible with
  the GPLv3; it is redistributed unmodified with its notices, and its source is
  available from the project link above.
* If you fork this and want to ship binaries, remember PyQt6's GPLv3: the
  combined work must stay GPLv3 and the source must be available. (PySide6,
  LGPL, is the usual escape hatch if you ever need a permissive licence.)
