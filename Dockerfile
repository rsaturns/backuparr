# rclone and restic are built from upstream source in a builder stage with
# Go 1.27.5 and golang.org/x/net 0.64.0. The official release binaries
# (rclone 1.76.1, restic 0.20.0) still carry HIGH Go CVEs in x/net; building
# here updates that dependency while keeping the pinned upstream versions.
# apk's builds lag upstream, so this replaces the GitHub release downloads.
FROM golang:1.27.5 AS tools-build

ARG TARGETARCH
ARG CACHEBUST
ARG RCLONE_VERSION=1.76.1
ARG RESTIC_VERSION=0.20.0
ARG X_NET_VERSION=0.64.0
RUN apt-get update && apt-get install -y --no-install-recommends curl tar ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
        amd64) goarch=amd64 ;; \
        arm64) goarch=arm64 ;; \
        *) echo "unsupported architecture: ${TARGETARCH:-unset}" >&2; exit 1 ;; \
    esac; \
    export GOOS=linux GOARCH="${goarch}" CGO_ENABLED=0; \
    curl -fL -o restic.tar.gz "https://github.com/restic/restic/archive/refs/tags/v${RESTIC_VERSION}.tar.gz"; \
    tar xzf restic.tar.gz; \
    cd "restic-${RESTIC_VERSION}"; \
    go get "golang.org/x/net@v${X_NET_VERSION}"; \
    go build -trimpath -ldflags "-s -w" -o /out/restic ./cmd/restic; \
    cd /src; \
    curl -fL -o rclone.tar.gz "https://github.com/rclone/rclone/archive/refs/tags/v${RCLONE_VERSION}.tar.gz"; \
    tar xzf rclone.tar.gz; \
    cd "rclone-${RCLONE_VERSION}"; \
    go get "golang.org/x/net@v${X_NET_VERSION}"; \
    go build -trimpath -ldflags "-s -w -X github.com/rclone/rclone/fs.Version=${RCLONE_VERSION}" -o /out/rclone . \
        && echo "tools build: ${CACHEBUST:-none}"

# Pinned by digest so every build uses the base image CI tested (and
# scripts/test_in_image.sh runs the tests in). Dependabot opens a PR when
# python:3.15-alpine moves, so Alpine and Python fixes arrive as tested PRs.
FROM python:3.15-alpine@sha256:bbd1ee7fbacaa4773bb3043ab007801c98685f4b0098083e75e85b5a155e49cb

# Alpine's security updates first: they ship between rebuilds of the python
# image (in November 2026 the pinned one still had zlib 1.3.2 and OpenSSL
# 3.5.9-r0, with fixes out in zlib 1.4 and 3.5.9-r1). scripts/test_in_image.sh
# installs the same updates, so the tests still run on what ships.
# su-exec (from the community repo, enabled in python:alpine) drops from root
# to the PUID/PGID entrypoint.sh resolves at startup.
# CI sets ALPINE_UPDATES to the date and CACHEBUST to the run/attempt
# (checks.yml). The date alone can reuse a layer built earlier the same day,
# before Alpine shipped fixes; CACHEBUST changes every CI run and attempt so
# the tool and update layers are rebuilt and see the current repos. It's
# empty elsewhere.
ARG ALPINE_UPDATES=
ARG CACHEBUST=
ARG TARGETARCH
RUN apk upgrade --no-cache \
    && apk add --no-cache bash tzdata su-exec \
    && if [ "${TARGETARCH:-}" = "arm64" ]; then \
        # The aarch64 stable index still has BusyBox r9/SQLite r0 here,
        # while x86_64 has r13/r1. Pin the edge builds for the affected
        # packages on arm64; amd64 stays on stable.
        apk add --no-cache --repository https://dl-cdn.alpinelinux.org/alpine/edge/main \
            busybox=1.38.0-r13 busybox-binsh=1.38.0-r13 ssl_client=1.38.0-r13 sqlite-libs=3.55.0-r0; \
       fi \
    && echo "Alpine updates: ${ALPINE_UPDATES:-unset} (cache ${CACHEBUST:-none})"

# Built from upstream source with the current Go toolchain and x/net 0.64.0;
# see the tools-build stage above.
COPY --from=tools-build /out/rclone /usr/local/bin/rclone
COPY --from=tools-build /out/restic /usr/local/bin/restic
RUN chmod +x /usr/local/bin/rclone /usr/local/bin/restic \
    && rclone version \
    && restic version

WORKDIR /app
COPY requirements.txt /app/
# Every package is pinned with its hashes (#230), so a build installs what
# CI tested. pip isn't needed once they're in, and it carries its own
# vendored copies of urllib3, msgpack and setuptools that scanners flag.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
    && pip uninstall -y pip

# The license travels with the image (/app/LICENSE).
COPY *.py entrypoint.sh VERSION LICENSE /app/
COPY apps /app/apps
COPY webui /app/webui
# Compiled here: the web server runs as PUID, which can't write /app, so it
# would otherwise compile every module again on each start.
# A Windows checkout can hand this a CRLF file, which would make the
# shebang look for "bash\r"; strip it before the container starts.
RUN sed -i 's/\r$//' /app/entrypoint.sh \
    && chmod +x /app/entrypoint.sh \
    && python -m compileall -q /app

ENV RCLONE_CONFIG=/config/backuparr/rclone.conf \
    BACKUPARR_CONFIG=/config/backuparr/config.json \
    BACKUPARR_LOG_DIR=/var/log/backuparr \
    WEBUI_HOST=0.0.0.0 \
    WEBUI_PORT=8990 \
    WEBUI_HTTPS_PORT=8991 \
    PYTHONUNBUFFERED=1

EXPOSE 8990 8991

# Check the configured bind address, mapping wildcard listeners to loopback.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "/app/healthcheck.py"]

ENTRYPOINT ["/app/entrypoint.sh"]
