---
title: Destinations
nav_order: 5
---

# Destinations

Enable one or more on the **Settings** tab; every run uploads to all of them.
Each backup is [checked before it's uploaded](backups.md#the-check-before-upload).
Each card can keep backups for its own number of days - see
[Retention](backups.md#retention).

## Local Storage

No setup. Backups go to `/config/backuparr/backups`, on the same volume as
`config.json`. Set a custom path on the Local card to use another mounted
volume, such as a NAS share. Backuparr only ever deletes its own archives
there (`<app>/<app>_<date>_<time>.<ext>`), so the folder can hold other files.

A USB disk that spins down to save power is fine: before using it, Backuparr
reads a small `.backuparr-wake` file it keeps there and waits up to 60 seconds
for the disk to wake. The log shows "waiting for storage to be ready...", and
so do the Overview, History and Restore tabs, Test and Reset while they wait.
If it still fails, check `dmesg` on the host: a USB disk that resets or
disconnects as it wakes is a cable, power or enclosure problem.

## Google Drive

Set up from the Google Drive card, with no rclone config:

1. Click **Setup guide** and follow it: it creates a Google Cloud project, the
   Drive API, an OAuth client and an API key, and shows the redirect URI to
   register. **Publish the OAuth app** as it says - apps left in Testing lose
   their connection every 7 days.
2. Paste the Client ID, Client Secret and API key, then **Save settings**. The
   **Choose folder** picker needs the API key.
3. Click **Connect Google Drive** and approve. Backuparr only asks for
   `drive.file` (files it created or you picked). Google warns the app is
   unverified; click **Advanced**, then **Go to (your app name) (unsafe)**.
4. Click **Choose folder** to pick or create the backup folder.

**Behind a reverse proxy that serves HTTPS,** set `BACKUPARR_FORCE_HTTPS=true`
(see [Environment variables](environment-variables.md)) before you start, and
open Backuparr at the proxy's `https://` address. Without it, Backuparr only
sees the proxy's plain HTTP, so it sends Google an `http://` redirect URI that
doesn't match the `https://` one the guide shows. The proxy must also pass on
the browser's `Host` header (or `X-Forwarded-Host`) and `X-Forwarded-Proto`,
as most do.

Good to know:

- Publishing the app doesn't need Google's review, as `drive.file` isn't a
  sensitive scope.
- The API key only needs the Google Picker API, which **Choose folder**
  uses. Leave its **Application restrictions** at **None**: restricted to
  websites, the picker can fail with "The API developer key is invalid". The
  API restriction already limits what the key can do.
- **Error 400: redirect_uri_mismatch** means the redirect URI Backuparr sent
  isn't the one registered in Google Cloud. Google's **error details** link
  shows the one it sent. If it starts with `http://` while you open Backuparr
  at `https://`, set `BACKUPARR_FORCE_HTTPS=true` as above, recreate the
  container and click **Connect Google Drive** again. Nothing in Google Cloud
  needs to change.

## OneDrive

Uses rclone's built-in Microsoft app - no Azure registration. Personal
Microsoft accounts only, not work/school (Microsoft 365).

1. On any computer with a browser, [download rclone](https://rclone.org/downloads/)
   and run `rclone authorize onedrive`.
2. Sign in and approve access.
3. Paste the block rclone prints after "Paste the following into your remote
   machine --->" into the OneDrive card and click **Connect OneDrive**.

Backups go to an `Apps/Backuparr` folder.

## Dropbox

Uses rclone's built-in Dropbox app - no developer account.

1. On any computer with a browser, [download rclone](https://rclone.org/downloads/)
   and run `rclone authorize dropbox`.
2. Sign in and approve access.
3. Paste the block rclone prints after "Paste the following into your remote
   machine --->" into the Dropbox card and click **Connect Dropbox**.

Backups go to a `Backuparr` folder.

## FUTO Backups

[FUTO Backups](https://futo.cloud/backups) is a restic endpoint service. This
destination creates **one endpoint per app** through the standalone
container's API, so each app gets its own repository and can have its own
append-only setting and retention.

1. Connect the standalone container to a FUTO Backups account, open
   **Configure > API keys**, create a key and copy it (shown once). Keys
   start with `fbk_` and can't manage API keys or connect accounts; see
   [FUTO's API key docs](https://docs.futo.cloud/guides/api-keys).
2. Publish the restic endpoint port alongside the app port if Backuparr runs
   on the host. The app API is on 22676; endpoints listen on 22677:
   `-p 127.0.0.1:22676:22676 -p 22677:22677`. With a shared Docker network,
   Backuparr can reach 22677 directly and only 22676 needs to be reachable
   from it (or both through a proxy).
3. On Backuparr's **Settings > Destinations > FUTO Backups**, enter the API
   URL (e.g. `http://localhost:22676` or `http://futo-backups:22676` in
   Compose), the API key, and a restic repository password used for every
   app's repository. Optionally set a restic server URL for a reverse proxy
   or a different published port; blank uses the API host on port 22677 (or
   the port FUTO reports).
4. Set the append-only and retention defaults, then override either per app
   in the **Per-app settings** list. Save and run a backup; the first run
   creates one endpoint per app and initialises its repository, later runs
   reuse them. Endpoint secrets are returned once by FUTO and stored
   encrypted in `config.json`.

Notes:

- Append-only means a client can add snapshots but never delete or prune
  them. FUTO can't turn it off after creation; changing it needs a new
  repository. Backuparr's retention is skipped for an append-only app (it
  logs a warning) rather than failing the backup, so FUTO-side retention
  has to cover those apps.
- If you delete an endpoint in FUTO, the next backup creates a fresh endpoint
  and repository; old snapshots stay in your account but are no longer served
  through that endpoint.
- The repository password is shared by every app's repository. If you change
  it, existing repositories can't be reopened with the new password: make new
  endpoints/repositories and start a new backup history for those apps.
- The API key is stored encrypted like other destination credentials. The
  FUTO API speaks plain HTTP on 22676; use localhost/the container network,
  or a TLS reverse proxy, as FUTO recommends.
