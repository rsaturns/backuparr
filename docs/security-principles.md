---
title: Security principles
nav_order: 2.5
---

# Security principles

## A backup is a copy of everything

A backup of an app is everything it takes to bring that app back: its
settings, its database, and the API keys, passwords and certificates it holds.
For a firewall, a password manager or a home automation server, that's some of
the most sensitive data you have.

A backup tool collects all of it in one place, and to do that it needs a key
or a login for every app. So the question to ask of a backup tool isn't only
"will my backups work?", but also "who else could read them, and what could
they do with what it holds?".

This page answers that for Backuparr: what it protects, how, and what it
leaves to you. The [threat model](threat-model.md) looks at it from an
attacker's side.

## The principles

- **Your data stays yours.** Backups go only to the destinations you enable:
  a folder you mount, or your own Google Drive, OneDrive, Dropbox, Proton
  Drive or S3-compatible bucket. There's no Backuparr account, cloud service or telemetry.
- **Encrypted before it leaves.** Backups are encrypted with a key only your
  install holds, so a destination stores files it can't read.
- **Secure by default.** The safe setting is the one you get without asking:
  a login, encryption on, HTTPS, private files. Turning something off is your
  choice, and the docs say what it costs.
- **Least privilege.** Where an app lets you limit what a key or login can
  do, the docs say the least its backup needs, and Backuparr asks for no more.
- **Nothing skipped to make it work.** A certificate that can't be checked is
  trusted by its fingerprint, never by turning the check off. A connection
  that isn't what Backuparr expects stops, and says why.
- **No secrets in what you see.** Logs, error messages and notifications are
  written to leave out API keys, passwords and tokens, and the app addresses
  that could carry them.
- **Written down.** The archive format, the risks Backuparr accepts and how to
  report a problem are all public.

## Your credentials

Backuparr needs each app's API key or login, a token for each connected
cloud account and, for Cloud Storage, an access key pair. They're kept like
this:

- **Encrypted in `config.json`** with your install's encryption key
  (`secrets.key`, made on first start). Set `BACKUPARR_SECRETS_KEY` to keep
  the key off the volume, so a copy of the volume alone can't read them. See
  [Encryption at rest](security.md#encryption-at-rest).
- **rclone's settings** (`rclone.conf`, the cloud tokens and Cloud Storage's
  keys) are encrypted with rclone's own config encryption.
- **Proton Drive's session** can open the whole Proton account, as Proton has
  no narrower sign-in. It's encrypted with your install's key, in a private
  folder of its own, and left out of Backuparr's own backup. See
  [What Backuparr can reach](destinations.md#what-backuparr-can-reach).
- **Files are private.** Backuparr drops from root to your `PUID` before it
  starts, and its files are readable by that user only.
- **The key is shown once.** After setup Backuparr shows your encryption key
  until you confirm you've saved it, and never again. It's never logged, and
  it isn't in Backuparr's own backup. See
  [Your encryption key](security.md#your-encryption-key).
- **Your admin password** is stored only as an Argon2id hash.
- **PostgreSQL logins** (see [PostgreSQL databases](postgresql.md)): the
  app's own database login is encrypted like the others, and reaches
  PostgreSQL's client through a private file deleted when the command ends,
  never its command line or environment. Restores use it too. A restore to
  a different target asks for that database's login, and never saves it.
  Mealie's card holds its database login only for restores, which check it
  in a transaction that's always rolled back.

## Your backups

- **AES-256-GCM.** Each backup is encrypted in chunks with a key of its own,
  derived from your encryption key and a random salt. A changed, cut or
  extended file fails to decrypt rather than restoring something else.
- **On by default for every app**, and always on - with no switch - for apps
  whose backups hold secrets that must never sit readable anywhere: Bookshelf,
  Seerr, Dispatcharr, Audiobookshelf, Navidrome, Jellystat, AdGuard Home, Pi-hole, Technitium DNS Server, Bitwarden, Vaultwarden, OPNsense, pfSense,
  UniFi, Home Assistant, GitLab, Mealie, Reactive Resume, Stirling-PDF,
  SilverBullet, LiteLLM, Portainer, Unraid, Synology DSM, QNAP QuTS hero, TrueNAS and Backuparr's own
  backup. For a [Custom folder](apps/custom-folder.md), Backuparr can't know what
  it holds: leave it on if that's secrets.
- **Checked before upload.** Each backup is checked to be whole before it's
  encrypted, and the encrypted file is checked to decrypt back to it before
  it's uploaded. See [The check before upload](backups.md#the-check-before-upload).
- **Openable without Backuparr.** The image's `decrypt` command opens a backup
  with your key, and the [format](security.md#the-format) is documented for
  anyone who wants their own tool. Your backups don't depend on Backuparr
  still running.
- **Downloads are decrypted** for you, with a warning: the file on your
  computer is then readable by anyone with access to it.
- **Retention only deletes what Backuparr made**: files in its own naming
  pattern, never the newest backup of an app. History lists, downloads and
  deletes only those files too.

## Talking to your apps

- **Least privilege.** Where an app has roles, its page in [Apps](apps/index.md)
  says the smallest one that backs it up: an OPNsense user with two
  privileges, an Immich API key with only the permissions its backup and
  restore use.
- **Pinned certificates.** Firewalls and other appliances often use a
  self-signed certificate. Test connection shows it, with its SHA-256
  fingerprint to compare with the app's own; **Trust** pins it. From then on
  only that certificate is accepted, checked before a byte of the request is
  sent. A different one stops backups until you trust it. See
  [Trusting a certificate](settings.md#trusting-a-certificate).
- **No redirects to another host** while a key or login is being sent.
- **PostgreSQL** gets SCRAM logins only. With TLS off (the default),
  Backuparr uses TLS if the server offers it, without checking its
  certificate; with TLS on, the certificate must be publicly trusted or the
  one you pinned. Backuparr connects only with the app's own login, so
  anything the app puts in its database runs with no more rights than the
  app's own, and its queries ignore the database's settings.
- **PostgreSQL restores** can run code from the dump, so they use only the
  app's own login.
- **Keys for one restore are never saved.** A key entered under Restore to a
  different target is used for that restore only. Technitium DNS Server
  always restores with an administrator's token made for it, never the
  card's, as a restore makes the user running it an administrator; Backuparr
  logs that token out afterwards, which deletes it.
- **Only backups Backuparr made itself are restored:** ones it recorded when it
  made them, still matching that checksum, and onto the app version recorded.
  See [Backups without a record](restoring.md#backups-without-a-record).
- **A backup is unpacked** with guards against paths that point outside its
  folder.
- **Restores never write through a link in an app's folder.** For the apps
  restored into a mounted folder, a symbolic link at a file or folder the
  restore writes stops the restore before anything is written, so the app
  can't send it to a file outside its folder, such as Backuparr's own.

## The web UI

- **A login by default**, with a lockout after repeated wrong passwords.
  Signing out ends the session on the server, so a copied cookie stops
  working, and changing the password signs out every other browser.
- **Limits before sign-in.** Only two password checks and two uploads of
  Backuparr's own backup run at once, so a burst of them can't use up a
  small server's memory or disk.
- **HTTPS on its own port** (8991), with a self-signed certificate Backuparr
  makes, or your own. **HTTPS only** closes plain HTTP. See
  [HTTPS](security.md#https).
- **Hardened pages.** A strict Content Security Policy with no inline
  scripts, no framing, and session cookies that scripts can't read.
  State-changing requests must be JSON, so another website can't make them.
  API answers are never cached.
- **Home Assistant's token** opens only two read-only status addresses, and
  Backuparr keeps only its hash. See [Home Assistant](home-assistant.md).

## What leaves your network

- Your backups, encrypted, to the cloud destinations you enable, and the
  sign-ins those destinations need.
- Your notifications, to the Notify URL you set: each app's name and, when it
  failed, why.
- If you click **Get Plex token**, the request for that token, to plex.tv
  (your Plex password goes only to Plex's website).
- From your browser, not the server: the footer's check for a new release
  (GitHub's API) and, when you pick a Google Drive folder, Google's picker.

Nothing else: no telemetry, no usage data, no account.

## What's left to you

Some protection only you can provide:

- **Save your encryption key** somewhere safe, like a password manager.
  Without it, encrypted backups can't be opened - by anyone, Backuparr
  included.
- **Don't expose Backuparr to the internet.** Keep it on your network, or put
  it behind a reverse proxy with its own login.
- **Protect where your backups land**, and the computers you download them to.
- **Keep it updated.** Fixes go into the newest release only.

A few trade-offs are deliberate, for a single trusted admin:

- the forgot-password reset works without a login
- `BACKUPARR_DISABLE_AUTH` trusts your proxy completely
- the key sits on the same volume unless you move it

[SECURITY.md](https://github.com/rsaturns/backuparr/blob/{{ site.gh_edit_branch }}/SECURITY.md)
lists each one and why.

## How the code is checked

| Check | When | A finding |
|---|---|---|
| The test suite (over 2,000 tests, in the same Alpine image the app ships in, with a linter) and a smoke test of the built image, on both amd64 and arm64 | Every change, before it's merged | Stops the merge |
| GitHub's CodeQL security analysis | Every change, before it's merged | One of high or critical severity stops the merge until it's fixed, or dismissed with the reason it can't be exploited |
| Dependency review | Every change | A package with a known vulnerability, or under an unexpected license, fails its review |
| A [Trivy](https://trivy.dev/) scan of the image, for known vulnerabilities in its system packages, its Python packages and rclone | Every change, again before each release, and every week after | A critical or high one with a fix out fails the build, so it's fixed before anything is merged or released. The weekly scan catches one found after a release. It can't look inside Proton's CLI, one compiled file: a weekly check says when Proton has a newer one. |

- **Open source** under the [AGPLv3](https://github.com/rsaturns/backuparr/blob/main/LICENSE):
  anyone can read what Backuparr does with their data.
- **Findings that don't affect Backuparr** - such as code in rclone that
  Backuparr never runs - are listed with the reason in a
  [VEX document](https://github.com/rsaturns/backuparr/blob/{{ site.gh_edit_branch }}/vex/README.md),
  which Trivy and Docker Scout can check an image against.
- **Dependencies** are pinned to exact versions with their hashes, and the
  base image to its digest, so each build installs what was tested.
- **Alpine's security updates** are installed as each image is built, so they
  don't wait for a new base image.
- **Dependabot** proposes updates weekly. A new version of a package waits a
  week first, so a hijacked release is usually caught before it gets in.
- **Releases are built from scratch**, with no build cache, and the job
  that holds the registry credentials runs only once the tests and the scan
  have passed.
- **Built with AI, reviewed by a human.** Backuparr was written with
  substantial help from Claude (Anthropic); every change is reviewed and
  tested by its maintainer.

## Checking an image

Each image from 3.0.0 on comes with signed build provenance:
proof that it was built by this repository's release workflow, from the
tagged code. With the [GitHub CLI](https://cli.github.com/):

```bash
gh attestation verify oci://ghcr.io/rsaturns/backuparr:<version> --owner rsaturns
```

`oci://docker.io/rsaturns/backuparr:<version>` works the same way. The image
also lists every package in it (an SBOM):

```bash
{% raw %}docker buildx imagetools inspect rsaturns/backuparr:<version> --format '{{ json .SBOM }}'{% endraw %}
```

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's
[private vulnerability reporting](https://github.com/rsaturns/backuparr/security/advisories/new)
instead, so a fix can be ready before the details are public. You get a
reply within 5 days; the fix ships before the advisory is published, and
you're credited unless you'd rather not be. No GitHub account? Use the
[security report form](https://backuparr.com/report/security/) on
backuparr.com: it reaches the maintainer privately too, and the reply comes
by email. See
[SECURITY.md](https://github.com/rsaturns/backuparr/blob/{{ site.gh_edit_branch }}/SECURITY.md).
