"""Build-time constants.

CI overwrites this file before building so a released EXE always checks its own
repository for updates (forks included). Local builds keep the default below;
set GPU_OBSERVE_REPO to override at run time.
"""

GITHUB_REPO = "JustJoshinYaBud/GPU-Observe"
