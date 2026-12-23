---
title: Destinations
nav_order: 5
---

# Destinations

Enable one or more on the **Settings** tab; every run uploads to all of them.
Each backup is [checked before it's uploaded](backups.md#the-check-before-upload),
and each card can keep backups for its own number of days - see
[Retention](backups.md#retention).

| Destination | Setup | Where backups go |
|---|---|---|
| [Local Storage](#local-storage) | None | `/config/backuparr/backups`, or a path you set |
| [Google Drive](#google-drive) | Your own Google OAuth app, made with the card's **Setup guide** | The folder you choose |
| [OneDrive](#onedrive) | `rclone authorize onedrive` on any computer with a browser | `Apps/Backuparr` |
| [Dropbox](#dropbox) | `rclone authorize dropbox` on any computer with a browser | `Backuparr` |
| [Proton Drive](#proton-drive) | A sign-in on Proton's own page | `Backuparr` in **My files** |
| [Cloud Storage](#cloud-storage) | A bucket and an access key on an S3-compatible service | The bucket, under a path prefix (`Backuparr` if left blank) |

## Local Storage

No setup. Backups go to `/config/backuparr/backups`, on the same volume as
`config.json`. To use another mounted volume, such as a NAS share, set a
custom path on the Local card.

Backuparr only ever deletes its own archives there
(`<app>/<app>_<date>_<time>.<ext>`), so the folder can hold other files.

**A USB disk that spins down** to save power is fine:

- Before using it, Backuparr reads a small `.backuparr-wake` file it keeps
  there, and waits up to 60 seconds for the disk to wake.
- While it waits, the log shows "waiting for storage to be ready...", and so
  do the Overview, History and Restore tabs, Test and Reset.
- If it still fails, check `dmesg` on the host: a USB disk that resets or
  disconnects as it wakes is a cable, power or enclosure problem.

## Google Drive

Set up from the Google Drive card, with no rclone config:

1. Click **Setup guide** and follow it. It creates a Google Cloud project, the
   Drive API, an OAuth client and an API key, and shows the redirect URI to
   register.
2. **Publish the OAuth app**, as the guide says.
3. Paste the Client ID, Client Secret and API key, then **Save settings**.
4. Click **Connect Google Drive** and approve. Google warns the app is
   unverified: click **Advanced**, then **Go to (your app name) (unsafe)**.
5. Click **Choose folder** to pick or create the backup folder.

{: .warning }
An OAuth app left in Testing loses its connection every 7 days. Publishing it
doesn't need Google's review, as `drive.file` isn't a sensitive scope.

**Behind a reverse proxy that serves HTTPS,** set `BACKUPARR_FORCE_HTTPS=true`
(see [Environment variables](environment-variables.md)) before you start, and
open Backuparr at the proxy's `https://` address. The proxy must also pass on
the browser's `Host` header (or `X-Forwarded-Host`) and `X-Forwarded-Proto`,
as most do. Until Backuparr sees the page at the address in your browser, the
guide shows no redirect URI and says what to change.

Good to know:

- **Access:** Backuparr only asks for `drive.file`: files it created or you
  picked.
- **The API key** is for **Choose folder**, which needs it. It only needs the
  Google Picker API. Leave its **Application restrictions** at **None**:
  restricted to websites, the picker can fail with "The API developer key is
  invalid". The API restriction already limits what the key can do.
- **Error 400: redirect_uri_mismatch** means the redirect URI Backuparr sent
  isn't the one registered in Google Cloud. Google's **error details** link
  shows the one it sent. If it starts with `http://` while you open Backuparr
  at `https://`, set `BACKUPARR_FORCE_HTTPS=true` as above, recreate the
  container and click **Connect Google Drive** again. Nothing in Google Cloud
  needs to change.

## OneDrive

Uses rclone's built-in Microsoft app - no Azure registration.

{: .note }
Personal Microsoft accounts only, not work or school (Microsoft 365).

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

## Proton Drive

Uses [Proton's own command-line app](https://github.com/ProtonDriveApps/sdk/tree/main/cli),
which is part of Backuparr's image. You sign in on Proton's page, so Backuparr
never sees your password.

{: .note }
Backuparr is a third-party application not officially supported by Proton.

1. In **Settings**, turn on **Proton Drive** and click **Connect Proton Drive**.
2. Proton's sign-in page opens in a new window. If your browser blocks it,
   click **Open sign-in page**. You have 10 minutes, and the link also works on
   another device.
3. Sign in to Proton, with your 2FA code if you use one.
4. On **Confirm sign in**, click **Confirm**. Proton calls Backuparr **Proton
   Drive (third-party app)** and shows an IP address and a country. Only confirm
   right after you started the sign-in yourself.
5. Once Proton says you've signed in, close its window. Backuparr says
   **Connected** within a few seconds. Click **Test** to check that it can reach
   your files.

Backups go to a `Backuparr` folder in **My files**.

### What Backuparr can reach

Proton has no sign-in limited to one folder. The session Backuparr keeps
belongs to your whole Proton account, and holds a password that unlocks the
account's encryption keys. Someone with it could read your files and more.

- **It's encrypted** with your install's
  [encryption key](security.md#encryption-at-rest), in Backuparr's own folder.
- **It isn't in [Backuparr's own backup](security.md#backuparrs-own-backup).**
  After restoring Backuparr on a new server, connect Proton Drive again.
- **Your backups** are encrypted by Backuparr as on any other destination, and
  then by Proton.

### Disconnecting

**Disconnect** deletes the session from Backuparr, but only you can end it at
Proton. In your Proton account, open **Security and privacy > Session
management** and revoke **Proton Drive Generic Client**. If there's more than
one, Settings shows when Backuparr signed in.

### Good to know

- **Proton's terms:** automated access is allowed "provided that the resulting
  traffic remains indistinguishable from the standard client behavior of human
  users" ([section 2](https://proton.me/legal/terms)). Proton says its app is
  for scripting backups, but it can still limit or suspend an account.
- **Signing in again:** Proton ends a session that hasn't been used for
  [60 days](https://proton.me/support/log-out-all-other-sessions), or when you
  revoke it. Runs then fail for Proton Drive and say to connect again.
- **Deleted backups** go through Proton's trash and are then deleted from it,
  as files there still use your storage. Backuparr never empties the trash or
  deletes anything else in it. If another file there has the same name, the
  backup stays in the trash, the log says so, and the next delete tries again.
- **One transfer at a time:** while a large backup uploads, a download from
  History waits up to 30 seconds, then says that Proton Drive is busy.
- **History and the Overview** can show a list up to 10 minutes old. Uploads
  and deletes Backuparr makes itself show right away.
- **Large backups take a while:** Proton encrypts files on your server before
  sending them, so the speed also depends on its processor.
- **No bandwidth cap or free space:** `RCLONE_BWLIMIT` doesn't apply, and
  Proton's app can't say how much space is free.
- **Your server's clock** has to be right. When it's ahead, Proton refuses
  uploads with "Could not verify the nodeKey".

## Cloud Storage

Cloud Storage is any S3-compatible storage: AWS S3, Backblaze B2, Cloudflare
R2, Wasabi, MinIO or another S3-compatible service.

1. **Create a bucket and an access key pair** scoped to that bucket. The key
   needs permission to list the bucket, and to read, write and delete objects
   under the backup prefix. For an AWS policy example, see
   [rclone's S3 permissions guide](https://rclone.org/s3/#s3-permissions).
2. In **Settings**, turn on **Cloud Storage** and choose a **Storage
   provider**. For a service without a preset, choose **Other
   S3-compatible**.
3. Fill in the fields below.
4. Click **Test** to check that Backuparr can list the bucket prefix, then
   click **Save settings**.

| Field | What to enter |
|---|---|
| **Endpoint URL** and **Region** | Depend on the provider: see the next table. For **Other S3-compatible**, enter the service's S3 endpoint and signing region. |
| **Bucket name** | The bucket. Backuparr converts Backblaze B2 bucket names to lowercase for S3 requests. |
| **Path prefix** | A relative path such as `server1/backups`, or blank for `Backuparr`. You can also paste `/server1/backups/`: Backuparr removes the slashes and spaces around it. |
| **Access key ID** and **Secret access key** | The key pair from step 1. Once a key is saved, the secret shows as dots: leave it blank to keep the saved key, or enter a replacement. |

| Provider | Endpoint URL | Region |
|---|---|---|
| AWS S3 | Leave blank for the AWS regional endpoint, for example `https://s3.us-east-1.amazonaws.com` in `us-east-1`. | Bucket or signing region. Left blank, uses the region in an AWS endpoint if there is one, otherwise `us-east-1` |
| Backblaze B2 | Uses the regional endpoint, defaulting to `https://s3.us-west-004.backblazeb2.com` | Uses the region in the endpoint if available, otherwise `us-west-004` |
| Cloudflare R2 | Copy the S3 API endpoint from the Cloudflare dashboard. Use the matching endpoint for a bucket with a jurisdiction, for example `https://account-id.eu.r2.cloudflarestorage.com`. | Automatically uses `auto`, including for jurisdiction-specific endpoints |
| Wasabi | Uses the regional endpoint, defaulting to `https://s3.wasabisys.com` | Uses the region in the endpoint if available, otherwise `us-east-1` |
| MinIO | S3 API address, for example `http://minio:9000` on a shared Docker network | Server region (defaults to `us-east-1`) |
| Other S3-compatible | Your provider's S3 API address, for example `https://nyc3.digitaloceanspaces.com` for DigitalOcean Spaces | Signing region (defaults to `us-east-1`) |

{: .warning }
AWS buckets that use KMS encryption aren't supported: backups under 16 MB
fail. Change the bucket's [default encryption](https://docs.aws.amazon.com/AmazonS3/latest/userguide/default-bucket-encryption.html)
to SSE-S3, which AWS uses unless you choose another type.

Good to know:

- **Endpoints:** AWS S3 uses AWS settings for its own endpoints, and rclone's
  generic S3 mode for custom endpoints on other hosts. Enter the S3 API
  address with `https://`, or `http://` for a local service that uses plain
  HTTP (never for Amazon's own endpoints).
- **A changed endpoint** needs the access keys entered again.
- **Regions:** for Backblaze B2 or Wasabi buckets outside the default region,
  enter the bucket's region or regional S3 endpoint. Check the region and
  endpoint when using a custom or alias URL.
- **History and Restore** list the backups. The Overview shows the space
  Backuparr's backups use; free space is unknown for S3-compatible
  destinations. After a bucket or prefix change, select the old settings again
  to see its existing backups.
- **Versioned buckets:** retention removes current objects, but a versioned
  bucket can keep, and charge for, older versions after they disappear from
  History. For Backblaze B2, review its
  [lifecycle rules](https://www.backblaze.com/docs/cloud-storage-lifecycle-rules):
  for example, **Keep only the last version of the file** expires hidden
  versions.
- **Unfinished uploads:** files over 16 MB upload in parts. If an upload is
  cut short, unfinished parts can stay in the bucket and take up space. To
  remove them, add a rule to the bucket on
  [AWS S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpu-abort-incomplete-mpu-lifecycle-config.html)
  or [Backblaze B2](https://www.backblaze.com/docs/cloud-storage-lifecycle-rules)
  (unfinished large files). Cloudflare R2
  [removes them after seven days](https://developers.cloudflare.com/r2/buckets/object-lifecycles/)
  by default. For other providers, check their documentation.
