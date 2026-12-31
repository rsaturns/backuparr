---
title: Audiobookshelf
parent: Apps
nav_order: 2
---

# Audiobookshelf

Audiobookshelf 2.26.0 or newer is backed up over its API: Backuparr has
Audiobookshelf make its own backup, downloads it, then deletes that copy from
Audiobookshelf once its own backup is confirmed good
([The app's own copy](../backups.md#the-apps-own-copy)). No folder is mounted.

{: .warning }
The backup doesn't hold **your audiobooks, ebooks and podcasts**. They're
files in your library folders: back those up as well, as
[Audiobookshelf's guide](https://audiobookshelf.org/docs/documentation/server-management/backups/)
says.

## Setting it up

1. In Audiobookshelf, open **Settings** > **Users** and click **Add User**.
   Enter a username such as `backuparr` and a long password, set **Account
   Type** to **Admin** and click **Create** (**Submit** on 2.x)
   ([Audiobookshelf's guide](https://audiobookshelf.org/docs/documentation/server-management/user-management/#creating-a-new-user)).
   Its backups are for admins only, so there's no narrower access.
2. Open **Settings** > **API Keys** and click **Add API Key**. Enter a name,
   leave **Enable** on, pick that user under **Act on behalf of user** and
   click **Create** (**Submit** on 2.x). Copy the key, as it's shown once
   ([Audiobookshelf's guide](https://audiobookshelf.org/docs/documentation/server-management/api-keys/)).
3. On Backuparr's Audiobookshelf card, enter Audiobookshelf's own address (for
   example `http://audiobookshelf`, or `http://192.168.1.10:13378`) and the key,
   then click **Test connection**. It checks the version and that the key is
   an admin's, and changes nothing.

Good to know:

- **The key** can do everything its admin can. Delete it on the same page to
  stop Backuparr's access. With **Expires in** set, backups fail once it has
  expired.
- **Not a user's API token:** Audiobookshelf 2.x also has an older token for
  each user, which Audiobookshelf 3 no longer takes. Use an API key.
- **The address** works with or without `/audiobookshelf` at its end.
- **Behind a proxy:** use Audiobookshelf's own address if Backuparr can reach
  it, as a proxy's time or size limit can cut off a large backup or restore.
- **With `USE_X_ACCEL` set,** Audiobookshelf leaves its downloads to the proxy,
  so enter the proxy's address instead. Otherwise the run fails with
  "Audiobookshelf hands its downloads to a proxy (USE_X_ACCEL): use the
  proxy's URL."
- **Self-signed HTTPS** on a proxy: trust its certificate on the card
  ([Trusting a certificate](../settings.md#trusting-a-certificate)).
- **For a second Audiobookshelf,** use **Add another Audiobookshelf** on the
  card.

## What's in a backup

Backuparr's backup is Audiobookshelf's own backup file, a zip, unchanged:

| What | In the backup |
|---|---|
| Users, listening progress, bookmarks, playlists, collections and API keys | Yes |
| Libraries, item details and server settings | Yes |
| Cover and author images in `/metadata/items` and `/metadata/authors` | Yes |
| Covers and metadata saved in your library folders (**Store covers with item**, **Store metadata with item**) | No: they're files in your library folders |
| Audiobooks, ebooks and podcasts | No: they're files in your library folders |

Before upload, Backuparr reads every file in the zip back, runs SQLite's
quick check on the database and reads the version Audiobookshelf wrote in it.

It's always encrypted: the backup holds the secret that signs every login and
API key, the OpenID client secret and the users' password hashes, so anyone
who could read it could sign in as any user, root included.

**Maximum backup size** (**Settings** > **Backups**) stops a backup whose files
add up to more than it, 1 GB by default, counted before they're compressed.
The run then fails with "Audiobookshelf couldn't make a backup: see its log,
or raise Maximum backup size in Settings > Backups." Raise it, or set it to 0
for no limit. Audiobookshelf's log is under **Settings** > **Logs**.

## Audiobookshelf's own backups

Backuparr's backup shows with Audiobookshelf's own on **Settings** >
**Backups** until Backuparr deletes it.

- **Raise "Number of backups to keep" by one.** When Audiobookshelf holds more
  than that number, 2 by default, it deletes its oldest, whether you or its
  **Automatic backups** made it. Without the room, a Backuparr run pushes one of
  yours out, and the run's log names it.
- **After a failed run,** the copy Backuparr keeps counts too, until a backup
  works.
- **Pick another time for its schedule than Backuparr's.** Two backups started
  in the same minute can stop Audiobookshelf 2.x, and on 3.x one of them
  fails.
- **Run backups when nobody is listening.** Audiobookshelf can stop when it
  makes a backup while it's saving something else
  ([its issue #4572](https://github.com/advplyr/audiobookshelf/issues/4572)). A
  Docker restart policy such as `unless-stopped` starts it again.
- **Named by the minute:** a backup made in the same minute as one already
  there takes its place. Backuparr leaves that file in Audiobookshelf.

## Restoring

{: .important }
Restore onto the same installation method and operating system the backup came
from: Audiobookshelf can't move a backup between them without losing progress
and metadata ([Audiobookshelf's guide](https://audiobookshelf.org/docs/documentation/server-management/backups/)).
It also needs the exact version the backup came from
([The version check](../restoring.md#the-version-check)).

1. Close Audiobookshelf's web pages and apps, and make sure nobody is
   listening. A request that comes in while Audiobookshelf swaps its database
   can stop it partway.
2. On Backuparr's **Restore** tab, pick Audiobookshelf and the backup, tick the
   box and click **Restore**.

Audiobookshelf keeps running. Backuparr uploads the backup, Audiobookshelf
replaces its whole database and puts the cover and author images back, then
Backuparr checks the key on the card.

Good to know:

- **Only backups Backuparr recorded** when it made them are restored. For any
  other, see [By hand](#by-hand).
- **Anything added since** the backup is gone from the database. Your library
  files aren't touched.
- **The uploaded backup stays** on Audiobookshelf's **Backups** page. If another
  backup there has the same name or time, nothing is restored until you delete
  that one.
- **The card's key:** if it doesn't work after the restore, Backuparr says to
  restart Audiobookshelf. If it was made after the backup, it isn't in the
  restored data, and Backuparr says to make a new one.

### If the restore fails

| The error says | What it means |
|---|---|
| Nothing was restored, or its data wasn't changed | Audiobookshelf has the data it had before. |
| It may have its old data, the backup's or only part of it | Audiobookshelf stopped partway, or a proxy stopped waiting for it. Start it if it isn't running, check its log, then restore again while nobody uses it. |

### Onto a new install

A new install doesn't know the card's key, so make one there for the restore:

1. Install the backup's exact version, in the same way as the old one and
   with your library folders at the same paths. If the old one had
   `JWT_SECRET_KEY` set, set the same value.
2. Start it, create its first user, then make an admin user and an API key as
   in [Setting it up](#setting-it-up).
3. On the **Restore** tab, tick **Restore to a different target** and enter that
   key. Leave the URL blank if the new install is at the card's address. The
   key is used for this restore only, and the card keeps its own.
4. Restore, then restart Audiobookshelf. It loads the restored keys only when
   it starts, and still takes the new install's key until then.
5. Click **Test connection** on the card: its key works again.

### By hand

For a backup Backuparr won't restore, download it from **History** (it comes
decrypted) and change the end of its name from `.zip` to `.audiobookshelf`. On
the version that made it, open **Settings** > **Backups** in Audiobookshelf,
click **Upload Backup** and pick the file, then click **Restore** beside it
([Audiobookshelf's guide](https://audiobookshelf.org/docs/documentation/server-management/backups/#restoring-backups-for-23x-and-newer)).
