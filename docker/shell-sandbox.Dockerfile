# The default image for a thread's shell container (issue #452): the tools the seeded bots need, and
# as little else as possible. Built and published as a multi-arch image (linux/amd64, linux/arm64) by
# `.github/workflows/shell-image.yml` to `ghcr.io/regnull/openbot-shell`; `make shell-image` builds
# and tags it locally under the same reference. The README's shell-sandbox section records the size.
#
# `python:3.14-slim-bookworm` and not the full `python:3.14-bookworm`, nor the backend image from
# #230 (about 1.9 GB, and built for the backend rather than for bots): a sandbox needs an
# interpreter and a few command-line tools, not a compiler toolchain, a build environment or the
# server's own dependencies. What is deliberately *not* installed is listed in the README.
#
# Nothing here is a secret, and nothing here should ever be: a credential is handed to a running
# container by the backend, never baked into an image (see `shell_container.py`).

FROM python:3.14-slim-bookworm

# bash (the sandbox runs `bash -lc`), setsid (util-linux) and `sleep`, which the container's
# readiness check requires; git, curl, patch and ripgrep, which are the tools a seeded bot's
# commands call; ca-certificates for the TLS those use; less because git pages through it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git less patch procps ripgrep util-linux \
 && rm -rf /var/lib/apt/lists/*

# `gh` from GitHub's own apt repository. Debian ships no up-to-date package, and the tarball release
# would need a version pinned by hand and re-pinned by hand; the repository carries both amd64 and
# arm64 packages for bookworm, which is what makes one Dockerfile enough for both architectures.
RUN set -eux; \
    curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
         -o /usr/share/keyrings/githubcli-archive-keyring.gpg; \
    chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
         > /etc/apt/sources.list.d/github-cli.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends gh; \
    rm -rf /var/lib/apt/lists/*
