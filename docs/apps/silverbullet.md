---
title: SilverBullet
parent: Apps
nav_order: 30
---

# SilverBullet

## Setting it up

SilverBullet has no backup API, so Backuparr reads **SilverBullet's data
folder**: the folder SilverBullet runs on (`SB_FOLDER`). It is `/data` in
the official image.

1. Check SilverBullet's version: 3.0.0 or newer, and a release build.
2. Mount the data folder into Backuparr:

   ```yaml
       volumes:
         - /share/Container/silverbullet/data:/mnt/silverbullet:ro   # drop :ro to restore from the web UI
   ```

3. On SilverBullet's card, enter the URL: the address Backuparr reaches it
   on, for example `http://silverbullet:3000`.
4. Set **Data folder** to `/mnt/silverbullet`.
5. Click **Test connection**.

## What's in a backup

| What | In the backup |
|---|---|
| The whole data folder: every space's notes, each space's `.git`, and the server's `spaces.json`, `users.json` and `server.json` | Yes |
| Git keys, auth files and browser-session records (`git-keys/`, `git-drafts/`, `git-connections/`, `authentication.json`, `.silverbullet.browser-sessions.json`) | Yes |
| A `search/` folder inside a space's notes, and nested `*.tmp` files | Yes |
| Top-level `search/` (search indexes) | No: SilverBullet builds them again |
| Top-level `.chrome-data/` (the runtime's browser profiles) | No |
| `update-check.json` (update-check state) | No |
| Top-level `*.tmp` files (transient siblings while SilverBullet replaces a file) | No |
| Spaces outside the data folder, environment variables, search models | No |

Its backups are always encrypted with your
[encryption key](../security.md#your-encryption-key). They hold users'
password hashes, API tokens, SSO secrets and git keys.

## Restoring

{: .important }
A restore needs SilverBullet stopped: Backuparr refuses while it's running.
The backup must come from the same SilverBullet version
([The version check](../restoring.md#the-version-check)).

1. On Backuparr's **Restore** tab, pick SilverBullet and the backup while
   SilverBullet is still running, so its version can be checked.
2. Stop SilverBullet, tick the box and click **Restore**.
3. Start SilverBullet again to load the restored data.

The restore writes the backup's whole data folder back. Each space's `.git`
is replaced wholesale, so the restored repository is the backup's own. Files
that appeared after the backup are kept, except inside a space's `.git`.

Good to know:

- **`PUID` and `PGID`:** Backuparr can read the data folder for backups; for
  a restore it must be able to write there too. Run SilverBullet and
  Backuparr as the same user (their `PUID` and `PGID`), or otherwise give
  Backuparr access to SilverBullet's files.
- **Not covered:** search indexes or models, environment variables and
  spaces whose folder is outside the data folder.
- **Exclusion list only:** the backup copies the whole data folder less the
  four top-level exclusions, with no include list. Names a backup can't keep
  are logged and left out. Links inside the data folder aren't recreated on
  restore: their content is backed up where it really lives.
- **The manifest:** `backuparr-silverbullet.json` is in the zip but never
  restored. A file of that name already in the data folder makes the next
  backup's check refuse the duplicate.
- **Release builds only:** non-release builds are refused, and 3.0.0 is the
  minimum.
- **Conservative refusals:** a read-only file inside a live `.git`, and an
  absolute folder entry in `spaces.json` (SilverBullet never writes those),
  are refused before anything is written.
