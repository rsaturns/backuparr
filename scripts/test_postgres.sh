#!/bin/bash
# Runs tests/test_postgres_server.py (#301) against real PostgreSQL 17, 18
# and 19, in the test image with the clients the Dockerfile installs (CI's
# postgres job; also by hand). The servers are throwaway containers on their
# own network (not internal: the test container installs its packages from
# PyPI), with a random superuser password, removed afterwards; their
# pg_hba.conf asks for MD5, so a login stored as MD5 is asked for it (and
# refused by Backuparr) while SCRAM logins still sign in with SCRAM.
# Usage: scripts/test_postgres.sh [pytest args]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TAG="bkp-pgtest-$$"
NET="$TAG-net"
PASSWORD="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
# The server images, pinned like the Dockerfile's base. Bumped by hand (see
# .github/dependabot.yml's "Not covered"): any patch release of each major
# version tests the same client.
declare -A IMAGES=(
    [17]="postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"
    [18]="postgres:18-alpine@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71"
    [19]="postgres:19-alpine@sha256:5486f5ec5895b1865a92723024e364ed90d09f3def5380251a0523df50608baa"
)

cleanup() {
    for major in "${!IMAGES[@]}"; do docker rm -fv "$TAG-$major" >/dev/null 2>&1 || true; done
    docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create "$NET" >/dev/null
SERVERS=""
for major in "${!IMAGES[@]}"; do
    docker run -d -q --name "$TAG-$major" --network "$NET" -e POSTGRES_PASSWORD="$PASSWORD" \
        -e POSTGRES_HOST_AUTH_METHOD=md5 "${IMAGES[$major]}" >/dev/null
    SERVERS="${SERVERS:+$SERVERS,}$major=$TAG-$major"
done
for major in "${!IMAGES[@]}"; do
    for _ in $(seq 120); do
        # Ready once it takes connections over the network, not just its socket.
        docker exec "$TAG-$major" pg_isready -q -h 127.0.0.1 -U postgres && break
        sleep 1
    done
    docker exec "$TAG-$major" pg_isready -q -h 127.0.0.1 -U postgres || { echo "PostgreSQL $major never started" >&2; exit 1; }
done

TEST_IN_IMAGE_DOCKER_ARGS="--network $NET -e BACKUPARR_TEST_POSTGRES=$SERVERS -e BACKUPARR_TEST_POSTGRES_PASSWORD" \
    BACKUPARR_TEST_POSTGRES_PASSWORD="$PASSWORD" \
    "$ROOT/scripts/test_in_image.sh" tests/test_postgres_server.py "$@"
