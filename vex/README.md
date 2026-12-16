# VEX: findings that don't affect Backuparr

[`backuparr.vex.json`](backuparr.vex.json) is an [OpenVEX](https://openvex.dev/)
document. It lists vulnerabilities that scanners report in Backuparr's image
but that don't affect Backuparr, each with the reason (`impact_statement`):

| Finding | In | Why it doesn't affect Backuparr |
|---|---|---|
| GO-2026-5932 | `golang.org/x/crypto/openpgp`, in rclone | Used by rclone backends Backuparr doesn't use |
| CVE-2026-97044 | `golang.org/x/net/idna`, in rclone | Reached only through `x/net/http2`'s client with its own connection pool, which rclone doesn't use |
| CVE-2026-97047 | `golang.org/x/net/http2`, in rclone | An HTTP/2 server's ReverseProxy; Backuparr runs rclone only as a client |

## Checking an image against it

[Trivy](https://trivy.dev/):

```sh
trivy image --vex vex/backuparr.vex.json rsaturns/backuparr:3.0.4
```

[Docker Scout](https://docs.docker.com/scout/) only accepts statements from
the authors you allow, and only hides `not_affected` findings when asked:

```sh
docker scout cves registry://rsaturns/backuparr:3.0.4 \
  --vex-location vex/ --vex-author '.*' --only-vex-affected
```

Add `--platform linux/arm64` for the arm64 image.

## Keeping it current

- Trivy matches the image by its repository (`pkg:oci/...`), so those
  statements cover every version until the package is updated.
- Docker Scout matches each platform's image digest
  (`pkg:docker/rsaturns/backuparr@sha256:...`). A new release needs its
  amd64 and arm64 digests added for the statements that still apply.
- When rclone, SQLite, musl or BusyBox is updated and a finding goes away, remove
  its statement and raise `version`.
