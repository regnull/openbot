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

Only the ``major.minor`` version is compared, so any tag shape that ships the pinned
interpreter passes: a patch tag (``python:3.14.1-bookworm``), a slim variant
(``python:3.14-slim-bookworm`` / ``python:3.14-slim``), or the variants combined. A base on a
different minor (``3.13``) is still rejected — that is the drift this guard exists to catch.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent

DOCKERFILE = REPO_ROOT / "Dockerfile"
PIN_FILE = BACKEND_DIR / ".python-version"

# Matches the interpreter tag on a python base-image line, tolerating a patch suffix
# ("3.14.1"), one or more variant suffixes ("-bookworm", "-slim", "-slim-bookworm") and an
# optional build-stage alias ("AS builder"). Capture group 1 is the version as written; the
# tag shape is deliberately *not* pinned beyond that, so `python:3.14.1-slim-bookworm` is as
# acceptable as `python:3.14-bookworm`.
_BASE_RE = re.compile(
    r"^FROM\s+python:(\d+(?:\.\d+)*)(?:-[A-Za-z0-9.\-]+)*(?:\s+[Aa][Ss]\s+\S+)?\s*$",
    re.MULTILINE,
)


def _minor(version: str) -> str:
    """Return the ``major.minor`` part of a version string (``"3.14.1"`` -> ``"3.14"``)."""
    return ".".join(version.split(".")[:2])


def _dockerfile_base_minor(text: str) -> str:
    """Return the minor version of the Dockerfile's python base image.

    Accepts every tag shape that ships the pinned interpreter; only the `major.minor`
    component is returned, so callers compare minors rather than raw tags.
    """
    match = _BASE_RE.search(text)
    assert match, (
        "Dockerfile should have a 'FROM python:<version>[-<variant>]' base-image line"
    )
    return _minor(match.group(1))


def _pinned() -> str:
    pinned = PIN_FILE.read_text().strip()
    assert pinned, f"{PIN_FILE} is empty; uv would fall back to pyproject.toml's requires-python"
    return pinned


def test_dockerfile_base_matches_python_version_pin() -> None:
    pinned = _pinned()
    base = _dockerfile_base_minor(DOCKERFILE.read_text())
    assert base == _minor(pinned), (
        f"Dockerfile base is python:{base} but backend/.python-version pins {pinned!r}. "
        "The image cannot be built when they differ (UV_PYTHON_DOWNLOADS=never blocks the "
        "download), so bump the Dockerfile base to match the pin."
    )


@pytest.mark.parametrize(
    "tag",
    [
        "python:{m}-bookworm",  # the shape in the repo today
        "python:{m}.1-bookworm",  # patch tag
        "python:{m}-slim-bookworm",  # slim, on the distro variant
        "python:{m}-slim",  # slim, no distro suffix
        "python:{m}.1-slim-bookworm",  # patch + slim together
    ],
)
def test_variant_base_tags_match_the_pin(tag: str) -> None:
    """Every tag that ships the pinned interpreter must satisfy the guard."""
    pinned_minor = _minor(_pinned())
    text = f"FROM {tag.format(m=pinned_minor)}\n"
    assert _dockerfile_base_minor(text) == pinned_minor


def test_base_tag_may_carry_a_stage_alias() -> None:
    pinned_minor = _minor(_pinned())
    text = f"FROM python:{pinned_minor}-slim-bookworm AS builder\n"
    assert _dockerfile_base_minor(text) == pinned_minor


def test_adjacent_minor_base_is_still_caught() -> None:
    """The drift itself: a base one minor away from the pin must not compare equal."""
    pinned_minor = _minor(_pinned())
    stale = "3.13" if pinned_minor != "3.13" else "3.12"
    assert _dockerfile_base_minor(f"FROM python:{stale}-bookworm\n") != pinned_minor
    # A patch suffix must not let a stale minor through either.
    assert _dockerfile_base_minor(f"FROM python:{stale}.1-slim\n") != pinned_minor


def test_non_python_base_is_rejected() -> None:
    assert not _BASE_RE.search("FROM ubuntu:24.04\n")
