#!/usr/bin/env bash
# Runs the test suite in the image the Dockerfile builds on (its last FROM
# line, digest included: those before it only build Proton's CLI), as an ordinary user, so the tests see the Python and
# musl the app ships with and no second Python version has to be kept in
# step with the Dockerfile. CI and the release workflow both use it.
# Arguments go to pytest:
#   scripts/test_in_image.sh -n auto        # the whole suite, a worker per CPU
#   scripts/test_in_image.sh tests/test_schedule.py -x
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE="$(sed -n 's/^FROM[[:space:]]\{1,\}\([^[:space:]]\{1,\}\).*/\1/p' "$ROOT/Dockerfile" | tail -n 1)"
[ -n "$BASE" ] || { echo "test_in_image.sh: no FROM line in the Dockerfile" >&2; exit 1; }
TAG="backuparr-tests:$$"
trap 'docker rmi -f "$TAG" >/dev/null 2>&1 || true' EXIT

# Alpine's security updates, as the Dockerfile installs them; bash for the
# entrypoint tests; the image's PostgreSQL clients (#301); git for the TrueNAS
# API check (tests/test_truenas_api.py, #293); a user with the
# caller's uid, so tests that expect a permission error get one (root would
# bypass it).
docker build -q -t "$TAG" --build-arg BASE="$BASE" --build-arg TEST_UID="$(id -u)" - >/dev/null <<'EOF'
ARG BASE
FROM ${BASE}
ARG TEST_UID
RUN apk upgrade --no-cache \
    && apk add --no-cache bash git postgresql17-client postgresql18-client postgresql19-client \
    && { grep -q "^[^:]*:[^:]*:${TEST_UID}:" /etc/passwd || adduser -D -u "${TEST_UID}" tester; }
USER ${TEST_UID}
EOF

# The image has no git, so tests/test_repo_layout.py gets git's list of the
# root's files from here (empty without git: it lists the checkout instead).
REPO_ROOT_FILES="$(git -C "$ROOT" ls-files 2>/dev/null | grep -v / || true)"
export REPO_ROOT_FILES

# The checkout is mounted read-only: the tests write only to their own
# temporary folders. TEST_IN_IMAGE_DOCKER_ARGS: more docker run arguments,
# split on spaces (scripts/test_postgres.sh's network and servers).
# shellcheck disable=SC2086
docker run --rm ${TEST_IN_IMAGE_DOCKER_ARGS:-} -v "$ROOT":/src:ro -w /src -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e REPO_ROOT_FILES "$TAG" sh -euc '
    python -m venv /tmp/venv
    /tmp/venv/bin/pip install -q --disable-pip-version-check --require-hashes \
        -r requirements.txt -r requirements-dev.txt
    exec /tmp/venv/bin/python -m pytest -q -p no:cacheprovider "$@"
' sh "$@"
