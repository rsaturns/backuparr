---
title: Bookshelf
parent: Apps
nav_order: 5
---

# Bookshelf

[Bookshelf](https://github.com/pennydreadful/bookshelf) is the revival of
Readarr. Backuparr asks Bookshelf to make a backup over its API, then
downloads the file from Bookshelf's web UI, signed in with Bookshelf's own
login. Restores go through the API.

## Setting it up

1. In Bookshelf, open **Settings > General > Security**. Set
   **Authentication** to **Forms** or **Basic**, and **Authentication
   Required** to **Enabled**.
2. On Bookshelf's card, enter its URL, for example `http://bookshelf:8787`.
   Its port is 8787, as in
   [Bookshelf's README](https://github.com/pennydreadful/bookshelf/blob/3ac41f7e3142/README.md#getting-started).
3. Enter its API key, from Bookshelf's **Settings > General > Security > API
   Key**.
4. Click **Test connection**. It says Bookshelf asks for a login, and shows
   **Username** and **Password** on the card.
5. Enter the username and password you sign in to Bookshelf with, then click
   **Test connection** again. It should say `signed in`. How Backuparr uses
   the login: [Enter the app's login](servarr.md#option-1-enter-the-apps-login).

Good to know:

- **Versions:** Bookshelf 0.4.19.39 or newer, tested on 0.4.19.39 and
  0.4.21.182. Test connection refuses older versions, and Readarr itself.
- **PostgreSQL:** Test connection shows the database's fields, and only the
  main database is backed up, not the log or cache database: see
  [PostgreSQL databases](../postgresql.md).
- **Both image types** are backed up the same way: `softcover` (Goodreads
  metadata) and `hardcover` (Hardcover metadata), as described in
  [Bookshelf's README](https://github.com/pennydreadful/bookshelf/blob/3ac41f7e3142/README.md#getting-started).
- **Ebooks and audiobooks:** Bookshelf needs an instance for each, as its
  [README](https://github.com/pennydreadful/bookshelf/blob/3ac41f7e3142/README.md)
  says. Add the second with **Add another Bookshelf**: see
  [More than one instance](../settings.md#more-than-one-instance).
- **Not filled in from Prowlarr:** Prowlarr can't tell Bookshelf from Readarr,
  so enter the URL and API key by hand.

## What's in a backup

Bookshelf's own backup, a `.zip`, as Bookshelf makes it:

| What | In the backup |
|---|---|
| `readarr.db`: the database, with your authors, books and everything you've set up in Bookshelf | Yes |
| `config.xml`: Bookshelf's startup settings, its API key included | Yes |
| The book files and any Calibre library | No: Backuparr backs up Bookshelf, not your library |
| Cover images | No: Bookshelf's backup leaves them out |
| The logs database | No |
| A database in PostgreSQL | Yes: Backuparr dumps it beside Bookshelf's own backup, as described in [PostgreSQL databases](../postgresql.md) |

It's always encrypted: it holds Bookshelf's API key, its login's password
hash, any Calibre login, and your indexers' and download clients' keys and
logins.

## Each backup run

Each run asks Bookshelf for a manual backup, waits up to 15 minutes for it,
and downloads the one backup that wasn't in Bookshelf's list before.
Bookshelf's own cleanup deletes old backups by age but skips manual ones, so
a run never pushes one of yours out. Backuparr deletes its copy once its own
backup is confirmed good: see
[The app's own copy](../backups.md#the-apps-own-copy).

Good to know:

- **A backup you start in Bookshelf** while Bookshelf is still making
  Backuparr's (usually a few seconds) is the same backup: Bookshelf makes one
  for both. It's deleted from Bookshelf with Backuparr's copy, and kept on
  Backuparr's destinations. One you start later in the run is separate, and
  stays in Bookshelf.
- **A backup Bookshelf was already making** when Backuparr asked is the one
  Backuparr uploads, and it stays in Bookshelf.
- **More than one new backup:** Backuparr can't tell which is its own, so the
  run fails, and uploads and deletes none of them. Delete the extras in
  Bookshelf, then run it again.
- **No new backup, or the backup failed in Bookshelf:** the run fails, and
  Bookshelf's log says why. Check the **Folder** under **Backups** in
  Bookshelf's **Settings > General** (shown with **Show Advanced**): Bookshelf
  has to be able to write to it.
- **Through a proxy:** it has to pass the `UserAgent` and `User-Agent`
  headers unchanged, as they tell Backuparr's backup apart. If it drops or
  changes them, each backup stays in Bookshelf and the run's log warns.

## Restoring

Backuparr uploads the backup, and Bookshelf restarts to apply it. In its
container, Bookshelf's own restart loops, so Backuparr doesn't ask for it:
the log says to restart Bookshelf's container, and Backuparr waits up to 15
minutes. Elsewhere, it asks Bookshelf to restart and waits up to 5 minutes.
It then checks that the API key on the card still works.

{: .warning }
The restore replaces Bookshelf's database and settings, its API key and login
included. Anything added since the backup is gone.

- **The same image type:** restore onto the type the backup came from,
  `softcover` or `hardcover`. Backuparr can't tell them apart.
- **On PostgreSQL,** the database is restored first, with Bookshelf stopped:
  see [Restoring](../postgresql.md#restoring).
- **The exact version:** the
  [version check](../restoring.md#the-version-check) needs the Bookshelf
  version the backup came from, so install that version first.
- **The API key:** the restored `config.xml` brings back the key the backup
  was made with. If that isn't the key on the card, Backuparr says so: put it
  on the card.
- **If Bookshelf doesn't restart** in time, Backuparr says so: restart
  Bookshelf, or its container, to finish the restore. It swaps in the
  backup's database only when it starts, so until then it runs as before. In
  a container, its backups fail until then.
- **In a container,** restart the container rather than using Bookshelf's own
  **Restart**, which starts a second copy that keeps failing (`address
  already in use`).

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. In Bookshelf, open **System > Backup** and choose **Restore Backup**.
3. Pick the file, then **Restore**.
4. Stop Bookshelf and start it again.

On PostgreSQL, the backup holds Bookshelf's own `.zip` and its database: see
[Restoring by hand](../postgresql.md#restoring-by-hand).

### Onto a new install

1. Install the Bookshelf version the backup came from, with the same image
   type, and set up its login.
2. On the Restore tab, tick **Restore to a different target** and enter the
   new install's API key, for this restore only. Leave the URL blank if the
   new install has the card's URL; otherwise enter its URL.
3. Restore. Bookshelf then has the backup's API key again, so the card keeps
   its key.

The backup also brings back the old install's port and URL base: if the new
install's differ, update the URL on the card afterwards. Backuparr says so when
the URL base changed.

At the card's URL, Backuparr then checks the card's key, and says if it no
longer works. At a different URL it doesn't, as the card's key only goes to
the card's own URL: the log says when that Bookshelf now has the backup's
key.
