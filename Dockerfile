# Proton's own Drive CLI (#299), built from its unmodified source: only a
# build of our own names Backuparr in its requests, as Proton asks of every
# other app, and only Proton's carries the key that sends crash reports.
# Checked by the commit's hash, never by its tag: Proton has moved the tag
# (December 2026). PROTON_SDK_VERSION is the SDK version Proton's own build of
# that release reports. scripts/security_scan.py says when a newer one is out;
# scripts/proton_cli_check.py checks in CI that it still works with ours.
# This stage always runs on the builder's own architecture and compiles for the
# image's, with that architecture's Bun from the same pinned image.
FROM oven/bun:1.4.2-alpine@sha256:d888c0ae6c86d7866ff10c5aafdd9077b36aee6455b33dd270fb93c0dd5cef6f AS bun-runtime
FROM --platform=$BUILDPLATFORM oven/bun:1.4.2-alpine@sha256:d888c0ae6c86d7866ff10c5aafdd9077b36aee6455b33dd270fb93c0dd5cef6f AS proton-drive
ARG PROTON_CLI_VERSION=0.9.0
ARG PROTON_CLI_COMMIT=df581d96a1eae92afdf088e684f5244fab6da75d
ARG PROTON_SDK_VERSION=0.22.2
RUN apk add --no-cache git nodejs npm
WORKDIR /src
RUN git init -q . \
    && git fetch -q --depth 1 https://github.com/ProtonDriveApps/sdk.git "$PROTON_CLI_COMMIT" \
    && test "$(git rev-parse FETCH_HEAD)" = "$PROTON_CLI_COMMIT" \
    && git checkout -q FETCH_HEAD
# Every package as Proton's lockfiles pin it, with its hash; none runs a script.
RUN for d in client/js incubating/account/js cli; do \
        (cd "$d" && bun install --frozen-lockfile --ignore-scripts) || exit 1; done
COPY --from=bun-runtime /usr/local/bin/bun /bun-runtime
COPY VERSION /VERSION
ARG TARGETARCH
# Without the network: what goes in is what was checked above. Bun downloads
# another architecture's runtime unless it finds it in its cache.
# The version is one of the forms Proton takes: 3.5.0-stable, 3.5.0-beta.
RUN --network=none set -eu; \
    case "$TARGETARCH" in \
        amd64) target=bun-linux-x64-musl; runtime=$target ;; \
        arm64) target=bun-linux-arm64-musl; runtime=bun-linux-aarch64-musl ;; \
        *) echo "no Bun for $TARGETARCH"; exit 1 ;; \
    esac; \
    version="$(cat /VERSION)"; \
    case "$version" in *-*) channel=beta ;; *) channel=stable ;; esac; \
    (cd client/js && npm run build); \
    cd cli; \
    cache="$(bun pm cache)"; \
    install -D -m 755 /bun-runtime "${cache:?}/$runtime-v$(bun --version)"; \
    CLI_APP_VERSION_NAME=external-drive-backuparr CLI_VERSION="${version%%-*}-$channel" \
        JS_VERSION="$PROTON_SDK_VERSION" CLI_OUTPUT_DIR=/out bun run build "$target"

# Pinned by digest so every build uses the base image CI tested (and
# scripts/test_in_image.sh runs the tests in). Dependabot opens a PR when
# python:3.15-alpine moves, so Alpine and Python fixes arrive as tested PRs.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

# rclone's own build, not apk's, which lags upstream and carries known CVEs in
# its bundled Go dependencies. The SHA-256 of each zip is from that release's
# SHA256SUMS, once its signature is checked (by rclone's key,
# FBF737ECE9F8AB18604BD2AC93935E02FF3B54FA): the three change together.
ARG RCLONE_VERSION=1.76.1
ARG RCLONE_SHA256_AMD64=76e009a1d5d9325eeec3f9e0f6140c48f7b06a8cc66cec4d8ce8f1024ffa6c31
ARG RCLONE_SHA256_ARM64=3eef4b7ed3f71f9d8c37ab63939caafb35f61441819bb91c53b4ce5c1181c698
ARG TARGETARCH

# Alpine's security updates first: they ship between rebuilds of the python
# image (in November 2026 the pinned one still had zlib 1.3.2 and OpenSSL
# 3.5.9-r0, with fixes out in zlib 1.4 and 3.5.9-r1). scripts/test_in_image.sh
# installs the same updates, so the tests still run on what ships.
# su-exec (from the community repo, enabled in python:alpine) drops from root
# to the PUID/PGID entrypoint.sh resolves at startup.
# CI sets ALPINE_UPDATES to the date (checks.yml), so its cached copy of
# this step is rebuilt daily and gets new updates. It's empty elsewhere.
# The PostgreSQL clients (#301), one per supported server version: a dump and
# its restore always use the server's own major version
# (apps/postgres.py SUPPORTED_MAJORS). From Alpine, so they update with it.
# Versions with a security fix the pinned python image doesn't have yet: a
# mirror that lags then fails the build, instead of an image going out
# without the fix. Drop a line once the python image has it.
# sqlite-libs 3.54.1-r2: CVE-2026-154739, CVE-2026-154740.
# musl 1.2.6-r9: OVE-20261229-0001 and more fixes for CVE-2026-107891.
ARG ALPINE_UPDATES=
RUN apk upgrade --no-cache \
    && apk add --no-cache bash tzdata su-exec \
        postgresql17-client postgresql18-client postgresql19-client \
        "sqlite-libs>=3.54.1-r2" "musl>=1.2.6-r9" \
    && cd /tmp \
    && wget -q "https://downloads.rclone.org/v${RCLONE_VERSION}/rclone-v${RCLONE_VERSION}-linux-${TARGETARCH}.zip" \
    && case "$TARGETARCH" in amd64) sum="$RCLONE_SHA256_AMD64" ;; arm64) sum="$RCLONE_SHA256_ARM64" ;; *) sum=none ;; esac \
    && echo "$sum  rclone-v${RCLONE_VERSION}-linux-${TARGETARCH}.zip" | sha256sum -c \
    && python3 -m zipfile -e "rclone-v${RCLONE_VERSION}-linux-${TARGETARCH}.zip" . \
    && mv "rclone-v${RCLONE_VERSION}-linux-${TARGETARCH}/rclone" /usr/local/bin/rclone \
    && chmod +x /usr/local/bin/rclone \
    && cd / && rm -rf /tmp/*

WORKDIR /app
COPY requirements.txt /app/
# Every package is pinned with its hashes (#230), so a build installs what
# CI tested. pip isn't needed once they're in, and it carries its own
# vendored copies of urllib3, msgpack and setuptools that scanners flag.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
    && pip uninstall -y pip

COPY --from=proton-drive /out/proton-drive /usr/local/bin/proton-drive
COPY --from=proton-drive /src/LICENSE.md /usr/local/share/licenses/proton-drive/LICENSE.md

# The license travels with the image (/app/LICENSE).
COPY *.py entrypoint.sh VERSION LICENSE /app/
COPY apps /app/apps
COPY backups /app/backups
COPY core /app/core
COPY destinations /app/destinations
COPY webui /app/webui
# Compiled here: the web server runs as PUID, which can't write /app, so it
# would otherwise compile every module again on each start.
RUN chmod +x /app/entrypoint.sh \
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
