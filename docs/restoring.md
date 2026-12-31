---
title: Restoring
nav_order: 7
preload_screenshot: restore
---

# Restoring

## Restoring an app

1. Rebuilding a server? Re-create the app's container from your compose file
   first, and install the version the backup came from.
2. On the **Restore** tab, pick the source (a destination), the app and a
   backup file.
3. Backuparr checks the backup against the installed app
   ([below](#the-version-check)). Once it passes, confirm the restore.

The restore shows live progress and a log. No backup runs meanwhile: a
scheduled one that falls during a restore is skipped, and the log says so.

{% include screenshot.html name="restore" alt="Restore tab: Radarr and a backup picked, with the check saying the backup is from the installed Radarr version" %}

**Apps Backuparr can't restore itself** are listed too: Profilarr, OPNsense,
pfSense, UniFi, Unraid, Synology DSM, QNAP QuTS hero, Bitwarden, GitLab and
Reactive Resume. Picking one shows these in place of **Restore**:

- a **Download** button (decrypted, like History's)
- the app version the backup is from, when Backuparr recorded it
- the steps for restoring it by hand
- a link to its page here

**Portainer** and **TrueNAS** have both: Backuparr's **Restore**, and below it
a **Manual restore** heading with the same download and the app's own steps,
for any backup. See [Restoring Portainer](apps/portainer.md#restoring) and
[Restoring TrueNAS](apps/truenas.md#restoring).

**AdGuard Home** has both for a backup of its folders, restored while it's
stopped, and only **Restore** for a backup of its API settings, restored
while it runs. Each is only restored the way it was made: the Restore tab
refuses the other kind and says which **Backup method** to choose on its
card. See [Restoring AdGuard Home](apps/adguardhome.md#restoring).

### Restore to a different target

Tick **Restore to a different target** on the Restore tab to override the
app's URL, key and other fields for that restore only, without changing
Settings. Use it for a rebuilt or renamed instance, or for a trial restore on
a throwaway copy. Leave the URL blank to keep the app's own, such as for a new
install's key at the same address.

{: .important }
With a different URL, enter that app's key too. The saved key, login and
passwords only go to the app's own URL, and its
[Service Authentication](settings.md#service-authentication-headers) headers
aren't sent to a different scheme, host or port either. Nor are its folders,
as a restore writes into them: enter the other app's Data folder (Jellyfin's
Backups folder, Bazarr's backup folder) too. Dispatcharr's is optional: without
it, only its database is restored.

AdGuard Home's other install needs its login, and for a folder backup its
Config and Work folders.

For a [Custom folder](apps/custom-folder.md#restoring), enter another folder
mounted into Backuparr.

Technitium DNS Server always restores this way, as a restore makes its user an
administrator: enter an administrator's one-off token, made for the restore,
even for its own URL (leave the URL blank). The card's token never restores.
A cluster restore also needs **Confirm the cluster restore** ticked. See
[Restoring Technitium](apps/technitium.md#restoring).

For an app on PostgreSQL, a different URL also needs that app's database host,
port, name and login: the saved database and its login are never used. See
[PostgreSQL databases](postgresql.md#restoring), and for Mealie,
[Restoring on PostgreSQL](apps/mealie.md#restoring-on-postgresql).

## The version check

{: .important }
A backup is only restored onto the **exact** app version it came from, so a
restore never leaves an app half-migrated.

When you pick a backup, Backuparr looks up its record: a backup it has
[no record](#backups-without-a-record) of making isn't restored. It then asks
the running app for its version. If the versions differ, the restore is
refused, and the message names the version to install. Install it, restore,
then update the app as usual.

This is the same for every app but [Custom folder](apps/custom-folder.md). A few
have something of their own:

| Apps | How the check works for them |
|---|---|
| LazyLibrarian | It has no release numbers, so the message names the commit that its Docker image tag starts with. |
| Pi-hole | The version is its FTL version, shown at the bottom of Pi-hole's web page (for example `FTL v6.8`). |
| Portainer | Only onto a new install: the check asks it for its version without a sign-in. |
| AdGuard Home | A folder backup's check also refuses while AdGuard Home's DHCP server is on there. |
| Technitium DNS Server | Technitium leaves off a final `.0`: the message names the Docker tag. |
| Emby, Plex, Seerr, LazyLibrarian, Navidrome, SilverBullet, Vaultwarden, LiteLLM, and AdGuard Home's folder backups | They must be stopped to restore. Pick the backup while the app is still running, then stop it and restore within 6 hours, without restarting Backuparr meanwhile. |
| Custom folder | The one exception: Backuparr can't ask the app for its version, so install the one the backup came from yourself. |
| Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bookshelf and Bazarr on PostgreSQL | They're stopped too, while their database is restored. See [PostgreSQL databases](postgresql.md#restoring). |

Every restore also checks the file itself:

- **Checksum:** each download must match the checksum recorded when the backup
  was made, or nothing is restored.
- **Encryption:** an [encrypted backup](security.md#encrypted-backups) is
  decrypted after that check. One made with another encryption key asks for
  that key on the Restore tab: enter it and restore again.

## Backups without a record

Backuparr records each backup when it makes it, with the app's version and a
checksum ([The backup record](backups.md#the-backup-record)). Without that,
nothing shows that the file is the one Backuparr made, or that it suits the
installed version, so it isn't restored from the web UI. History still lists
it, downloads it and deletes it.

| The backup | Why it isn't restored |
|---|---|
| Made before Backuparr 2.5.0 | Backuparr didn't record backups yet |
| Made before a reset, or before Backuparr was rebuilt | Its record was lost with Backuparr's settings |
| Made by another Backuparr | Its record is in the other one |
| Recorded without the app's version | The app didn't give it during the backup, and the file doesn't hold it. That run's log says so |

### Getting the records back

Backuparr's own backup holds the records: follow
[Restoring Backuparr itself](#restoring-backuparr-itself), then restore the app
from the Restore tab as usual.

- **Before you move or rebuild Backuparr, run a full backup.** Its own backup
  is made at the end of each full run. A run of a single app doesn't make a new
  one, so that app's backup wouldn't be in it.
- **Backups made since then** keep their records when you restore it on the
  install that made them.

### Restoring by hand

1. Download the backup from **History**, which decrypts it. One made with
   another encryption key opens with the
   [`decrypt` command](security.md#decrypting-without-backuparr) and that key.
2. Install the app version the backup came from.
3. Restore it in the app: its page under [Apps](apps/index.md) has the steps.

{: .note }
[SABnzbd](apps/sabnzbd.md#restoring) and [Tdarr](apps/tdarr.md#restoring) have
no restore by hand: their backup is a list of settings Backuparr reads over
their API, which only Backuparr can write back.

## What each restore does

**Restored from the web UI:**

| App | What happens |
|---|---|
| Radarr, Sonarr, Lidarr, Whisparr and Prowlarr | The app restarts: Radarr, Lidarr, Prowlarr and Sonarr 5 twice, so they let go of the old database. Sonarr 4 and Whisparr in a container restart when you restart the container, which Backuparr waits up to 15 minutes for. On PostgreSQL, the database comes first, with the app's own database login from its card: see [PostgreSQL databases](postgresql.md#restoring). See the [Radarr, Sonarr, Lidarr, Whisparr and Prowlarr note](apps/servarr.md#restoring). |
| Bookshelf | Bookshelf restarts, in a container when you restart the container, then Backuparr checks the API key on the card. Restore onto the same image type. See the [Bookshelf note](apps/bookshelf.md#restoring). |
| Bazarr | Needs Bazarr's config/backup folder mounted into Backuparr. Enter it under **Bazarr backup folder** unless it's set in Settings. Bazarr restarts itself; Backuparr waits up to 5 minutes for it, then checks the API key in Settings. On PostgreSQL, the database comes first. See the [Bazarr note](apps/bazarr.md#restoring). |
| Tdarr | Wipes each database collection before refilling it; you're asked to confirm. |
| SABnzbd | Asks for each Usenet server's password. Leave any blank and set it in SABnzbd later. See the [SABnzbd note](apps/sabnzbd.md). |
| NZBGet | NZBGet reloads. See the [NZBGet note](apps/nzbget.md). |
| Tautulli | Tautulli restarts with the config, then imports the database, which Backuparr waits for; before 2.19.0, the config only. Before 2.19.2, it asks for Tautulli's own login, for that restore only. See the [Tautulli note](apps/tautulli.md#restoring). |
| Jellyfin | Jellyfin restarts. Read the [Jellyfin note](apps/jellyfin.md) before restoring onto a new install. |
| Immich | Immich restores in maintenance mode and restarts, also onto a new install. See the [Immich note](apps/immich.md). |
| Dispatcharr | Dispatcharr keeps running and makes a backup of its own first. With a Data folder, its files are written back afterwards. See the [Dispatcharr note](apps/dispatcharr.md#restoring). |
| Audiobookshelf | Audiobookshelf keeps running while its whole database is replaced, so nobody should use it meanwhile. The uploaded backup stays in its own backups. On a new install, restart it afterwards so it loads the restored keys. See the [Audiobookshelf note](apps/audiobookshelf.md#restoring). |
| Jellystat | Jellystat keeps running and adds the backup's data to its own, replacing what matches and removing nothing. A media server it doesn't have yet needs its API key entered again. On a new install, sign up with a username that isn't in the backup. See the [Jellystat note](apps/jellystat.md#restoring). |
| Mealie | Mealie keeps running and makes a backup of its own first, which stays if the restore fails. Everyone is signed out. On PostgreSQL, the database login on its card is checked first. See the [Mealie note](apps/mealie.md#restoring). |
| Stirling-PDF | Stirling-PDF keeps running and makes a backup of its own first, which stays with its own backups. Its whole database is replaced; restart it afterwards. See the [Stirling-PDF note](apps/stirling-pdf.md#restoring). |
| Portainer | Only onto a new install, within 5 minutes of its start, with the setup token from its log. A new install's certificate is trusted for that restore only. Portainer restarts itself with the restored data, then Backuparr checks the token on the card. See the [Portainer note](apps/portainer.md#restoring). |
| TrueNAS | Its whole configuration is replaced and the NAS reboots; Backuparr then checks the key on the card. The upload uses a one-time token, never the API key. A new install's certificate is trusted for that restore only. See the [TrueNAS note](apps/truenas.md#restoring). |
| AdGuard Home | A folder backup: stop AdGuard Home, restore, then start it; its users come from the backup, so the card's login must be one of them. An API backup: while it runs, the backup's settings replace its own and the lists, rules, rewrites, clients and static leases not in the backup are removed; users, TLS and DHCP being on don't change. See the [AdGuard Home note](apps/adguardhome.md#restoring). |
| Technitium DNS Server | With an administrator's one-off token, never the card's: Technitium replaces what the backup holds and restarts its web service; Backuparr waits up to 5 minutes, checks the card's token and logs the one-off token out, which deletes it. A cluster restore needs a tick. See the [Technitium note](apps/technitium.md#restoring). |
| Home Assistant | Home Assistant restarts, and a token made after the backup stops working. See the [Home Assistant note](apps/homeassistant.md). |
| Pi-hole | Pi-hole restarts, and the backup's passwords come back too. See the [Pi-hole note](apps/pihole.md). |
| Emby, Plex, Seerr, LazyLibrarian and Vaultwarden | Stop the app, restore, then start it again. Seerr and Vaultwarden on PostgreSQL: their database comes first, with the app's own database login from its card. See the [Emby](apps/emby.md), [Plex](apps/plex.md), [Seerr](apps/seerr.md), [LazyLibrarian](apps/lazylibrarian.md) and [Vaultwarden](apps/vaultwarden.md) notes. |
| LiteLLM | Stop LiteLLM, restore, then start it again with the salt key it had. Its whole database is replaced; its salt key and `config.yaml` stay in the backup, for you to put back. See the [LiteLLM note](apps/litellm.md#restoring). |
| Navidrome | Stop Navidrome, restore, put back its music and any plugin files kept outside its data folder, then start it. See the [Navidrome note](apps/navidrome.md#restoring). |
| SilverBullet | Stop SilverBullet, restore, then start it again. See the [SilverBullet note](apps/silverbullet.md#restoring). |
| Custom folder | Stop the app, turn on **The app is stopped**, restore, then start it. Files that aren't in the backup are left alone. See the [Custom folder note](apps/custom-folder.md#restoring). |

**A full disk:** a restore into the folder of Emby, Plex, Seerr on SQLite,
LazyLibrarian, Vaultwarden, Navidrome, SilverBullet or AdGuard Home, or a Custom
folder, is refused, with nothing written, when an ext4 or XFS disk hasn't room
for the files. ZFS and Btrfs can compress them, and a network share doesn't say, so it's tried there. One that
stops partway says so: restore again before you start the app.

**Restored by hand:** [Profilarr](apps/profilarr.md),
[OPNsense](apps/opnsense.md), [pfSense](apps/pfsense.md),
[UniFi](apps/unifi.md), [Bitwarden](apps/bitwarden.md),
[GitLab](apps/gitlab.md), [Reactive Resume](apps/reactive-resume.md),
[Unraid](apps/unraid.md), [Synology DSM](apps/synology.md) and
[QNAP QuTS hero](apps/qnap.md). The Restore tab gives the download and the steps, and each app's page here has
them too.

## Restoring Backuparr itself

Backuparr's own backup brings back its settings, destinations, cloud
connections and login. Only [Proton Drive](destinations.md#proton-drive) has to
be connected again. It's `backuparr/backuparr_<date>_<time>.enc` on each
destination, and you can also download it from History.

{: .important }
You need the [encryption key](security.md#your-encryption-key) you saved.

{% include screenshot.html name="setup-restore" width="360" height="400" alt="Setup screen of a new install: Restore Backuparr, with the backup file and the encryption key" %}

| Where | How |
|---|---|
| A new install | The setup screen asks "Do you wish to restore your Backuparr configuration?" Choose **Yes, restore**, pick the file and enter the key. Then sign in with your old username and password. This is only offered until an account exists. |
| A running install | Use **Restore Backuparr** at the bottom of the Settings tab. It needs the file, the key, the admin password and a confirmation. It replaces the settings and login, and signs everyone out. |

Good to know:

- **The restored key becomes this install's key.** If `BACKUPARR_SECRETS_KEY`
  is set to a different key, set it to the restored key (or remove it) and
  recreate the container. Until then, the restored passwords, API keys and
  cloud logins read as blank.
- **A backup from a newer Backuparr** isn't restored; update Backuparr first.
- **A backup from before 3.0** isn't restored either: restore it with
  Backuparr 2.5.7 (`rsaturns/backuparr:2.5.7`), then update.
- **A wrong key or a damaged file** is refused before anything changes.
- **A restore that stops partway,** as on a full disk, can be done again. A
  running install keeps its login until the end. On a new one, sign in with the
  backup's login and use **Restore Backuparr** in Settings.

Then restore your apps from the Restore tab as usual.
