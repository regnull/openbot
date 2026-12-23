"""Guards the Dockerfile's base image against drift from the pinned interpreter.

CI runs the backend on whatever ``backend/.python-version`` says: there is no
``actions/setup-python`` step and no ``python-version-file`` input, so ``uv sync`` picks the
interpreter from that file. No workflow *builds* the image, though, so a base image that
disagrees with the pin stays invisible until a user runs ``docker compose up --build``.

The disagreement is fatal rather than degraded: the Dockerfile sets
``UV_PYTHON_DOWNLOADS=never`` and only copies the interpreter the base image ships, so a
``python:3.13`` base cannot satisfy a 3.14 pin and the build dies with
``error: No interpreter found for Python 3.14 ... downloads are set to 'never'``.

This test is intentionally not marked ``docker``: the ``addopts`` marker filter would deselect
it, and the whole point is to catch the drift in the default (CI) run. It reads two text files
and needs no daemon.
"""
from __future__ import annotations

import re
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent

DOCKERFILE = REPO_ROOT / "Dockerfile"
PIN_FILE = BACKEND_DIR / ".python-version"

# e.g. "FROM python:3.14-bookworm" -> "3.14"
_BASE_RE = re.compile(r"^FROM python:([0-9.]+)-bookworm\s*$", re.MULTILINE)


def test_dockerfile_base_matches_python_version_pin() -> None:
    pinned = PIN_FILE.read_text().strip()
    assert pinned, f"{PIN_FILE} is empty; uv would fall back to pyproject.toml's requires-python"

    match = _BASE_RE.search(DOCKERFILE.read_text())
    assert match, "Dockerfile should start FROM python:<version>-bookworm"

    base = match.group(1)
    assert base == pinned, (
        f"Dockerfile base is python:{base} but backend/.python-version pins {pinned!r}. "
        "The image cannot be built when they differ (UV_PYTHON_DOWNLOADS=never blocks the "
        "download), so bump the Dockerfile base to match the pin."
    )
