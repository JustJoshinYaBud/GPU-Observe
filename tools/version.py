"""Print APP_VERSION from gpu_observe.py (used by the build scripts)."""
import pathlib
import re

source = pathlib.Path(__file__).resolve().parent.parent / "gpu_observe.py"
text = source.read_text(encoding="utf-8")
match = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)", text)
if not match:
    raise SystemExit("APP_VERSION not found in gpu_observe.py")
print(match.group(1))
