#!/usr/bin/env bash
# Builds (and optionally pushes) the default shell-sandbox image (#452): the image a per-thread
# container runs in when OPENBOT_SHELL_DOCKER is on and OPENBOT_SHELL_DOCKER_IMAGE is unset.
#
#   scripts/build-shell-image.sh                 # build for the host platform, load into docker
#   scripts/build-shell-image.sh --all-platforms  # build linux/amd64 + linux/arm64
#   scripts/build-shell-image.sh --push           # ...and push to $IMAGE (needs registry login)
#
# IMAGE defaults to the reference the backend ships as its default (ghcr.io/regnull/openbot-shell),
# and TAG to the repository's VERSION. Both architectures come from one Dockerfile: `gh` is installed
# from GitHub's own apt repository, whose source line is templated with `dpkg --print-architecture`,
# so the same file builds for amd64 and arm64.
#
# The published tag is what `DEFAULT_SHELL_DOCKER_IMAGE` in backend/openbot/config.py names. Keep the
# two in step: this script's default IMAGE and that constant must name the same repository, or the
# default sandbox fails to pull.
set -Eeuo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

IMAGE="${IMAGE:-ghcr.io/regnull/openbot-shell}"
TAG="${TAG:-$(cat VERSION 2>/dev/null || echo latest)}"
DOCKERFILE="docker/shell-sandbox.Dockerfile"
PLATFORMS="linux/amd64,linux/arm64"
ALL_PLATFORMS="" PUSH=""

die() { echo "build-shell-image: $*" >&2; exit 1; }
for arg in "$@"; do
  case "$arg" in
    --all-platforms) ALL_PLATFORMS=1 ;;
    --push) PUSH=1 ;;
    *) die "unknown argument: $arg (see the comment at the top of this script)" ;;
  esac
done
[[ -f "$DOCKERFILE" ]] || die "$DOCKERFILE is missing"

# `docker buildx` rather than `docker build`: a multi-platform build cannot be done with the classic
# builder, and a cross-platform one needs buildx even for a single target platform.
if command -v docker >/dev/null 2>&1 && docker buildx version >/dev/null 2>&1; then
  BUILDER=(docker buildx build)
else
  # A host with only the classic builder can still build for *itself*, which is enough to test a
  # Dockerfile change locally; it just cannot be asked for another architecture.
  [[ -z "$ALL_PLATFORMS" ]] || die "multi-platform builds need docker buildx"
  BUILDER=(docker build)
fi
command -v docker >/dev/null 2>&1 || die "docker is required"
[[ -z "$PUSH" || -n "$ALL_PLATFORMS" ]] || die "--push needs --all-platforms (a single-platform push would replace the multi-arch tag with one architecture)"

TARGETS=()
if [[ -n "$ALL_PLATFORMS" ]]; then
  TARGETS+=(--platform "$PLATFORMS")
  # A multi-platform result is a manifest that lives in a registry or the builder cache; docker cannot
  # load it into the local image store, so `--push` is the only way to keep it.
  [[ -n "$PUSH" ]] && TARGETS+=(--push) || TARGETS+=(--output type=cacheonly)
else
  TARGETS+=(--load)
fi

echo "build-shell-image: ${BUILDER[*]} ${TARGETS[*]} -t ${IMAGE}:${TAG} -t ${IMAGE}:latest -f $DOCKERFILE ."
"${BUILDER[@]}" "${TARGETS[@]}" -t "${IMAGE}:${TAG}" -t "${IMAGE}:latest" -f "$DOCKERFILE" .

if [[ -z "$PUSH" && -z "$ALL_PLATFORMS" ]]; then
  echo
  echo "built ${IMAGE}:${TAG} for the host platform. Its size:"
  docker images "${IMAGE}:${TAG}" --format '  {{.Repository}}:{{.Tag}}  {{.Size}}'
fi
