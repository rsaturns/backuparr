#!/usr/bin/env bash
# Runs the test suite in the app's base image (the python:3.15-alpine
# FROM line, digest included), as an ordinary user, so the tests see the
# Python and musl the app ships with and no second Python version has to be
# kept in step with the Dockerfile. The rclone/restic builder stage is not
# the test base. CI and the release workflow both use it.
# Arguments go to pytest:
#   scripts/test_in_image.sh -n auto        # the whole suite, a worker per CPU
#   scripts/test_in_image.sh tests/test_schedule.py -x
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE="$(grep -m1 '^FROM python:3.15-alpine@' "$ROOT/Dockerfile" | sed 's/^FROM[[:space:]]*//')"
[ -n "$BASE" ] || { echo "test_in_image.sh: no python:3.15-alpine FROM line in the Dockerfile" >&2; exit 1; }
TAG="backuparr-tests:$$"
RESTIC_VERSION="$(sed -n 's/^[[:space:]]*ARG RESTIC_VERSION=\([^[:space:]]*\).*/\1/p' "$ROOT/Dockerfile" | head -n 1)"
[ -n "$RESTIC_VERSION" ] || RESTIC_VERSION="0.20.0"
case "$(uname -m)" in
    x86_64|amd64) RESTIC_ARCH="amd64" ;;
    aarch64|arm64) RESTIC_ARCH="arm64" ;;
    *) echo "test_in_image.sh: unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
trap 'docker rmi -f "$TAG" >/dev/null 2>&1 || true' EXIT

# Alpine's security updates, as the Dockerfile installs them; bash for the
# entrypoint tests; a user with the caller's uid, so tests that expect a
# permission error get one (root would bypass it). restic is installed here
# too: the FUTO adapter shells out to it, and this test image is the base
# image, not the full app image, so the Dockerfile's install step doesn't
# apply. Its version is read from Dockerfile, and the archive is
# checksum-verified against restic's own SHA256SUMS.
docker build -q -t "$TAG" \
    --build-arg BASE="$BASE" \
    --build-arg TEST_UID="$(id -u)" \
    --build-arg RESTIC_VERSION="$RESTIC_VERSION" \
    --build-arg TARGETARCH="$RESTIC_ARCH" \
    - >/dev/null <<'EOF'
ARG BASE
FROM ${BASE}
ARG TEST_UID
ARG RESTIC_VERSION
ARG TARGETARCH
RUN apk upgrade --no-cache && apk add --no-cache bash bzip2 \
    && cd /tmp \
    && wget -q "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_${TARGETARCH}.bz2" \
    && wget -q "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/SHA256SUMS" \
    && grep " restic_${RESTIC_VERSION}_linux_${TARGETARCH}.bz2$" SHA256SUMS > restic.sha256 \
    && sha256sum -c restic.sha256 \
    && bzip2 -dc "restic_${RESTIC_VERSION}_linux_${TARGETARCH}.bz2" > /usr/local/bin/restic \
    && chmod +x /usr/local/bin/restic \
    && restic version \
    && { grep -q "^[^:]*:[^:]*:${TEST_UID}:" /etc/passwd || adduser -D -u "${TEST_UID}" tester; }
USER ${TEST_UID}
EOF

# The checkout is mounted read-only: the tests write only to their own
# temporary folders.
docker run --rm -v "$ROOT":/src:ro -w /src -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 "$TAG" sh -euc '
    python -m venv /tmp/venv
    /tmp/venv/bin/pip install -q --disable-pip-version-check --require-hashes \
        -r requirements.txt -r requirements-dev.txt
    exec /tmp/venv/bin/python -m pytest -q -p no:cacheprovider "$@"
' sh "$@"
