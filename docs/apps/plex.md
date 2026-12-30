---
title: Plex
parent: Apps
nav_order: 20
---

# Plex

## Setting it up

1. Mount Plex's data folder into Backuparr: `Library/Application
   Support/Plex Media Server` inside its `/config`, in both the official and
   linuxserver images.

   ```yaml
       volumes:
         - "/share/Container/plex/Library/Application Support/Plex Media Server:/mnt/plex:ro"   # drop :ro to restore from the web UI
   ```

2. On Plex's card, enter the URL (below).
3. Click **Get Plex token** and sign in on Plex's website. Your password never
   reaches Backuparr. It fills in the **server owner's** token, and the
   `plex.direct` address when the URL is empty or points at the same machine.
4. Set **Data folder** to `/mnt/plex`.

**The URL:** Plex usually runs with host networking, so use the host's
address, not `http://plex:32400`.

| Plex's **Secure connections** | URL |
|---|---|
| **Preferred** (the default) | `http://192.168.1.10:32400` works. |
| **Required** | The server's `https://192-168-1-10.<id>.plex.direct:32400` address: Plex's certificate isn't valid for the bare IP. |

Backuparr connects to `plex.direct` names without a DNS lookup, so routers
that block them don't matter.

**The token:** if the popup is blocked, use the **Open Plex sign-in** link.
You can also [find a token by
hand](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/).

## What's in a backup

| What | In the backup |
|---|---|
| **The library database**, Plex's own **Download Database** export: libraries, metadata, playlists, collections, and every user's watched state and ratings | Yes |
| **`Preferences.xml`**, read from Plex's data folder: the server's settings and its **identity**, which shared libraries are tied to | Yes |
| The `Metadata` folder: posters, artwork and other images, including the ones you uploaded | Only with **Include metadata** on the card |
| The `Media` folder: video preview thumbnails and chapter images, which are large and which Plex rebuilds | No |
| Images, caches, codecs and plugins | No: a library scan brings the images back |

`Preferences.xml` holds the server's plex.tv sign-in token, so the archive is
sensitive: leave **Encrypt backup** on (the default).

- **Why `Preferences.xml` matters:** restoring it brings a rebuilt server back
  as the *same* server. Without it, every shared user has to be invited
  again.
- **Include metadata** is off by default: most of it downloads again, and it
  can make each backup many times larger. Retention keeps that many copies.
  It's many small files, so the backup and its check take longer.

## Restoring

{: .important }
A restore needs Plex stopped (`docker stop plex`): Backuparr refuses while
it's running. The backup must come from the same Plex version - see
[The version check](../restoring.md#the-version-check).

A restore replaces the database and `Preferences.xml` (and the `Metadata`
folder's files, if the backup has them), then you start Plex.

**Rebuilding a server:**

1. Start the new Plex once (no need to sign in), then stop it.
2. Restore. It comes back as the original server with its shared users.
3. Keep the original token in Settings.

Never run the original and the restored server at the same time.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record),
follow Plex's guides to [restoring the
database](https://support.plex.tv/articles/202485658-restore-a-database-backed-up-via-scheduled-tasks/)
and [moving a server](https://support.plex.tv/articles/201370363-move-an-install-to-another-system/):

1. Put `com.plexapp.plugins.library.db` in `Plug-in Support/Databases`, and
   delete its `-wal` and `-shm` files.
2. Put `Preferences.xml` in the `Plex Media Server` folder, and the backup's
   `Metadata` folder there too if it has one.
