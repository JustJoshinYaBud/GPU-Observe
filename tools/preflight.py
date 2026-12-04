r"""Pre-push / pre-release gate for GPU Observe.

One command answers "is this tree fit to publish?": version agreement, repository
slug, junk in git, dead README links, code invariants, the CI workflow itself,
local git state, release-tag rules and finally lint + tests.

    py -3.13 tools/preflight.py              # before pushing (also run by the hook)
    py -3.13 tools/preflight.py --ci         # what .github/workflows/build.yml runs
    py -3.13 tools/preflight.py --release    # before creating/pushing a v* tag
    py -3.13 tools/preflight.py --artifacts  # also verify dist\*.exe, if built

Exit status 0 means ready; 1 means something must be fixed first. The pre-push
hook (`.githooks/pre-push`, installed by `tools/install-hooks.ps1`) runs this for
you; `SKIP_PREFLIGHT=1 git push` bypasses it once.

Only the standard library is used, plus pytest/pyflakes which are already dev
requirements of this repo.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "GPU-Observe"          # repository name, matched case-insensitively

REQUIRED_FILES = [
    "gpu_observe.py",
    "requirements.txt",
    "version_info.txt",
    "_build_info.py",
    "README.md",
    "CHANGELOG.md",
    "ARCHITECTURE.md",
    "AGENTS.md",
    "TESTING.md",
    "LICENSE",
    "CREDITS.md",
    "THIRD-PARTY-NOTICES.txt",
    "PYTHON-LICENSE.txt",
    "Run GPU-Observe.bat",
    "build.bat",
    ".gitignore",
    ".gitattributes",
    "assets/gpu-observe.svg",
    "assets/gpu-observe.ico",
    "helper/sensor_host.cs",
    "helper/sensor-host.exe",
    "install/gpu-observe.iss",
    "install/install.ps1",
    "tools/build-app.bat",
    "tools/build-helper.bat",
    "tools/build-installer.bat",
    "tools/version.py",
    "tools/publish.ps1",
    "tools/install-hooks.ps1",
    "tools/preflight.py",
    ".githooks/pre-push",
    ".github/workflows/build.yml",
]

# Patterns .gitignore must keep, so a careless `git add -A` cannot publish them.
REQUIRED_IGNORES = ["build/", "dist/", "*.spec", "__pycache__/",
                    "gpu-observe.ini", "gpu-observe.log", "context.md",
                    ".build/", ".build-number", "_build_stamp.py"]

# Version literals that are legitimately *not* this project's version - third-party
# tooling quoted in the docs. Anything else must equal APP_VERSION, so a file can
# no longer sit on an old release number unnoticed.
VERSION_ALLOWLIST = {
    "0.3.1", "v0.3.1",            # version_tuple() docstring examples
    "0.4.5",                       # gputaskman, the dependency we removed
    "0.9.6", "v0.9.6",            # LibreHardwareMonitorLib upstream (helper/NOTICE.txt)
    "4.0.30319", "v4.0.30319",    # .NET Framework csc.exe path
    "127.0.0",                     # localhost
    "32.0.16",                     # driver-version format example
}

# History and third-party texts are supposed to name old versions.
VERSION_SCAN_SKIP = ("CHANGELOG.md", "tests/", "licenses/", "docs/",
                     "PYTHON-LICENSE.txt", "THIRD-PARTY-NOTICES.txt")
TEXT_SUFFIXES = {".py", ".md", ".txt", ".bat", ".ps1", ".iss", ".yml", ".yaml"}

# Files whose repository URLs must all point at _build_info.GITHUB_REPO.
SLUG_FILES = [
    "README.md",
    "ARCHITECTURE.md",
    "TESTING.md",
    "_build_info.py",
    "gpu_observe.py",
    "install/install.ps1",
    "install/gpu-observe.iss",
    "tools/publish.ps1",
    ".github/workflows/build.yml",
]

# Files compared against the built EXE for the --artifacts staleness check.
BUILD_INPUTS = ["gpu_observe.py", "version_info.txt", "helper/sensor-host.exe",
                "assets/gpu-observe.ico", "_build_info.py"]


class Gate:
    """Collects pass/warn/fail results and prints them grouped by section."""

    def __init__(self) -> None:
        self.passed = 0
        self.warned = 0
        self.failed = 0

    def group(self, title: str) -> None:
        print(f"\n{title}")

    def ok(self, name: str, detail: str = "") -> None:
        self.passed += 1
        print(f"  [ok]   {name}{f'  ({detail})' if detail else ''}")

    def warn(self, name: str, detail: str = "") -> None:
        self.warned += 1
        print(f"  [warn] {name}{f'  ({detail})' if detail else ''}")

    def fail(self, name: str, detail: str = "") -> None:
        self.failed += 1
        print(f"  [FAIL] {name}{f'  ({detail})' if detail else ''}")

    def check(self, name: str, condition: object, problem: str = "",
              detail: str = "") -> bool:
        if condition:
            self.ok(name, detail)
            return True
        self.fail(name, problem)
        return False


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def read_text(rel: str) -> str:
    path = ROOT / rel
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def git(*args: str) -> str | None:
    """stdout of a git command, or None when it fails / git is missing."""
    try:
        done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                              text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip()


def tracked_files() -> list[str] | None:
    out = git("ls-files")
    return None if out is None else [line for line in out.splitlines() if line]


def app_version() -> str:
    match = re.search(r"^APP_VERSION\s*=\s*['\"]([^'\"]+)", read_text("gpu_observe.py"), re.M)
    return match.group(1) if match else ""


def repo_slug() -> str:
    match = re.search(r"^GITHUB_REPO\s*=\s*['\"]([^'\"]+)",
                      read_text("_build_info.py"), re.M)
    return match.group(1) if match else ""


def changelog_section(text: str, version: str) -> str | None:
    match = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)",
                      text, re.M | re.S)
    return match.group(1).strip() if match else None


def strip_comment_lines(rel: str, text: str) -> str:
    """Drop whole-line comments so illustration URLs cannot trip the slug scan."""
    if rel.endswith(".iss"):
        markers = (";",)
    elif rel.endswith((".bat", ".cmd")):
        markers = ("rem ", "::")
    else:
        markers = ("#", "//")
    kept = [line for line in text.splitlines()
            if not line.lstrip().lower().startswith(markers)]
    return "\n".join(kept)


def _version_literal_allowed(token: str, version: str) -> bool:
    """The release line itself, any build of it (1.1.3, v1.1.12), or a known extra."""
    if token in VERSION_ALLOWLIST:
        return True
    for prefix in (version, f"v{version}"):
        if not token.startswith(prefix):
            continue
        if token == prefix:
            return True
        rest = token[len(prefix):]
        if rest.startswith(".") and rest[1:].isdigit():
            return True          # a build of this line: 1.1.3, v1.1.12
    return False


def version_literals(files: dict[str, str], version: str) -> list[str]:
    """'file:line: <literal>' for every version literal that is not the current one."""
    pattern = re.compile(r"\bv?\d+\.\d+\.\d+\b")
    offenders = []
    for rel, text in files.items():
        for number, line in enumerate(text.splitlines(), 1):
            for match in pattern.finditer(line):
                if not _version_literal_allowed(match.group(0), version):
                    offenders.append(f"{rel}:{number}: {match.group(0)}")
    return offenders


def version_tuple(text: str) -> tuple[int, ...]:
    """'v1.1.3' -> (1, 1, 3); used to pick the newest tag of a release line."""
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3]) or (0,)


def scanned_text_files(tracked: list[str] | None) -> dict[str, str]:
    """The shipped text files whose versions must all be current."""
    if tracked is None:
        tracked = [path.relative_to(ROOT).as_posix()
                   for path in ROOT.rglob("*") if path.is_file()]
    files = {}
    for rel in tracked:
        if rel.startswith(VERSION_SCAN_SKIP) or ".git/" in rel:
            continue
        if (ROOT / rel).suffix.lower() not in TEXT_SUFFIXES:
            continue
        files[rel] = read_text(rel)
    return files


def stale_owner_urls(texts: dict[str, str], owner: str) -> list[str]:
    """'file: github.com/<wrong owner>/GPU-Observe' for every foreign owner.

    Comment lines are ignored first, so an illustration like
    `# publish.ps1 -Repo yourname/GPU-Observe` does not count as a stale slug.
    """
    pattern = re.compile(rf"github\.com/([\w.-]+)/{re.escape(PROJECT)}", re.I)
    wrong = []
    for rel, text in texts.items():
        for match in pattern.finditer(strip_comment_lines(rel, text)):
            if match.group(1).lower() != owner.lower():
                wrong.append(f"{rel}: {match.group(0)}")
    return wrong


def dead_relative_links(text: str) -> list[str]:
    dead = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        spec = target.strip("<>").split("#", 1)[0]
        if not spec or re.match(r"^[a-z][a-z0-9+.-]*:", spec, re.I):
            continue
        if not (ROOT / spec).exists():
            dead.append(target)
    return dead


def exe_file_version(path: Path) -> str:
    """Major.minor.build.revision from a PE's VS_FIXEDFILEINFO (Windows only)."""
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    class VS_FIXEDFILEINFO(ctypes.Structure):
        _fields_ = [(name, wintypes.DWORD) for name in (
            "dwSignature", "dwStrucVersion", "dwFileVersionMS", "dwFileVersionLS",
            "dwProductVersionMS", "dwProductVersionLS", "dwFileFlagsMask",
            "dwFileFlags", "dwFileOS", "dwFileType", "dwFileSubtype",
            "dwFileDateMS", "dwFileDateLS")]

    try:
        version = ctypes.windll.version
        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return ""
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version.VerQueryValueW(buffer, ctypes.c_wchar_p("\\"),
                                      ctypes.byref(pointer), ctypes.byref(length)):
            return ""
        info = ctypes.cast(pointer, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
    except (OSError, AttributeError, ValueError):
        return ""
    return "%d.%d.%d.%d" % (info.dwFileVersionMS >> 16, info.dwFileVersionMS & 0xFFFF,
                            info.dwFileVersionLS >> 16, info.dwFileVersionLS & 0xFFFF)


def is_junk(path: str) -> bool:
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    if lower.startswith(("dist/", "build/", ".build/")):
        return True
    if name in (".build-number", "_build_stamp.py"):      # per-build stamps
        return True
    if name == "context.md" or "__pycache__" in lower:
        return True
    if name.startswith("_") and name.endswith(".png"):   # _*.png: scratch shots
        return True
    return name.endswith((".spec", ".pyc", ".pyo", ".log", ".ini", ".tmp"))


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_environment(g: Gate) -> None:
    g.group("Environment")
    bits = 64 if sys.maxsize > 2 ** 32 else 32
    g.check(f"{bits}-bit interpreter", bits == 64,
            "GPU Observe ships x64 only - use py -3.13, not the 32-bit python on PATH",
            detail=f"{platform_python()} {sys.version.split()[0]}")
    g.check("git available", git("rev-parse", "--git-dir") is not None,
            "install Git - the hooks and the release flow need it")
    g.check("running from the repository root", (ROOT / "gpu_observe.py").exists(),
            f"expected gpu_observe.py in {ROOT}")


def platform_python() -> str:
    return Path(sys.executable).name


def check_files(g: Gate) -> None:
    g.group("Files the build and the release need")
    missing = [name for name in REQUIRED_FILES if not (ROOT / name).exists()]
    g.check(f"all {len(REQUIRED_FILES)} required files exist", not missing,
            "missing: " + ", ".join(missing))

    dlls = list((ROOT / "helper").glob("*.dll"))
    g.check("collector binaries are present",
            (ROOT / "helper/sensor-host.exe").exists() and len(dlls) >= 5,
            f"{len(dlls)} helper DLL(s) - run tools\\build-helper.bat")

    dead = dead_relative_links(read_text("README.md"))
    g.check("every relative README link resolves", not dead, ", ".join(dead))


def check_version(g: Gate, version: str) -> None:
    g.group("Version: one number, everywhere")
    if not g.check("APP_VERSION is major.minor", bool(re.fullmatch(r"\d+\.\d+", version)),
                   f"read {version!r} from gpu_observe.py - it should look like 1.1"):
        return

    info = read_text("version_info.txt")
    for key in ("FileVersion", "ProductVersion"):
        found = re.search(rf"'{key}',\s*'([^']+)'", info)
        wanted = f"{version}.0.0"      # the patch is stamped per build
        g.check(f"version_info.txt {key} is {wanted}",
                bool(found) and found.group(1) == wanted,
                f"is {found.group(1) if found else 'missing'}")

    body = changelog_section(read_text("CHANGELOG.md"), version)
    g.check(f"CHANGELOG has a [{version}] section with notes",
            body is not None and len(body) >= 40,
            "missing, or the section is empty - the release body comes from it")

    g.check(f"README shows v{version}", f"v{version}" in read_text("README.md"),
            "the version chip and install notes would be stale")

    iss = re.search(r'#define AppVersion\s+"([^"]+)"', read_text("install/gpu-observe.iss"))
    g.check("installer's default version matches",
            bool(iss) and iss.group(1) == version,
            f"is {iss.group(1) if iss else 'missing'}")

    fallbacks = re.findall(r"\$version\s*=\s*'([\d.]+)'",
                           read_text("install/install.ps1"))
    stale = [value for value in fallbacks if value != version]
    g.check("script installer has no stale version fallback", not stale,
            f"install.ps1 falls back to {', '.join(stale)}")

    done = subprocess.run([sys.executable, "tools/version.py"], cwd=ROOT,
                          capture_output=True, text=True)
    printed = done.stdout.strip()
    g.check("tools/version.py agrees", done.returncode == 0 and printed == version,
            f"printed {printed!r}, exit {done.returncode}")


def check_version_literals(g: Gate, version: str,
                           tracked: list[str] | None) -> None:
    """A file can no longer sit on an old release number unnoticed.

    This is the check that catches an old release number left in AGENTS.md, in
    ARCHITECTURE.md or in the Inno Setup header after a version bump.
    """
    g.group("No stale versions in the shipped files")
    files = scanned_text_files(tracked)
    offenders = version_literals(files, version)
    g.check(f"all {len(files)} shipped text files name {version}",
            not offenders,
            "; ".join(offenders[:6]) + (" …" if len(offenders) > 6 else ""))


def check_slug(g: Gate, slug: str) -> None:
    g.group("Repository slug (updater, installer, badges)")
    if not g.check("_build_info.py holds owner/name",
                   bool(re.fullmatch(r"[\w.-]+/[\w.-]+", slug)), f"read {slug!r}"):
        return
    owner = slug.split("/", 1)[0]
    g.ok("_build_info.py GITHUB_REPO", slug)

    g.check("the app's fallback slug matches", f'"{slug}"' in read_text("gpu_observe.py"),
            "the frozen-app fallback and _build_info.py disagree")

    iss_url = re.search(r'#define AppURL\s+"([^"]+)"', read_text("install/gpu-observe.iss"))
    g.check("installer AppURL points at the repository",
            bool(iss_url) and f"github.com/{slug}" in iss_url.group(1),
            f"is {iss_url.group(1) if iss_url else 'missing'}")

    ps_repo = re.search(r"\$Repo\s*=\s*'([^']+)'", read_text("install/install.ps1"))
    g.check("script installer -Repo default matches",
            bool(ps_repo) and ps_repo.group(1) == slug,
            f"is {ps_repo.group(1) if ps_repo else 'missing'}")

    readme = read_text("README.md")
    g.check("README release links use the repository",
            f"github.com/{slug}" in readme and f"release/{slug}" in readme,
            "badges or install links point somewhere else")

    wrong = stale_owner_urls({rel: read_text(rel) for rel in SLUG_FILES}, owner)
    g.check("no stale owner anywhere in the repo", not wrong, "; ".join(wrong[:5]))


def check_hygiene(g: Gate, tracked: list[str] | None) -> None:
    g.group("Repository hygiene")
    ignores = read_text(".gitignore")
    absent = [pat for pat in REQUIRED_IGNORES if pat not in ignores]
    g.check(".gitignore covers build output and runtime state", not absent,
            "missing: " + ", ".join(absent))

    if tracked is None:
        g.warn("git ls-files unavailable", "not a git checkout - skipping tracked-file checks")
        return

    junk = [path for path in tracked if is_junk(path)]
    g.check("no build output or runtime state is tracked", not junk,
            "tracked: " + ", ".join(junk[:6]))

    untracked = git("status", "--porcelain", "--untracked-files=all")
    if untracked:
        loose = [line[3:] for line in untracked.splitlines()
                 if line.startswith("??") and not is_junk(line[3:])]
        if loose:
            g.warn("untracked files are not in the commit",
                   ", ".join(loose[:5]) + (" ..." if len(loose) > 5 else ""))


def check_code(g: Gate) -> None:
    g.group("Code invariants")
    app = read_text("gpu_observe.py")
    g.check("no PyQt5 imports", "PyQt5" not in app and "PyQt5" not in read_text("requirements.txt"),
            "the UI is PyQt6 only")
    g.check("runtime dependency list is minimal",
            re.sub(r"#.*", "", read_text("requirements.txt")).strip().count("\n") <= 2,
            "requirements.txt should stay PyQt6 + psutil")
    labelled = [line.strip() for line in app.splitlines()
                if "LibreHardwareMonitor" in line and "setText" in line]
    g.check("the data source is never labelled 'LibreHardwareMonitor'", not labelled,
            "; ".join(labelled[:3]))
    for marker in ("event loop finished", "window closing", "sys.excepthook"):
        g.check(f"diagnostics keep '{marker}'", marker in app,
                "a silent stop must still leave a trace in gpu-observe.log")
    g.check("frozen builds refuse 32-bit", "def require_64bit" in app,
            "the x64 guard is missing")
    helper = read_text("helper/sensor_host.cs")
    g.check("GPU counters use PDH English paths",
            "PdhAddEnglishCounterW" in helper and "PerformanceCounterCategory" not in helper,
            "the collector must not go back to System.Diagnostics.PerformanceCounter")


def check_build_stamp(g: Gate) -> None:
    g.group("Build stamping (every build gets a number)")
    app_bat = read_text("tools/build-app.bat")
    g.check("build-app.bat reserves a build number", "--next-build" in app_bat,
            "call tools\\version.py --next-build")
    g.check("build-app.bat stamps the version resource",
            "--stamp" in app_bat and ".build\\version_info.txt" in app_bat,
            "PyInstaller must embed the stamped file, not the template")
    g.check("build-installer.bat passes the build number to Inno",
            "/DAppBuild" in read_text("tools/build-installer.bat"),
            "the Setup EXE would report a different build than the app")
    g.check("the installer script stamps VersionInfoVersion",
            "{#AppVersion}.{#AppBuild}" in read_text("install/gpu-observe.iss"),
            "VersionInfoVersion must use both defines")
    g.check("the app reports its build number",
            "from _build_stamp import" in read_text("gpu_observe.py"),
            "build_stamp() would fall back to the file time")

    one_shot = read_text("build.bat")
    g.check("build.bat refuses a dirty working tree",
            "GPU_OBSERVE_ALLOW_DIRTY" in one_shot and "diff --quiet" in one_shot,
            "a build must start from a commit - commit first, then build")
    g.check("build.bat resolves dependencies and builds everything",
            all(part in one_shot for part in
                ("build-helper.bat", "build-app.bat", "pip install")),
            "build.bat is the fresh-machine entry point: deps, helper, app, installer")
    g.check("every app build also builds the Setup EXE",
            "build-installer.bat" in read_text("tools/build-app.bat"),
            "tools\\build-app.bat must chain tools\\build-installer.bat")
    g.check("the installer script can install Inno Setup itself",
            "winget" in read_text("tools/build-installer.bat")
            or "jrsoftware.org" in read_text("tools/build-installer.bat"),
            "a fresh machine must not have to install Inno by hand")


def check_workflow(g: Gate) -> None:
    g.group("CI workflow")
    workflow = read_text(".github/workflows/build.yml")
    if not g.check("build.yml is readable", bool(workflow), "missing or empty"):
        return

    called = sorted({path for path in re.findall(r"tools[\\/][\w.-]+\.bat", workflow)
                     if not (ROOT / path.replace("\\", "/")).exists()})
    g.check("every build script the workflow calls exists", not called, ", ".join(called))
    g.check("the workflow runs this gate", "tools/preflight.py" in workflow,
            "add a `python tools/preflight.py --ci` step")
    g.check("the workflow keeps the tag/release-line guard",
            "Tag is a build of APP_VERSION" in workflow)
    g.check("tags still trigger the release", "refs/tags/v" in workflow)
    g.check("the release still attaches one versioned app EXE",
            "dist/GPU-Observe-*.exe" in workflow)
    g.check("the release still attaches install.ps1", "install/install.ps1" in workflow)


def check_git_state(g: Gate) -> None:
    g.group("Git state")
    dirty = git("status", "--porcelain", "--untracked-files=no")
    g.check("no uncommitted changes", dirty == "", (dirty or "").splitlines()[0] if dirty else "")

    branch = git("rev-parse", "--abbrev-ref", "HEAD") or "?"
    if branch in ("main", "master"):
        g.ok("on the release branch", branch)
    else:
        g.warn("not on main", f"{branch} - tags are cut from main")

    upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream:
        counts = git("rev-list", "--left-right", "--count", f"{upstream}...HEAD")
        if counts and len(counts.split()) == 2:
            behind, ahead = (int(value) for value in counts.split())
            g.check(f"in sync with {upstream} (not behind)", behind == 0,
                    f"{behind} commit(s) behind - pull before pushing",
                    detail=f"{ahead} to push" if ahead else "up to date")
            if ahead:
                g.warn(f"{ahead} commit(s) are local only",
                       "nothing is published until the user says push")
    else:
        g.warn("no upstream branch", "git push -u origin main")


def check_release(g: Gate, version: str) -> None:
    g.group("Release gate")
    dirty = git("status", "--porcelain")
    g.check("nothing uncommitted (including untracked)", dirty == "",
            (dirty or "").splitlines()[0] if dirty else "")

    headings = re.findall(r"^## \[([^\]]+)\]", read_text("CHANGELOG.md"), re.M)
    released = [name for name in headings if name.lower() != "unreleased"]
    g.check(f"{version} is the newest released section",
            bool(released) and released[0] == version,
            f"newest released section is {released[0] if released else 'none'}")

    head = git("rev-parse", "HEAD") or ""
    tags = (git("tag", "--list", f"v{version}.*") or "").split()
    if not tags:
        g.warn(f"no v{version}.<build> tag yet",
               f"git tag -a v{version}.<build> -m \"GPU Observe {version}.<build>\"")
        return
    newest = max(tags, key=version_tuple)
    sha = git("rev-parse", "--verify", f"{newest}^{{commit}}")
    g.check(f"newest tag {newest} points at HEAD", sha == head,
            f"tag is {(sha or '?')[:8]}, HEAD is {head[:8]} - tag the new commit")


def check_artifacts(g: Gate, version: str) -> None:
    g.group("Built artifacts")
    exe = ROOT / "dist" / "GPU-Observe.exe"
    installers = sorted((ROOT / "dist").glob(f"GPU-Observe-{version}.*-Setup.exe"),
                        key=lambda path: path.stat().st_mtime, reverse=True)
    setup = installers[0] if installers else ROOT / "dist" / f"GPU-Observe-{version}-Setup.exe"

    if not g.check("dist\\GPU-Observe.exe exists", exe.exists(),
                   "run tools\\build-app.bat"):
        return
    found = exe_file_version(exe)
    fields = found.split(".") if found else []
    g.check(f"EXE file version starts with {version}",
            ".".join(fields[:2]) == version,
            f"is {found or 'unreadable'} - rebuild")
    build = int(fields[2]) if len(fields) > 2 and fields[2].isdigit() else 0
    g.check("EXE carries a build number in the patch field", build > 0,
            f"file version is {found or 'unreadable'} - rebuild with tools\\build-app.bat")
    if build:
        g.check(f"EXE reports {version}.{build}",
                ".".join(fields[:3]) == f"{version}.{build}", f"is {found}")

    newest = max((ROOT / rel).stat().st_mtime for rel in BUILD_INPUTS
                 if (ROOT / rel).exists())
    g.check("EXE is newer than its inputs", exe.stat().st_mtime >= newest,
            "rebuild: the source changed after the EXE")

    if setup.exists():
        setup_version = exe_file_version(setup)
        g.check(f"Setup EXE is {version}.x",
                ".".join(setup_version.split(".")[:2]) == version,
                "rebuild the installer")
        g.check("Setup EXE build number matches the app", setup_version == found,
                f"is {setup_version or 'unreadable'} - rebuild the installer")
    else:
        g.warn("Setup EXE not built", "tools\\build-installer.bat (CI builds it for releases)")


def check_tests(g: Gate, skip: bool) -> None:
    g.group("Lint and tests")
    if skip:
        g.warn("pyflakes and pytest", "skipped with --no-tests")
        return
    commands = [
        ("pyflakes", [sys.executable, "-m", "pyflakes", "gpu_observe.py",
                      "tests", "tools/preflight.py", "tools/version.py"]),
        ("pytest", [sys.executable, "-m", "pytest", "tests", "-q"]),
    ]
    for label, command in commands:
        try:
            done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
        except OSError as exc:
            g.fail(label, f"could not run: {exc}")
            continue
        output = (done.stdout + done.stderr).strip().splitlines()
        tail = output[-1] if output else ""
        if done.returncode == 0:
            g.ok(label, tail)
        else:
            g.fail(label, tail)
            for line in output[-12:]:
                print(f"         {line}")


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that GPU Observe is ready to push or release.")
    parser.add_argument("--ci", action="store_true",
                        help="skip checks that only make sense on a developer machine")
    parser.add_argument("--release", action="store_true",
                        help="add the rules for creating a v* release tag")
    parser.add_argument("--artifacts", action="store_true",
                        help="verify dist\\*.exe against the current source")
    parser.add_argument("--no-tests", action="store_true",
                        help="skip pyflakes and pytest")
    args = parser.parse_args(argv)

    started = time.time()
    version = app_version()
    describe = git("describe", "--tags", "--always", "--dirty") or "no git"
    print(f"GPU Observe preflight  v{version or '?'}  ({describe})")

    gate = Gate()
    tracked = tracked_files()
    check_environment(gate)
    check_files(gate)
    check_version(gate, version)
    check_version_literals(gate, version, tracked)
    check_slug(gate, repo_slug())
    check_hygiene(gate, tracked)
    check_code(gate)
    check_build_stamp(gate)
    check_workflow(gate)
    if not args.ci:
        check_git_state(gate)
    if args.release:
        check_release(gate, version)
    if args.artifacts:
        check_artifacts(gate, version)
    check_tests(gate, args.no_tests)

    elapsed = time.time() - started
    print(f"\n{gate.passed} passed, {gate.warned} warning(s), "
          f"{gate.failed} failure(s) in {elapsed:.1f}s")
    if gate.failed:
        print("NOT READY - fix the failures above before pushing or tagging.")
        return 1
    print("READY - safe to tag and publish." if args.release else "READY - safe to push.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
