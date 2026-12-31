# Changelog

All notable changes to this project are documented in this file. The
format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

- Back up and restore SilverBullet 3.0.0 or newer from its mounted data folder, with no login needed (#383). Each backup holds its whole data folder: every space's notes and `.git`, spaces.json, users.json, server.json, git keys and auth files, less top-level search/, .chrome-data/, update-check.json and *.tmp. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, with SilverBullet stopped and each space's `.git` replaced wholesale. See https://docs.backuparr.com/apps/silverbullet/

## [3.5.0-beta.2] - 2026-12-30

**Action needed if you update from 3.0.6 and one of these apps keeps its data in PostgreSQL:** after the update, backups of Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bazarr and Seerr fail until you add the database's login on the app's card in Settings, as Backuparr now backs up the database too. Until now they held only the app's settings, or Seerr's old SQLite database. Seerr and Vaultwarden also have a PostgreSQL switch to turn on: until then, Vaultwarden's backups only warn and still hold its old SQLite database. PostgreSQL 16 or older has to be upgraded first (#301). What to enter for each app: https://docs.backuparr.com/getting-started/updating/#updating-to-350

**Two more on the list before the new year:** LiteLLM, the forty-first app, and Custom folder, which backs up the folder of any other app you host. Below is what's new since 3.5.0-beta.1, whose notes have the rest of 3.5.0.

**Still a beta:** `latest` stays on 3.0.6 and nothing updates itself. To try it, or if you're on 3.5.0-beta.1, set the tag to `rsaturns/backuparr:3.5.0-beta.2`, and let me know how it goes. See https://docs.backuparr.com/getting-started/updating/

- Back up and restore LiteLLM 1.84.0 or newer, on PostgreSQL 17, 18 or 19 (#385). Each backup is a dump of its whole database, made with LiteLLM's own database login: models, credentials, virtual keys, users, teams, budgets, spend and request logs. It also holds LiteLLM's salt key and config.yaml when they're on its card, and each run checks that the database and the salt key are that LiteLLM's. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, with LiteLLM stopped. LiteLLM's own Compose file comes with PostgreSQL 16, which has to be upgraded first. See https://docs.backuparr.com/apps/litellm/
- Back up and restore any other app's folder with Custom folder, under Server (#338): mount the folder, name it, and list what to leave out. SQLite databases in it are copied safely while the app runs, and permissions, times and empty folders are kept. Database servers' folders, such as PostgreSQL's, are refused, as is Backuparr's own. Up to 11 folders. Its backups are encrypted unless you turn it off. A restore needs the app stopped, and as Backuparr can't ask the app for its version, use the one the backup came from. See https://docs.backuparr.com/apps/custom-folder/ Thanks to @PedroBuffon for the suggestion.
- Only backups Backuparr recorded when it made them are restored, for every app (#386). Before, 20 apps restored one without a record after a warning: from before 2.5.0, from another Backuparr, or from before a reset. Restoring Backuparr's own backup brings the records back. See https://docs.backuparr.com/restoring/#backups-without-a-record
- When an app doesn't give its version during a backup, Backuparr reads it from the backup itself. Without it, the run's log warns that the backup can't be restored from the web UI (#386).
- Radarr, Lidarr, Prowlarr and Sonarr 5: a restore restarts the app twice, with a backup in between that it deletes again. Before, the app could go on with the data from before the restore until it was stopped and started, mostly when it had just started, and lost what was saved meanwhile (#381).
- The image has Alpine's SQLite 3.54.1-r2 (3.0.6 and 3.5.0-beta.1 have 3.54.1-r1), with fixes for CVE-2026-154739 and CVE-2026-154740, which image scanners rate high, and its musl 1.2.6-r9, with a fix for OVE-20261229-0001 and more for CVE-2026-107891.

## [3.5.0-beta.1] - 2026-12-25

**"He's making a list, and checking it twice..."** 🎄 A backup is a list you check twice, so Backuparr couldn't let Christmas go by without one. 3.5.0 is the biggest release since 3.0 - a sleigh-load of new things to back up and new places to keep them.

**Thirteen more apps under the tree, forty in all:** Bookshelf, Dispatcharr, GitLab, Reactive Resume, Mealie, Stirling-PDF, Portainer, TrueNAS, AdGuard Home, Technitium DNS Server, Audiobookshelf, Navidrome and Jellystat.

**Two new places to keep your backups:** Proton Drive, where you sign in on Proton's own page so Backuparr never sees your password, and S3-compatible Cloud Storage - AWS S3, Backblaze B2, Cloudflare R2, Wasabi and MinIO.

**Databases wrapped up too:** back up and restore the PostgreSQL database of Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bookshelf, Bazarr, Seerr and Vaultwarden, each with the app's own database login.

**And a stocking full of polish:** restores that pick up where they left off, errors that never carry a key, and backups that keep going when a disk fills up - with dozens more fixes in the list below.

**Unwrapping it early:** this is a beta, so `latest` stays on 3.0.6 and nothing updates itself. Pull `rsaturns/backuparr:3.5.0-beta.1` only if you'd like to help test it, and let me know how it goes. See https://docs.backuparr.com/getting-started/updating/

- Back up to S3-compatible Cloud Storage, including AWS S3, Backblaze B2, Cloudflare R2, Wasabi, and MinIO (#268). Thanks to @sschadwick for the contribution (#295).
- Back up to Proton Drive (#299). You sign in on Proton's own page, so Backuparr never sees your password. See https://docs.backuparr.com/destinations/#proton-drive.
- The logo menu in the bottom-right corner of the web UI opens the report forms on https://backuparr.com, which need no GitHub account, and adds Report security issue, which stays private.
- An app's own copy of each backup Backuparr asks it to make (Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Profilarr, Bazarr, Immich, Jellyfin, LazyLibrarian and Home Assistant) is deleted only once Backuparr's own backup has passed its check and reached a destination. After a failed run, one copy stays in the app until a backup works (#304).
- A run cancelled between two uploads records the backup on the destinations it reached. Before, it had no record until Backuparr restarted, so a restore couldn't check its checksum and app version (#304).
- Radarr, Sonarr, Lidarr, Whisparr and Prowlarr: each run uploads the one backup the app made during it, and a backup the app was already making when Backuparr asked stays in the app. A run that finds no new backup, or more than one, fails, and the wait for the app's backup is up to 15 minutes instead of 5 (#302).
- Back up Bookshelf, the revival of Readarr, 0.4.19.39 or newer (#286). Its backups are always encrypted, and after a restore Backuparr checks that the API key in Settings still works. Readarr itself isn't supported. See https://docs.backuparr.com/apps/bookshelf/
- Restore to a different target: leave the URL blank to keep the app's own, such as for a new install's key.
- A key, password or header with a character that can't be sent, such as a line break or a curly quote, now gets a message that says so. Before, one saved in Settings could also make a restore that had worked look like it failed.
- Restoring Backuparr from its own backup brings its saved cloud connections back as settings only. A backup file altered to hide a command in them can no longer make it run.
- Back up and restore the PostgreSQL 17, 18 or 19 database of Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bookshelf, Bazarr, Seerr and Vaultwarden, beside the app's own backup, with the app's own database login on its card. Restores replace the database first, with the app stopped, using the same login, and only backups recorded with the app's version when they were made are restored (#301). See https://docs.backuparr.com/postgresql/
- Radarr, Sonarr, Lidarr, Whisparr, Prowlarr and Bazarr on PostgreSQL: backups fail until the database's login is added on the app's card, and on PostgreSQL 16 or older until PostgreSQL is upgraded. Until now they held only the app's settings, without its database (#301).
- Bazarr on PostgreSQL: a restore brings back its settings too. Before, Bazarr restored nothing from them while Backuparr said the restore had started (#301).
- Bazarr: a backup without Bazarr's database fails instead of being uploaded with its settings alone, as when Bazarr's own SQLite backup fails (#301).
- Bazarr: a restore waits for Bazarr to answer again, checks the API key in Settings, and deletes the copy it gave Bazarr (#301).
- Seerr on PostgreSQL: turn on Uses PostgreSQL on its card and add its database login, as Seerr doesn't say which database it uses. Restores replace its database first, then its settings, with Seerr stopped (#301).
- Seerr: a Seerr moved to PostgreSQL no longer gets backups of its old SQLite database, and a SQLite backup is no longer reported restored onto it while its data stays as it was. Both are refused until Uses PostgreSQL is turned on, as backups and the Restore tab now check the folder and database are the ones Seerr uses (#301).
- Seerr's backups are always encrypted, as they hold its API key, other services' keys, users' password hashes and signed-in sessions. Its Encrypt backup switch is gone (#301).
- Vaultwarden on PostgreSQL: turn on Vaultwarden uses PostgreSQL on its card and add its database login, as Vaultwarden doesn't say which database it uses. Each backup checks the database and data folder are the ones Vaultwarden uses now, and restores replace its database first, then its files, with Vaultwarden stopped (#301).
- Vaultwarden: Test connection and backups warn when nothing holds Vaultwarden's db.sqlite3 open while it runs, as after a move to PostgreSQL, whose backups copy the old SQLite database, and a restore is refused then: turn on Vaultwarden uses PostgreSQL (#301).
- Vaultwarden: a restore leaves config.json as it is when the backup's names another database or storage (database_url, or folders that can be S3) than Vaultwarden's own, on SQLite too (#301).
- Vaultwarden: a restore is refused while Vaultwarden gives no clear answer, such as a timeout, instead of taking it as stopped (#301).
- Restore to a different target: with another URL, enter that app's Data folder too (Jellyfin's Backups folder, Bazarr's backup folder), as the saved one only goes to the app's own URL (#301).
- Google Drive: the Setup guide gives the redirect URI Backuparr sends Google. When Backuparr sees the page at another address, as behind an HTTPS reverse proxy without BACKUPARR_FORCE_HTTPS=true, it gives none and says what to change. Before, it showed the browser's address, and Google refused the sign-in with redirect_uri_mismatch (#330).
- Sonarr 4, Whisparr and Bookshelf in a container: a restore asks you to restart the app's container and waits up to 15 minutes for it, instead of asking the app to restart itself, which started a second copy that kept failing to bind its port until the container was restarted. Until then, the app's backups fail. Radarr, Lidarr, Prowlarr and Sonarr 5 still restart themselves, now on PostgreSQL in Docker too (#325).
- Radarr, Sonarr, Lidarr, Whisparr and Prowlarr: a restore says when the backup brings back another API key than the one in Settings, which then needs that one (#325).
- Back up Dispatcharr 0.20.0 or newer over its API, with the key of an Admin-level user (#292). With its /data folder mounted as the Data folder, backups also hold its logos, uploaded and watched M3U and EPG files, plugins and scripts. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, after Dispatcharr makes a backup of its own. See https://docs.backuparr.com/apps/dispatcharr/
- Back up a self-hosted GitLab 15.2 or newer, installed with the Linux package or the Docker image (#269). GitLab makes its own backups from cron, and Backuparr copies the newest one and GitLab's configuration backup from its backups folder, mounted into Backuparr. Its backups are always encrypted, and they're restored by hand with GitLab's own restore. See https://docs.backuparr.com/apps/gitlab/
- Apps restored by hand: the Restore tab names the app version the backup is from, which the app's own restore needs installed (#269).
- Back up Reactive Resume 6.1.0 or newer, one account per card, over its API with a Read only key (#270). Each backup is the account's own Export everything zip: its resumes, cover letters, saved versions, job applications, Career data and uploaded files. Its backups are always encrypted, and resumes and letters are restored by importing their files in Reactive Resume. See https://docs.backuparr.com/apps/reactive-resume/
- Back up and restore Mealie 3.25.0 or newer over its API, with the API token of a dedicated admin account, on SQLite or PostgreSQL (#287). Each backup is Mealie's own backup file. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, after Mealie makes a backup of its own. On PostgreSQL, restores first check the database login on its card can do what Mealie's restore needs. See https://docs.backuparr.com/apps/mealie/
- Back up and restore Stirling-PDF 2.4.0 or newer over its API, with the API key of a dedicated admin account (#285). Each backup is Stirling-PDF's own backup of its database: users, teams, API keys, shares, signing requests and settings. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored: a restore replaces the whole database through Stirling-PDF's own import, after it makes a backup of its own, with long or unusual values written so its import check can read them (Stirling-PDF issue #8244). See https://docs.backuparr.com/apps/stirling-pdf/
- Back up and restore Portainer Community Edition 2.21.0 or newer over its API, with the access token of a dedicated admin account (#283). Each backup is Portainer's own backup file, made with its backup password when one is set on the card. Its backups are always encrypted. A restore goes onto a new Portainer, within 5 minutes of its start, with the setup token from its log and its new certificate trusted for that restore only, and only backups Backuparr recorded when it made them are restored. The Restore tab also gives Portainer's own steps under Manual restore. See https://docs.backuparr.com/apps/portainer/
- Back up and restore TrueNAS 25.10 or newer, Community Edition and Enterprise, over its API, with the API key of a dedicated account with the Full Admin role (#293). Each backup is TrueNAS's own configuration file with its secret seed and the accounts' SSH keys, not the data in its pools. Its backups are always encrypted, and its card takes only an https:// address, as TrueNAS revokes a key sent over plain HTTP. A restore uploads with a one-time token, TrueNAS reboots with the restored configuration, and only backups Backuparr recorded when it made them are restored. The Restore tab also gives TrueNAS's own steps under Manual restore. See https://docs.backuparr.com/apps/truenas/
- Back up and restore AdGuard Home, with an AdGuard Home login, one of two ways chosen on its card (#294): from its two mounted folders (0.107.29 or newer, run as Backuparr's user, without its DHCP server for now), restored with AdGuard Home stopped or by hand; or only the settings its API returns, for AdGuard Home on another machine (0.107.68 or newer), restored while it runs. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, the same way they were made. See https://docs.backuparr.com/apps/adguardhome/
- Back up and restore Technitium DNS Server 15.0 or newer over its API, with the API token of a dedicated user with only Settings: Delete (#288). Each backup is Technitium's own zip of its settings, zones, DHCP scopes, block lists, DNS apps and users, with its log files if you turn that on. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, with an administrator's token made for the restore and never saved. See https://docs.backuparr.com/apps/technitium/
- Back up and restore Audiobookshelf 2.26.0 or newer over its API, with the API key of a dedicated admin user (#284). Each backup is Audiobookshelf's own backup file: its users, listening progress, libraries, settings and cover images, not the audiobooks, ebooks and podcasts themselves. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored. After a restore onto a new install, restart Audiobookshelf so it loads the restored keys. See https://docs.backuparr.com/apps/audiobookshelf/
- Back up and restore Navidrome 0.44.0 or newer from its mounted data folder, with no login needed (#290). Each backup holds its database (users, playlists, play counts and ratings), uploaded images, plugins and the data they keep, and its navidrome.toml and resources folder, not your music. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored, with Navidrome stopped. See https://docs.backuparr.com/apps/navidrome/
- Back up and restore Jellystat 2.0.0 or newer over its API, with an API key with Full admin access (#291). Each backup is Jellystat's own backup file: its watch history, accounts, media servers, users and libraries, not the media servers' API keys or Jellystat's own. Its backups are always encrypted, and only backups Backuparr recorded when it made them are restored. A restore adds to the data Jellystat has and can't be undone. Jellystat 1 isn't supported, as it's no longer developed. See https://docs.backuparr.com/apps/jellystat/
- Error messages name an app's host and port instead of its whole URL, for Bitwarden, Emby, LazyLibrarian, NZBGet, Plex, Seerr and Vaultwarden.
- New contributors: @sschadwick made their first contribution in #295.
- The Overview: a failed app's card also says when its last good backup was, and the schedule reads "Daily at 3:00 AM" with the time to the next run, in your browser's time zone.
- History shows each app's newest 3 backups, with Show all for the rest and Find an app to search. Deleting has its own icon, apart from Download.
- Only a backup that isn't encrypted is marked, as Not encrypted. Before, every other one said Encrypted, which hid it.
- Run & Status lists each failure on its own line, counts the apps that succeeded, and says when the next run is.
- On phones and small windows, the logo menu is under the footer instead of over the page's buttons, and the Save bar in Settings takes one row. Dates leave out the seconds, and every page has a main heading for screen readers.
- Settings: Add another shows on an app only once it's switched on for backup.
- The schedule's time box in Settings follows the dark theme. Before, it stayed white.
- An app's URL that can't be read, such as an IPv6 address without its closing bracket, no longer stops the whole run: only that app fails, and Settings refuses such a URL.
- A run that can't start or go on, as with a full disk, sends its notification, with what was backed up before it stopped. Before, nobody was told.
- A run you cancel still names an upload that failed before that.
- Home Assistant's status isn't OK when the last run itself had a problem, such as a full disk or a destination that can't be used, and a new error in it says which.
- A backup that fails on a full disk shows on the Overview and in Home Assistant's status. Before, both kept the app's last result, as the new one couldn't be saved.
- Notifications list what failed first. One too long for Discord or Telegram, or over 4,096 bytes for ntfy and other webhooks, is cut to fit and says how many lines are missing. Before, Telegram refused it.
- A very large number of days for retention, such as 999999 to keep every backup, no longer stops each run.
- Signing in works with a full disk, so old backups can be deleted from History.
- Log out and changing the password say when signing out couldn't be saved, as on a read-only disk, and what to do. Before, Log out said nothing, and the password change said it had failed though the new one was in use.
- Restoring Backuparr on a running install replaces its login last, so a restore that stops partway can be done again with the same password.
- What a restore clears in an app's folder is deleted without following links there.
- Restoring Emby, Plex, Seerr, LazyLibrarian or Vaultwarden: a restore that an ext4 or XFS disk has no room for is refused before anything is written, and one that stops partway says to restore again before starting the app.
- A damaged database no longer stops a restore over it in Seerr, Vaultwarden, Plex and LazyLibrarian.
- Restoring LazyLibrarian: one that's too busy to answer is no longer taken for stopped.
- The Restore tab can be opened again once the app is stopped for the restore: it keeps the version check made while the app ran.
- Restores to Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Tautulli and Pi-hole read the backup from disk while it's sent, instead of holding it in memory whole.
- Tautulli: a redirect to another host is refused, as for the other apps. If yours redirects, enter its final address.
- Tautulli: a restore brings back the settings again, and the database too from Tautulli 2.19.0 on. For a Tautulli before 2.19.2 with a login, the Restore tab asks for it and never saves it, as only Tautulli's web UI can apply a config there. Until now, the config stayed waiting in Tautulli with a link that no longer works, and a restore with a large database could look failed though it had worked. See https://docs.backuparr.com/apps/tautulli/#restoring.
- History, the Restore tab and the Overview ignore an answer from a slow destination that comes after you've picked another. Before, History could show one destination's backups under another's name, and delete there.
- The Overview shows the newest backup as the latest when your destinations give times in different time zones.
- Settings: connecting or disconnecting Google Drive, OneDrive or Dropbox, or choosing Google Drive's folder, keeps what you typed and haven't saved yet.
- The login page's reset: Enter on Cancel cancels. Before, with the phrase typed, it reset Backuparr.
- Reset keeps rclone.conf encrypted for the cloud destinations you connect next. Before, it was encrypted again at the next restart.
- Reset works when the encryption key or the password for rclone.conf is in a file it can't delete, such as a Docker secret. Before, it stopped halfway.
- Reset names what it couldn't delete, such as backups in a read-only folder. Before, only the log did.
- Files that a restart cuts off during a backup or restore are deleted from the container's temporary folder at the next start.
- config.json and the encryption key are only made new when the file isn't there. Before, any error in reading them would do, such as a network share that drops out for a moment.
- Requests at the same moment on a first start make one encryption key. Before, each could make its own, and what one had encrypted was lost.
- LOG_LEVEL=DEBUG gives more detail on Backuparr's own work only, no longer on each request other libraries send.
- An upload of Backuparr's own backup that stops arriving is ended after a minute, so you can try again.
- One damaged backup no longer stops Backuparr from reading the versions of the others at startup.
- A disk too full to check a backup is reported as that. Before, Synology DSM's and Home Assistant's backups were said to be damaged.
- A BACKUPARR_SECRETS_KEY that isn't a key, or an rclone.conf that can't be read, is named in the web UI and the log. Before, it was an Internal Server Error.

## [3.0.6] - 2026-12-22

- Security: the forgot-password reset and first-run setup, which work without a login, now only answer at an address Backuparr knows: an IP address, a local name (`backuparr`, `tower.lan`) or a name listed in the new `BACKUPARR_ALLOWED_HOSTS`. Signing in and everything after it work at any address, as before. See https://docs.backuparr.com/security/#addresses-backuparr-knows Thanks to Adam Palmer (@adam-palmer1) of CWA Security, https://cwasec.com, for the report.
- Action needed with `BACKUPARR_DISABLE_AUTH`: the whole web UI and API now follow the same rule, so set `BACKUPARR_ALLOWED_HOSTS` to the domain name your proxy serves Backuparr at, or it answers 403. Home Assistant's status isn't affected.

## [3.0.5] - 2026-12-22

- The urllib3 package, which Backuparr uses to talk to your apps, is 2.8.1 (3.0.4 has 2.8.0), with fixes for CVE-2026-141412, CVE-2026-141413, CVE-2026-141414 and CVE-2026-141415. Its authors rate the first three high. The idna package is 3.22 (3.0.4 has 3.21).
- rclone is 1.76.1 (3.0.4 has 1.76.0), with its security fixes and Go 1.27.5. Go's fixes include CVE-2026-97048, CVE-2026-97049, CVE-2026-97050 and CVE-2026-97053, which image scanners rate high.
- The image is based on Alpine 3.25.1 (3.0.4 is on 3.25.0). Its SQLite has the fix for CVE-2026-119586, and its BusyBox the fixes for CVE-2025-60876, CVE-2026-38753, CVE-2026-38755 and CVE-2026-124747. Image scanners rate CVE-2026-119586 and CVE-2026-124747 high.
- With croniter 8.0.0 (3.0.4 has 7.0.0), some hand-typed schedules run at other times: `0 23-3/2 * * *` runs at 23:00, 01:00 and 03:00 instead of 23:00 and 02:00, `0 3 */2 * 0-6` every day instead of every other day, and `0 3 13 * 5#2` only when the 13th is the second Friday. A few forms, such as `5,5#3` for the weekday, are now refused, and no scheduled backups run until the schedule is fixed in Settings. Schedules made with the picker are unchanged.

## [3.0.4] - 2026-12-09

- The image has Alpine's SQLite 3.54.1 (3.0.3 has 3.53.4), with fixes for CVE-2026-119371, CVE-2026-119372, CVE-2026-119373, CVE-2026-119374, CVE-2026-119375, CVE-2026-119376, CVE-2026-119377, CVE-2026-119378, CVE-2026-119379 and CVE-2026-119591. Image scanners rate CVE-2026-119373, CVE-2026-119374 and CVE-2026-119379 high.
- The image has Python 3.15.3 (3.0.3 has 3.15.2), with its security fixes. One fixes unbounded memory growth in TLS connections, which a client of Backuparr's HTTPS port could cause.
- The image is based on Alpine 3.25 (3.0.3 is on 3.24), which updates BusyBox to 1.38, and musl, bash, libffi, xz and other packages to their latest builds.
- The cryptography package is 51.0.1 (3.0.3 has 50.0.2). Its own copy of OpenSSL is 4.1.1 instead of 4.0.3, which has the seven vulnerabilities 3.0.3 fixed in Alpine's OpenSSL. The idna package is 3.21 (3.0.3 has 3.20).

## [3.0.3] - 2026-12-01

- The image has Alpine's OpenSSL 3.5.10 (3.0.2 has 3.5.9), with fixes for CVE-2026-84785, CVE-2026-84786, CVE-2026-107493, CVE-2026-107494, CVE-2026-120666, CVE-2026-121482 and CVE-2026-124709. OpenSSL rates all seven low; image scanners rate CVE-2026-124709 high. Alpine's BusyBox and apk-tools are updated too.
- The bug report form's version example is now a real image tag (#305). Thanks to @kannan3520 for the contribution (#306).
- New contributors: @kannan3520 made their first contribution in #306.

## [3.0.2] - 2026-11-28

- New contributors: @avaldivieso-meraki made their first contribution in #273.

## [3.0.1] - 2026-11-24

- After a restart with a config.json Backuparr can't read, the web UI says what's wrong with the file instead of showing the encryption key again and asking for it to be saved (#262).
- Accessibility: screen readers name every switch and field in the web UI (each app's and destination's on/off switch, the schedule, History and Restore choices, SABnzbd's server passwords on restore), the account button's name starts with the name it shows, and all text in the light theme meets the WCAG AA contrast minimum - its grey, blue, red, green and amber text is a shade darker (#261).
- The documentation moved to https://docs.backuparr.com (old links redirect), and the project has a website: https://backuparr.com.

## [3.0.0] - 2026-11-23

**"You get a backup! And YOU get a backup! Everything you host gets a backup!"** 3.0.0 is the biggest Backuparr yet: it grows past the media apps to the rest of what you host.

**More of your stack:** your network, passwords, smart home, photos and servers join the party - Pi-hole, OPNsense, pfSense, UniFi, Vaultwarden, self-hosted Bitwarden, Home Assistant, Immich, Unraid, Synology DSM and QNAP QuTS hero.

**Locked down:** every backup is encrypted with your key before it's uploaded, the web UI gets HTTPS on port 8991 with a certificate Backuparr makes itself, and every image comes with signed build provenance.

**Friends with Home Assistant:** an integration with a sensor for every app that lights up when its backup fails.

**Tidier:** apps grouped by category, a ? on every card that opens its setup guide, an At a Glance line on the Overview, how much room your backups need, and History picks several backups at once.

**Updating from 2.5.x? Read this first:** 3.0 changes a lot - a new port, encrypted backups, everyone signs in once more - and `latest` moves to 3.0.0, so a container that follows it updates at its next pull. https://docs.backuparr.com/getting-started/updating/#updating-to-300

### Added

- How much room backups need: the Overview shows what each run uploads and, for each destination, the room its retention needs, what Backuparr's backups use there and its free space ("only ... free" when it won't fit), and a line under each retention field in Settings says how many backups of each app it keeps and their size, as you change it (#248). See https://docs.backuparr.com/backups/#how-much-room-backups-need
- Include metadata on the Jellyfin, Emby and Plex cards, off by default: backups also take the server's metadata - posters, artwork and people images, artwork set by hand, and Jellyfin's and Emby's saved metadata - so a restored server doesn't download it all again. Jellyfin's comes from its own backup's Metadata option (Jellyfin 10.11.7 and newer); Emby's metadata folder and Plex's Metadata folder are read from their mounted data folder (Plex's Media folder of preview thumbnails stays out). History and the Restore tab show which backups have it. Thanks to @zenmaster14 for the suggestion (#196). See https://docs.backuparr.com/apps/jellyfin/
- A ? on every app's card in Settings opens its page in the docs, at Setting it up: where the app's API key or login comes from, the least access Backuparr needs and any folder to mount. Every app's page now has that section, SABnzbd has a page of its own, and the Backuparr menu in the lower right links the docs. App icons can follow the theme: QNAP QuTS hero's switches to a light one in the dark theme (#199). See https://docs.backuparr.com/apps/
- QNAP QuTS hero (h5.2 and newer) backups of its system configuration file - its settings (general settings, users and groups, shared folder settings and privileges, network, the list of installed apps), not the data in its shared folders - with the Control Panel's own export, signed in as an administrator or an account with the System Management role. An account with 2-step verification gives a code once on Test connection, then QuTS hero remembers the sign-in. Always encrypted, restored by hand in the Control Panel with the Restore tab's download and steps; a self-signed certificate is trusted on the card (#169). See https://docs.backuparr.com/apps/qnap/
- Synology DSM backups (DSM 7 and 6.2) of DSM's own Configuration Backup - its settings (users, groups, shared folder settings and permissions, file services, network, Task Scheduler), not the data in its shared folders - over the Control Panel's Web API calls, signed in as an administrator. An account with 2-factor sign-in gives a code once on Test connection, then DSM trusts Backuparr as a device. Always encrypted, restored by hand in DSM with the Restore tab's download and steps; a self-signed certificate is trusted on the card (#168). See https://docs.backuparr.com/apps/synology/
- Self-hosted Bitwarden backups from a mounted folder, always encrypted: a standard install's bwdata folder with its newest nightly database backup (no logs or live database), or Bitwarden lite's newest own backup (lite 2026.10.1 and newer, any database); Test connection tells which from the folder, a self-signed certificate can be trusted on the card, and restores are by hand with the steps on the Restore tab (#194). See https://docs.backuparr.com/apps/bitwarden/
- A Security principles page in the docs: how Backuparr protects your backups and credentials, what leaves your network, and what's left to you (#163). See https://docs.backuparr.com/security-principles/
- Unraid backups of the boot device (USB flash drive or internal boot), with Unraid's own Boot Device Backup signed in as root: the zip Unraid makes, kept whole so the USB Flash Creator's Use custom restores it, with the license, password hashes, SSH and WireGuard keys that Unraid Connect's backup leaves out. Always encrypted, restored by hand with the Restore tab's download and steps; a self-signed certificate is trusted on the card (#152). See https://docs.backuparr.com/apps/unraid/
- UniFi backups, signed in as a local admin: on UniFi OS (consoles and UniFi OS Server) UniFi OS's own backup of everything (a Super Admin) or, as an option, UniFi Network's only (Network: Full Management); on the standalone UniFi Network Server its Network backup. A Network backup's History option keeps settings only or 7, 30, 90 or 365 days or all of the statistics. Always encrypted, restored by hand with the Restore tab's download and steps; a self-signed certificate is trusted on the card (#161). See https://docs.backuparr.com/apps/unifi/
- Home Assistant (2025.5 and newer) backups and restores over its own backup API, with an administrator's long-lived access token: the card has the options of Home Assistant's backup page (Settings, History, and on HA OS and Supervised Media, Share folder, Local apps folder and Apps), Backuparr deletes the copy it makes in Home Assistant (another backup location that can't be reached, such as Home Assistant Cloud, doesn't fail that; the log names it), and backups are always encrypted. A restore uploads the backup and Home Assistant restarts to finish it, also onto a new install that isn't set up yet; a self-signed certificate is trusted on the card (#155, #238). See https://docs.backuparr.com/apps/homeassistant/
- Immich (2.5.0 and newer) database backups and restores over its API: Backuparr runs Immich's database dump job, downloads the dump and deletes it in Immich; a restore runs in Immich's maintenance mode, also onto a new install that has no admin yet. The API key needs job.create, queue.read, maintenance, backup.download, backup.upload and backup.delete; photos and videos aren't in the backup (#154). See https://docs.backuparr.com/apps/immich/
- OPNsense (24.7 and newer) backups of config.xml over its API, with an API key whose user needs only Diagnostics: Configuration History and Lobby: Dashboard (for the firmware version recorded with each backup); always encrypted, restored by hand with the Restore tab's download and steps (#153). See https://docs.backuparr.com/apps/opnsense/
- pfSense (CE and Plus) backups of config.xml from its web UI's Backup & Restore page, signed in the way Netgate documents for scripted backups, as a user with WebCfg - Diagnostics: Backup & Restore and WebCfg - System: Login / Logout / Dashboard (for the version); always encrypted, restored by hand with the Restore tab's download and steps (#153). See https://docs.backuparr.com/apps/pfsense/
- A self-signed HTTPS certificate can be trusted on an app's card (OPNsense, pfSense, UniFi, Home Assistant, Unraid, Bitwarden, Synology DSM and QNAP QuTS hero): Test connection shows its fingerprint, name and expiry, Trust pins it, and a changed certificate stops backups until it's trusted again, with a link to the card from the Overview and Run & Status (#153).
- Vaultwarden backups and restores from its mounted data folder: the database (SQLite), RSA key, admin page settings, attachments and Send files, always encrypted; restores run while Vaultwarden is stopped (#150). See https://docs.backuparr.com/apps/vaultwarden/
- HTTPS on port 8991 next to HTTP on 8990, with a self-signed certificate Backuparr makes and renews itself (825 days, accepted by Apple devices), or your own with BACKUPARR_TLS_CERT and BACKUPARR_TLS_KEY. The Backuparr card shows its fingerprint, and HTTPS only (or BACKUPARR_HTTPS_ONLY) closes plain HTTP. Add "8991:8991" to your ports (#177). See https://docs.backuparr.com/security/#https
- The Backuparr integration for Home Assistant (https://github.com/rsaturns/ha-backuparr): a problem sensor for every app's backups and a failed count, set up from Home Assistant's UI, trusting Backuparr's HTTPS certificate by its fingerprint; the ? beside Enable Home Assistant integration links it (#171).
- Home Assistant can read every backup's status: Enable Home Assistant integration on the Backuparr card gives a token for the read-only /api/ha/status (and /api/ha/status/<app>), which opens nothing else (#170). See https://docs.backuparr.com/home-assistant/
- The Overview sums up every app's latest backup in one line under At a Glance: "All 17 backups succeeded", or how many succeeded with a line per failure that jumps to its card; apps not backed up yet are counted apart, and it says "Backing up..." during a run (#167).
- Pi-hole (v6 and newer) backups and restores over its API with Teleporter, using an app password; Test connection checks that Pi-hole lets app passwords use Teleporter (webserver.api.app_sudo) and says where to turn it on. Its backups are always encrypted, and a second Pi-hole can be added as an instance (#149).
- Downloading or deleting several backups on History shows its progress: "Preparing 3 of 5..." while the zip is built, then the download starts, and "Deleting 3 of 10..." one by one; any that couldn't be deleted stay picked, with why (#164).
- History can download or delete several backups at once: Select, tick them, and use the bar at the bottom of the window; several downloads come as one zip (#148).
- Backups are encrypted with your encryption key before upload, on by default for every app and switched per app with Encrypt backup on its card; History and the Overview show which backups are encrypted, downloads come back decrypted with a warning, and a restore from another install asks for that install's key (#147).
- A `decrypt` command in the image opens an encrypted backup without a running Backuparr (#147).

### Changed

- At most two password checks and two uploads of Backuparr's own backup run at once, so a burst of sign-ins or uploads can't use up a small server's memory or disk; another upload is told "Busy - try again in a moment" (#228).
- Backuparr's own files (its settings, login and keys) are flushed to disk when they're written, so a power cut can't leave one empty, and a destination listing, delete or connection change from the web UI ends after 5 minutes (#229).
- Every Python package in the image is pinned to an exact version with its hashes, so each build installs what was tested (#230).
- History, retention and backups do less work: the backup record and run logs are read again only when they change, retention updates the record once, an encrypted backup isn't read again for its checksum, and History syncs rclone's settings only when they changed (#231).
- The docs read better, on a phone too: the Features page lists the apps in two columns, the Apps page has a short table for each category, What each restore does is two lists, the Configuration reference is split into sections, long sections are broken up, and trusting a self-signed certificate is one section in Settings (#216-#221). See https://docs.backuparr.com/apps/
- The setup guides on the destination cards are shorter, one or two sentences a step; the docs' Destinations page has the reasons (#222). See https://docs.backuparr.com/destinations/
- Signing out ends the session on the server too, so a copy of its cookie stops working; the server keeps the list of signed-in browsers in sessions.json. Sign in again once after updating. See https://docs.backuparr.com/security/#login
- Restore to a different target needs that app's key when its URL isn't the app's own: the saved key, login, passwords and Service Authentication headers only go to the app's own URL, with the same scheme, host and port (#225). See https://docs.backuparr.com/restoring/
- Settings checks what it saves: an enabled app's URL and a changed Notify URL must start with http:// or https://, and every text setting must be text; a request whose body isn't a JSON object gets a plain error instead of a server error (#226).
- Messages in the web UI name each app as its card does, with the product's own capitalisation: "OPNsense: ...", "pfSense 2.8.1 reachable", "SABnzbd restore complete", and Run & Status's OK and Failed lists say "Radarr (4K)" in place of the app's id (#191).
- Settings shows a certificate's SHA-256 fingerprint in a tooltip on the ? next to SHA-256, as four rows of 8 bytes, on the Backuparr card and on the cards of apps with a self-signed certificate (#189).
- The Server category has its own icon in place of an emoji, outlined on the light theme and filled on the dark; the Run & Status and Restore pickers head each category with its name in bold, without an emoji (#189).
- The Restore tab lists Profilarr too: picking it shows a Download button (decrypted), the steps for restoring it in Profilarr and a link to its docs page, in place of Restore (#151).
- The web server is now Hypercorn instead of Waitress, to serve HTTP and HTTPS from one process (#177).
- Over HTTPS the login cookie is Secure and has its own name, so signing in over HTTP and HTTPS works side by side (#177).
- Backuparr's own backup uses the same encryption format (#147). Its backups from before 3.0 no longer restore: the first start of 3.0 makes a new one straight away when it has a destination, and restoring an old one (or the decrypt command) says to use Backuparr 2.5.7. Old ones stay until retention removes them (#162).
- Error and result messages in the web UI start with a capital letter and end with a full stop.
- Settings groups the apps by category, each folding away under a header with its enabled count and last-run status; categories open once an app in them is set up and are remembered per browser. Destinations folds too, its header showing the destinations' icons; History (where Backuparr's own backups are now listed as Backuparr) and the Run & Status and Restore app lists use the same categories (#148).
- Backuparr's own backup has its own Backuparr card under Server, in place of the checkbox in Schedule & Notifications; Run & Status can back it up on its own, a full run lists it with the apps, and History shows its backups under Server (#165).
- Headings in title case, e.g. Run & Status, Schedule & Notifications, Media Management, Local Storage (#148).
- New tagline: "Everything you host, backed up.", as Backuparr covers more than media apps.
- croniter 7.0.0 (#166), certifi 2026.11.20 (the certificate authorities Backuparr trusts for HTTPS) and charset-normalizer 3.5.3 (#245).
- With croniter 7.0, a hand-typed schedule step that starts at a field's maximum, such as `59/15`, means only that value; schedules made with the picker are unchanged (#166).
- Deleting on Google Drive and OneDrive (retention, History) is now permanent, so deleted backups no longer fill your cloud storage from the trash or recycle bin, which both count against it.
- The `latest` image tag follows full releases only: a beta is published under its own tag (such as 3.0.0-beta.4), so containers that update from `latest` stay on the last full release.

### Fixed

- Retention measures a backup's age from the minute its run started, so a quick run (under 20 seconds) no longer leaves one more backup from the same time days ago: a daily schedule with 7 days' retention keeps 7 backups of each app, not sometimes 8 (#248).
- History lists, downloads and deletes only Backuparr's own backups: a file kept in an app's folder, or one in a subfolder, is no longer listed, so it can't be deleted from History (#223).
- Reset waits for a running backup or restore ("A backup or restore is running - reset when it finishes") instead of letting it write back what the reset cleared (#224).
- Run & Status shows only the run's own log lines, and a scheduled backup skipped because one is already running is logged (#227).
- Google Drive's setup guide opens again after another destination's guide was open: it stopped with an error until the page was reloaded.
- A saved schedule that isn't valid no longer just stops backups without a word: the Overview and Run & Status say "Your backup schedule isn't valid any more. Check it in Settings.", and the log says so once (#166).
- On a phone, Prowlarr's card no longer runs off the screen: its buttons wrap onto a second line.
- On a phone, Run & Status no longer scrolls sideways during a run: its buttons wrap onto a second line.
- Leaving Settings without saving now discards the edits: before, they stayed on the page, looking saved, and the next Save saved them.
- Google Drive's Choose folder opens its picker in the middle of the window; on a scrolled page it could open off screen.
- The footer says "Update Available" only when the latest release is newer, not for a newer build or a beta.
- A full Dropbox or OneDrive now gets the "the destination is out of space" hint.
- An app answering HTTP 401 or 403 now also points at the Service Authentication headers when some are set: a proxy refusing a request looks the same as a wrong API key.

### Security

- Restoring Emby, Plex, Seerr, LazyLibrarian, Vaultwarden, Jellyfin or Bazarr no longer writes through a symbolic link in the app's mounted folder: a link at a file or folder the restore writes stops the restore before anything is written, so a compromised app can't use a restore to overwrite files outside its folder, such as Backuparr's own login. 2.5.7 and earlier (and 3.0.0-beta) are affected, and 2.5.x won't get a fix: update to 3.0.0. See https://github.com/rsaturns/backuparr/security/advisories/GHSA-r2gf-f7v8-j7g2
- Each released image comes with signed build provenance and a list of every package in it (an SBOM), and is built from scratch, tested and scanned on amd64 and arm64 before it's published: check one with `gh attestation verify oci://ghcr.io/rsaturns/backuparr:<version> --owner rsaturns` (#243). See https://docs.backuparr.com/security-principles/#checking-an-image
- The image installs Alpine's security updates when it's built, so fixes no longer wait for a new Python base image: it now has zlib 1.4 and OpenSSL 3.5.9-r1 (CVE-2026-4738, CVE-2026-95691, CVE-2026-95692, CVE-2026-107496) (#244).

## [2.5.7] - 2026-11-13

### Security

- rclone 1.76.0 (from 1.75.0), with the security fixes from rclone 1.75.1 and 1.75.2 and its updated Go libraries: the image scan's 2 critical and 20 high findings in rclone are gone.
- The image no longer has pip, which Backuparr doesn't use once its packages are in: pip's own copies of urllib3, msgpack and setuptools were the scan's other 5 high findings.

### Changed

- The release workflow's docker/login-action 4.8.0 and softprops/action-gh-release 3.0.4, as Dependabot proposed (#159, #160).

## [2.5.6] - 2026-11-07

### Changed

- Google's script for the Drive folder picker loads only when you choose a folder, not on every page.
- Downloading a backup from Local storage starts straight away: it's no longer copied inside the container first, which for a large Plex or Emby backup took time and as much disk space again.

### Fixed

- Local storage on a USB disk that spins down to save power no longer fails with an I/O error: Backuparr waits up to 60 seconds for the disk to wake before writing to it (#140). Thanks to u/Neither_Rutabaga_627 on Reddit for the report: https://www.reddit.com/r/SideProject/comments/1xnc98k/comment/19s90yr7r7tnp/
- Retention, History and the startup check of existing backups work when Local storage is the root of a disk: they no longer fail on a folder there that Backuparr can't read, such as ext4's lost+found. They now list only Backuparr's own folders (#143).
- While a sleeping Local disk wakes, the Overview, History and Restore tabs, Test and Reset say "Waiting for storage to be ready..." instead of looking stuck.
- The Restore tab lists only Backuparr's own backups of the app: another file or a folder kept in that app's folder no longer shows up, or gets picked as the latest backup.
- A destination's Test shows the reason it failed, not rclone's command line or a raw "[Errno 13]" error.
- A Google Drive connection error containing "%" is shown, instead of stopping the page's startup before it.
- The Reset dialog says backups on Dropbox are kept too, as on Google Drive and OneDrive.
- A SABnzbd restore no longer writes a nameless server's host and username to the log.

## [2.5.5] - 2026-11-05

### Added

- Each destination can keep backups for its own number of days, for example 28 on Local storage and 7 on Google Drive (Retention on its card in Settings; blank uses the default). The Overview then shows each destination's retention (#133). Thanks to @Tharic99 for the request.
- Community Apps on Unraid shows what changed in the last three releases, with a link to the full changelog.

### Changed

- History shows a run that left no backup as **Backup failed**; **View log** has the reason.

### Fixed

- The top bar fits on phones instead of pushing the page sideways, and History lists each backup as a block on narrow screens.
- A backup deleted from one destination, or removed there by its retention, no longer shows there as a failed run.

## [2.5.4] - 2026-11-05

### Fixed

- A sound SQLite database no longer fails the check before upload because a column holds a number where its type says text, or the other way round (SQLite reports these as "NUMERIC value in ..."). Long-running Sonarr installs have them in SceneMappings, so their backups weren't uploaded. Emby, Seerr and LazyLibrarian's own database checks skip them too.

## [2.5.3] - 2026-11-05

### Added

- Radarr, Sonarr, Lidarr, Whisparr and Prowlarr can be backed up with Authentication Required set to Enabled: when **Test connection** finds the app asks for a login, the card shows **Username** and **Password**, and Backuparr signs in (Forms or Basic, detected by itself) only to download the backup. Prowlarr discovery uses Prowlarr's login too. A backup that starts needing a login says so in its error and notification. Thanks to u/Neither_Rutabaga_627 for the request: https://www.reddit.com/r/SideProject/comments/1xnc98k/comment/19s5pnjq9tgbo/

## [2.5.2] - 2026-11-04

### Changed

- The encryption key prompt, after setup and after updating, centers its confirm button, with "It will never be shown again." on its own centered line.

## [2.5.1] - 2026-11-04

### Fixed

- Radarr, Sonarr, Lidarr, Whisparr and Prowlarr backups failed with a confusing reverse-proxy message when the app asks every address to log in. **Test connection** now warns about it, the backup error names the setting to change (Authentication Required: Disabled for Local Addresses), and the docs have a note for these apps. Thanks to u/Neither_Rutabaga_627 for the report: https://www.reddit.com/r/SideProject/comments/1xnc98k/

## [2.5.0] - 2026-11-04

**"I heard you like backups, so I put another backup in your backups..."** 2.5.0 backs up Backuparr itself, checks every backup before it's uploaded, and only restores onto the exact app version a backup came from.

### Added

- Backuparr keeps a record of every backup: the app version it came from, its checksum and which destinations hold it. History shows each backup's app version, and existing backups are added in the background after the update (#106).
- Each backup is checked before upload: it must read back intact, its SQLite databases must pass a quick check, and the files its restore needs must be in it. A backup that fails isn't uploaded, and the app shows as failed with the reason (#107).
- Restores only go onto the exact app version the backup came from. The Restore tab checks it when you pick a backup, before Emby, Plex, Seerr or LazyLibrarian need stopping, and names the version to install when they differ; each download is checked against its recorded checksum (#108).
- Each app's log and result from every run are kept across restarts: **View log** on its Overview tile and on each History row, and History lists runs that left no backup with the reason. The Overview's status is right after a restart (#109).
- Backuparr backs up its own configuration at the end of each full run, encrypted with your encryption key, to every destination. Your encryption key is shown once, after setup or after updating, until you confirm you've saved it (#110).
- Restore Backuparr from its own backup with your encryption key: on the setup screen of a new install, or from Settings (#111).
- The Overview has a Backuparr card with its own latest backup and run log.
- Change the admin password: click your username at the top right, which replaces the Log out button and also holds Log out (#120).
- Forgot your password? Delete `auth.json` and create a new login on the setup screen with your encryption key; your settings are kept. Without the key, an install that already holds settings can't be given a new login (#123).

### Changed

- What's Changed shows the last 5 releases, with a link to all of them.
- The run log also closes when you click outside it, and Settings lists Schedule & notifications above Service authentication.
- The docs have a Features page, a Backups and history page and an Updating page, cover every 2.5.0 change, and have new screenshots.
- Backups are zipped at the default compression level instead of the maximum, so large databases (Emby, Plex, Seerr) zip much faster.
- The container starts faster: it fixes the ownership of only the files that need it, not every local backup.
- Tautulli and Profilarr backups are streamed to disk instead of held in memory.

### Fixed

- After Reset, settings saved before the next restart were encrypted with the old, deleted key, so they couldn't be read after that restart.
- A destination that can't be listed (an expired or revoked connection, say) shows its error in History and on the Overview instead of looking empty, and retention skips it with a warning.
- A LazyLibrarian restore makes the files it creates readable by LazyLibrarian.
- Failed logins arriving at the same moment all count towards the login lockout.

## [2.0.0] - 2026-11-03

**A big one:** 2.0 adds support for 3 new apps - Lidarr, Whisparr (v2 and v3) and LazyLibrarian - finds them through Prowlarr discovery, and supports Tdarr 3.

### Added

- Lidarr backup and restore, with extra instances (#87).
- Whisparr v2 and v3 backup and restore, with extra instances. Restoring a v3 backup includes its database, which Whisparr v3's own restore skips (#88).
- LazyLibrarian backup and restore, through its mounted data folder (#91).
- Prowlarr discovery also finds Lidarr, Whisparr, LazyLibrarian and NZBGet (#92).

### Changed

- Settings lists enabled apps first, A-Z, under **Enabled** and **Not enabled** headings, with Prowlarr at the top when it's enabled. Cards move only on page load and after saving (#93).

### Fixed

- Tdarr 3 support, and Tdarr's API key now works on Tdarr 2 and 3 (it's sent as `x-api-key`). Backups also include Tdarr's automations, variables, dashboards and jobs (#100).

## [1.10.2] - 2026-11-03

### Added

- An Unraid template for Community Applications (`templates/backuparr.xml`, with `ca_profile.xml`). It installs the same image as Compose and `docker run`, with appdata in `/mnt/user/appdata/backuparr`, Unraid's `PUID`/`PGID` of `99`/`100`, optional folders for Jellyfin, Emby, Plex, Seerr and Bazarr, and the optional settings under Advanced (#86).
- Getting started on the documentation site is split into Docker, Unraid, Build from source and First run pages, listed under it in the sidebar, and the README's Quick start has an Unraid section.

### Fixed

- An empty or unknown `LOG_LEVEL` no longer stops the web UI from starting; it falls back to `INFO`.
- The Google Drive API key on Settings is masked like the Client Secret, so it isn't shown on screen (#94). Thanks to @snehaapratap for the contribution (#95).

## [1.10.1] - 2026-11-02

### Added

- The image is also published to GitHub Container Registry as
  `ghcr.io/rsaturns/backuparr`, with the same tags as Docker Hub.

### Changed

- The documentation moved to a documentation site with a page per topic and
  search, at https://docs.backuparr.com/. The README keeps the
  screenshots, the Quick start and links into the site.
- The Tautulli and SABnzbd restore notes, and the error for apps without an
  automated restore, point to the documentation site instead of the README.

## [1.10.0] - 2026-11-02

🎉 **Backuparr is out of beta.** With its feature set settled and backups and restores of every supported app holding up release after release, 1.10.0 is the first full release - from here on, versions drop the `-beta` suffix.

### Security

- Pasting a crafted OneDrive or Dropbox token could tie up the web server for
  hours: the pattern that finds the token in `rclone authorize` output
  backtracked badly on long runs of spaces or a repeated marker line. Only a
  logged-in user could paste one. It now takes linear time.
- The Plex sign-in and Prowlarr discovery cookies are set only when Backuparr
  makes a new one, instead of echoing the browser's own cookie back.

### Added

- Back up a single app on demand (#78). **Run & Status** has an app picker
  beside **Run backup now**: leave it on **All apps** for the usual run, or
  pick one enabled app or instance to back up just that one. A single-app run
  uploads to every enabled destination and only applies retention to that
  app's backups. Scheduled runs still back up every enabled app.
- A Code of Conduct, a contributing guide and a pull request template.

### Changed

- The README has a Screenshots section showing the Overview, Settings,
  Run & Status and History tabs.
- SECURITY.md describes the current reset protections and how rclone is
  given OAuth tokens, and lists unencrypted backup archives and the
  on-volume encryption key as accepted risks.

### Fixed

- History's download links encode the destination and app in the URL, like the
  file name.

## [1.9.25-beta] - 2026-10-30

### Security

- The settings the web UI loads included the Google Drive, OneDrive and
  Dropbox sign-in tokens, which never need to leave the server - anyone with a
  logged-in browser session could read them. The UI now only learns whether
  each one is connected.
- Profilarr, Bazarr, Emby, Seerr and SABnzbd sent their API key to whatever
  host a redirect pointed at, such as a reverse proxy's login page on another
  domain. Like Radarr, Sonarr and Prowlarr, they now refuse redirects to a
  different host unless `BACKUPARR_ALLOW_CROSS_HOST_REDIRECTS` is set.
- Backuparr passed the Google Drive client secret and refresh token to rclone
  on its command line every time it opened History, Restore or ran a backup,
  where any user on the Docker host could see them with `ps`. It now does so
  only when the Google Drive settings change.
- The Overview showed its error message as HTML, the one place the web UI
  didn't treat text from the server as plain text. It now does.
- The CI and release workflows run third-party GitHub Actions pinned to exact
  commits instead of version tags that can be moved, so a compromised action
  can't slip into the image build or the Docker Hub push.

### Fixed

- A username with accented or other non-ASCII letters (such as `Tím`) could be
  set at first-run setup but then never log in - every login failed with a
  server error, leaving only Reset. Setup and login also answered a username
  or password sent as a number with a server error instead of rejecting it.
- A new Radarr/Sonarr instance could be given the id, and so the backup
  folder, of one that had been removed. Its backups then mixed with the
  removed server's in History, Restore and retention, and an older file could
  restore the other server's data. Backuparr now remembers removed instances'
  ids and never reuses them. The second instance with the same name also gets
  `-2` instead of `-3`.
- Prowlarr discovery wrote what it found for an extra Radarr/Sonarr instance -
  its API key, and with **Use this service** its URL too - into the first
  instance's card, leaving that one with the wrong server or key.
- With the first Radarr/Sonarr card empty, Prowlarr discovery could fill it
  with a server another instance's card already had, so both backed up the
  same server. The first card is now only offered servers no other card holds.
- Removing a Radarr/Sonarr instance that a request header was limited to
  silently took it out of that header's apps - narrowing the header, or
  leaving it with no apps and a confusing save error. Settings now says which
  header to change first.
- Emby and Seerr backups failed, or read the wrong file, when the mounted data
  folder's path contained `#`, `?` or `%`.
- A Bazarr backup whose download was damaged on the way (a member failing its
  checksum) was kept as good and Bazarr's own copy deleted. Backuparr now
  downloads it again until it reads back intact.
- Restoring NZBGet trimmed spaces from the start and end of setting values. A
  value with a line break in it, which the backup can't hold, now fails the
  backup with the setting's name instead of being split into two lines.
- Jellyfin's **Test** could fail with an unexpected error instead of "check
  the volume mount" when the first backup Jellyfin listed had no path.
- Reset failed and deleted nothing when the local backup folder couldn't be
  read, such as a stale network mount, leaving no way back in after a
  forgotten password. It now resets anyway and logs which backups it couldn't
  remove.
- A failed backup of an extra instance was reported as "radarr-4k: radarr:
  unauthorized ...", which on the Overview read as if the first Radarr had
  failed. It now reads "radarr-4k: unauthorized ...".
- While a backup or restore ran, a slow status reply could let the progress
  view's requests pile up and show an older state after a newer one, and a
  failed request (the container restarting) went unreported. The view now asks
  again only after each answer, and shows and retries failures.
- A Tdarr restore cut off partway, for example by a network drop, failed with
  a bare connection error. It now says which collection was left partly
  restored and how far it got, and that running the restore again finishes it.

### Changed

- Opening History or Restore, downloading or deleting a backup, and every
  backup run now start one rclone process to check the cloud connections
  instead of three to five, so those pages load faster.
- While a backup runs, the progress view's status checks no longer re-read the
  whole log file each time (up to 1 MB every 1.5 seconds), and the run's log
  they send is capped at its newest 500 lines.
- Bazarr backups and restores no longer hold the whole archive in memory,
  which matters for a large database on a small NAS.

## [1.9.0-beta] - 2026-10-29

### Added

- More than one Radarr or Sonarr (#46), such as a 4K Radarr beside the HD one
  or an anime Sonarr. **Add another Radarr/Sonarr** in Settings adds a named
  instance with its own settings, backups, History, Restore and authentication
  headers; Prowlarr discovery can add the ones it finds. Existing settings and
  backups are unchanged.

## [1.8.14-beta] - 2026-10-29

### Security

- Another website could make a visitor's browser reset Backuparr - deleting
  its settings, keys, login and local backups - because the reset needs no
  login and the API accepted plain-text request bodies. Every change to
  Backuparr (settings, backups, restores, reset, first-run setup) now has to
  be sent as JSON, which other sites can't do without permission.
- With `BACKUPARR_FORCE_HTTPS`, Backuparr took a client's address from
  `X-Forwarded-For` whoever sent it, so the login lockout could be dodged by
  connecting to the port directly. It now trusts that header only from the
  proxy named in the new `BACKUPARR_TRUSTED_PROXY` setting.
- The CI workflow runs with read-only repository access.

### Fixed

- Retention and Reset only delete Backuparr's own archives
  (`<app>/<app>_<date>_<time>.<ext>`). Before, retention deleted every old file
  in the destination folder and Reset deleted the whole Local storage folder,
  which could remove unrelated files when Local storage pointed at a shared
  folder.
- Retention always keeps each app's newest backup, so an app that keeps
  failing or was switched off doesn't lose its last good backup.
- NZBGet: restoring settings with accented or non-Latin characters (paths,
  category names, passwords) no longer corrupts them.
- NZBGet: if NZBGet doesn't confirm the reload after a restore, the restore now
  says to restart NZBGet instead of reporting that it's reloading.
- NZBGet: a setting containing an unusual Unicode line separator no longer
  breaks a restore.
- If the encryption key changes, saving settings no longer erases the stored
  API keys, passwords and tokens: they're kept encrypted until the original key
  is back.
- A Tdarr restore checks every collection in the backup before wiping
  anything, so a damaged backup can't leave Tdarr half restored.
- Tautulli and Profilarr backups fail when the app returns an error instead of
  the file, rather than saving the error as a backup.
- A backup and a restore can no longer run at the same time; a scheduled backup
  during a restore is skipped and logged.
- Bazarr's download error no longer points at environment variables that don't
  exist; it says to fill in the Basic auth fields on Bazarr's card.

## [1.8.0-beta] - 2026-10-29

### Added

- NZBGet backup and restore. NZBGet has no API key, so its card takes the
  Control username and password (the password is encrypted at rest like API
  keys). A backup holds every NZBGet setting exactly as `nzbget.conf` stores
  it - news servers with their real passwords, categories, paths, extension
  settings - in the format of NZBGet's own **Backup settings**, so it can also
  be restored through NZBGet's web UI. Restoring replaces NZBGet's settings
  with the backup's and reloads NZBGet; the queue and history are kept.
  Test connection refuses NZBGet's restricted and add-only users, which can't
  read every setting.

### Changed

- The README and the architecture diagram no longer say that app config files
  are never read directly: the media servers and Seerr are backed up from
  their mounted folders.
- The README is shorter and easier to scan: a Quick start with the complete
  compose example and first-run steps now comes right after the introduction,
  the per-app table lists each app's backup and restore, the per-app notes drop
  repeated explanations, and discovery, service authentication headers, login
  and encryption are grouped under Settings and security. It also now says
  that backup archives aren't encrypted.

## [1.7.0-beta] - 2026-10-29

### Added

- Seerr backup and restore. Seerr has no backup API, so its config folder (its
  `/app/config`) is mounted into Backuparr and set as the new **Data folder**
  field; a read-only mount is enough for backups. A backup holds Seerr's
  database - users, requests, issues, the blocklist - copied with SQLite's
  online backup so Seerr keeps running, and `settings.json` with every setting
  and Seerr's API key. Restoring writes both back while Seerr is stopped, and
  refuses a backup from a newer Seerr. Only Seerr's default SQLite database is
  supported, not PostgreSQL.

## [1.6.1-beta] - 2026-10-29

### Fixed

- Plex servers that require secure connections can be backed up: Plex's
  certificate is issued for its `plex.direct` address, which many routers
  refuse to resolve, so Backuparr now connects to the address that name spells
  out itself, still verifying the certificate. **Get Plex token** fills in the
  server's local `plex.direct` address along with the token.
- Plex connection failures now say why, like every other app's: a hostname
  that doesn't resolve, a refused connection, a timeout or a TLS error, instead
  of "could not reach /:/prefs". An `https://` address with an IP explains to
  use the server's `plex.direct` address. The README's Plex note explains that
  Plex usually runs with host networking, so its URL needs the host's address
  rather than the container name.

## [1.6.0-beta] - 2026-10-28

### Added

- Plex backup and restore. A backup holds Plex's own database export, taken
  through its API with the server owner's Plex token (libraries, playlists,
  collections and every user's watched state, progress and ratings), and
  `Preferences.xml` with the server's settings and identity, read from Plex's
  data folder, which is mounted into Backuparr and set as the new **Data
  folder** field. A restore writes both back while Plex is stopped, so a
  rebuilt server comes back as the same server and shared users keep their
  access. A **Get Plex token** button signs in on Plex's website and fills in
  the token (#48). Thanks to @vladimir-aubrecht for the contribution (#55).

## [1.5.0-beta] - 2026-10-28

### Added

- Emby backup and restore. Emby has no backup API, so its data folder (its
  `/config`) is mounted into Backuparr and set as the new **Data folder**
  field; a read-only mount is enough for backups. A backup holds Emby's
  databases (users, watch history, playlists, collections and libraries),
  settings and plugins, without metadata images or cache, and is taken while
  Emby runs. A restore writes them back while Emby is stopped (#49).

## [1.4.0-beta] - 2026-10-28

### Added

- Jellyfin backup and restore (Jellyfin 10.11 or newer), through Jellyfin's own
  backup API: the database (users, watch history, playlists, libraries and
  settings) and config files, without metadata or trickplay images. Jellyfin's
  API can't download a backup, so its backups folder is mounted into Backuparr
  and set as the new **Backups folder** field; a restore copies the archive back
  there and Jellyfin restarts to apply it (#47).

## [1.3.0-beta] - 2026-10-28

### Added

- Service authentication headers in Settings for apps behind an authenticating
  reverse proxy, with encrypted values and a Basic authentication helper for
  standard or custom headers. Each header goes to all apps or only the apps you
  choose. Applied to app connection tests, discovery, backups and restores while
  retaining app API credentials. Cross-origin redirects are blocked for apps
  that receive these headers. Thanks to @vladimir-aubrecht for the
  contribution (#56).

### Changed

- The image now runs on Python 3.15 (`python:3.15-alpine`), and CI runs the
  test suite on Python 3.15 to match. The pytest floor is raised to 9.2.0.

### Fixed

- SABnzbd restore kept only the first entry of list settings such as
  `host_whitelist`, so a restore could lock out access through a reverse proxy.
  List settings are now restored in full.
- Bazarr restore behind a reverse proxy reported a failure (HTTP 502) although
  the restore succeeded. Backuparr also now checks that Bazarr is reachable
  before it starts a restore.

## [1.2.1-beta] - 2026-10-07

### Changed

- Setup and environment problems are now logged as one readable line instead
  of a Python traceback, and the same wording appears in the web UI and
  notifications. Covered: a hostname that doesn't resolve, a refused or
  timed-out connection, a TLS error, a rejected API key or other HTTP error
  (404, 5xx), a URL that answers with a web page instead of the app's API, a
  full disk, a read-only or unwritable folder, a corrupt backup file and an
  unreadable `config.json`. The messages name the host or file, never the
  full URL, so API keys can't end up in the log. Unexpected errors still log
  their full traceback.
- Destination failures from rclone show the cause on its own, with a hint for
  the usual ones: a folder Backuparr can't write to, a full or read-only
  destination, an expired or revoked connection, or a hostname that won't
  resolve.
- Saving settings to a volume that is full or read-only, or opening Backuparr
  with a broken `config.json`, now says what is wrong instead of returning a
  bare server error. The scheduler reports a broken config once instead of
  every 20 seconds.

### Fixed

- Restoring Tautulli's config reported success but never applied it: Tautulli's
  `import_config` call only stages the file, and starting the import is a
  separate request that Backuparr wasn't making. It now makes it. If Tautulli
  has a login enabled, that request can't be made with an API key, so the
  restore says the config is staged and shows the URL to open after logging in
  to Tautulli. See the README's Tautulli restore note.
- Failures reported by the apps themselves no longer repeat the app name
  ("sonarr: sonarr: unauthorized - check the API key").
- A backup work folder that can't be created now fails only that app, instead
  of ending the whole run.

## [1.2.0-beta] - 2026-10-06

### Added

- Dropbox is now a backup destination. Connect it from Settings by pasting
  the token `rclone authorize dropbox` prints (rclone's built-in Dropbox app,
  so no Dropbox app registration); backups go to a `Backuparr` folder in your
  Dropbox. Its token is encrypted at rest like the other destinations'.

## [1.1.1-beta] - 2026-10-06

### Added

- A Backuparr logo button in the bottom-right corner of the web UI opens a
  small menu with **Report a bug** and **Request a feature**, which go
  straight to the matching GitHub issue templates.

## [1.1.0-beta] - 2026-10-06

### Added

- `WEBUI_HOST` sets the address the web UI listens on (default `0.0.0.0`,
  unchanged). With host networking, `127.0.0.1` restricts access to the
  host's loopback interface.
- Optional Prowlarr discovery: a **Discover services** button on the Prowlarr
  card (listed first, followed by Radarr, Sonarr and SABnzbd) fills in the URLs
  and API keys of the Radarr, Sonarr and SABnzbd instances configured in
  Prowlarr. Keys are read from a temporary Prowlarr backup that is deleted
  afterwards. Manual setup is unchanged.

### Security

- Radarr, Sonarr and Prowlarr requests no longer follow a redirect to a
  different host. Requests keeps a custom `X-Api-Key` header across
  redirects, so such a redirect could send the API key (or a backup
  upload) to another host. Redirects to the same host, including an
  http-to-https upgrade or a port change, still work; a downgrade from
  https to http does not. If your app URL currently relies on a cross-host
  redirect, update it to its final address, or set
  `BACKUPARR_ALLOW_CROSS_HOST_REDIRECTS=true` to keep the old behaviour.
- API responses (which include your API keys and backups) are now sent with
  `Cache-Control: no-store`, and every page carries a Content-Security-Policy
  that only allows scripts from Backuparr itself and Google's Drive picker.
- New backup files are private: mode `0600` in `0700` directories, instead
  of readable by every user on the host, since they hold API keys and
  credentials. Files already written are not changed. If something else on
  the host reads your backups as a different user, set `UMASK=022` to keep
  the previous behaviour.

### Changed

- Backup downloads from Radarr, Sonarr and Prowlarr are staged privately
  and checked to be a real ZIP archive before being kept, so a login page
  or a partial download is never stored as a backup. A download that is
  redirected to the app's web login now fails with an actionable message.
- The Docker healthcheck now probes the configured `WEBUI_HOST` (wildcard
  addresses map to loopback, IPv6 included) and connects directly, ignoring
  any outbound HTTP proxy.

### Removed

- The `restore.py` command-line script. Restores are done from the web UI's
  **Restore** tab, which covers every app the script did.

### Fixed

- A failed Tautulli connection or error response wrote its API key into the
  logs: the key is sent in the URL, and the error (and its traceback)
  repeated that URL in `backup.log` and the container output. Tautulli
  errors no longer include it. If an earlier failure may have logged your key,
  rotate it in Tautulli and clear old logs.
- Saving settings or starting a restore with a malformed request body
  (for example `apps` or the restore `override` sent as a list) returned a
  server error and a stack trace in the log; they now return a 400. A
  boolean `retention_days` is rejected, and the restore backup list refuses
  unknown app names (it accepted `..`, which listed the folder above the
  backups).
- History download and delete, and restore, accepted the file names `.` and
  `..`. Downloading `..` made the server copy every app's backups into its
  temporary folder before failing. Names starting with a dot, or ending in a
  newline, are now rejected.
- Profilarr backups were stored as `profilarr_<timestamp>.zip` although
  they are Profilarr's own `.tar.gz`, which Profilarr refuses to import
  under any other name. They are now kept as
  `profilarr_<timestamp>.tar.gz`; earlier backups keep their old names.

## [1.0.7-beta] - 2026-10-04

### Added

- `BACKUPARR_DISABLE_AUTH=true` skips local account setup and login for
  deployments protected by an authenticating reverse proxy such as
  Authelia. Local authentication is enabled by default. In this mode,
  local authentication and forgot-password reset APIs are disabled, and
  the logout button is hidden. Existing admin credentials are preserved.
  A startup warning is logged whenever auth is disabled. Thanks to
  @vladimir-aubrecht for the contribution (#34).

## [1.0.6-beta] - 2026-09-14

### Fixed

- A Google Drive upload failure (e.g. an expired/revoked OAuth token) on
  the Overview page showed as an unreadable wall of text: rclone logs one
  timestamped line per retry attempt (3 by default), each repeating the
  same cause and wrapping a long, unbroken Google API request URL that
  overflowed its app card into the next one. rclone failures are now
  collapsed to their single most useful line, with any embedded request
  URL replaced by `<url>` - the Overview page's failure text also wraps
  within its card as a defense-in-depth measure against future long
  messages.

### Docs

- The Google Drive Setup guide (in-app and README) now has you publish
  the OAuth app right after adding yourself as a test user, and explains
  why: a Google Cloud project left in Testing status has Google
  auto-expire its refresh tokens 7 days after they're issued, which was
  silently breaking the Google Drive connection on a weekly cycle until
  manually reconnected. No Google verification review is needed for
  this, since `drive.file` is a non-sensitive scope and usage stays well
  under the 100-user threshold that would require it.

## [1.0.5-beta] - 2026-09-02

### Security

- The notification `notify_url` setting is now encrypted at rest in
  `config.json`, matching every other credential-bearing field - it can
  embed a Telegram bot token or a Discord/Slack/Gotify webhook secret,
  which were previously stored in plaintext. An existing plaintext value
  is migrated to encrypted automatically on next load, same as the
  original app API key migration.

## [1.0.4-beta] - 2026-09-02

### Fixed

- Corrected the Google Drive Setup guide: no longer suggests restricting
  the API key to your own website (+ `docs.google.com`) - confirmed live
  that this can still fail with a cryptic "The API developer key is
  invalid" error even set up exactly as Google's docs describe, since
  the picker's internal request doesn't reliably carry a referrer.
  Recommends leaving Application restrictions unset instead, relying on
  the existing API restriction (Picker API only) to scope the key.

## [1.0.3-beta] - 2026-09-02

### Fixed

- Fixed Google Drive OAuth still failing with `redirect_uri_mismatch`
  behind a reverse proxy even after 1.0.2-beta's fix. That fix taught
  Flask (via `ProxyFix`) to trust a proxy's `X-Forwarded-Proto` header,
  but missed a layer underneath it: waitress, the actual production
  server, silently discards incoming `X-Forwarded-Proto`/`-For`/`-Host`
  headers unless it's explicitly told which proxy to trust - so Flask
  never saw the header at all. `BACKUPARR_FORCE_HTTPS` now also passes
  `--trusted-proxy`/`--trusted-proxy-headers` to waitress, so the header
  actually reaches the app.

### Changed

- The Docker Hub publish workflow now runs only on a version tag push
  (a formal release), not on every merge to `main` - `:latest` and the
  versioned tag now both update together on release, instead of
  `:latest` tracking every merge independently.

## [1.0.2-beta] - 2026-09-02

### Fixed

- Corrected the Google Drive Setup guide: Google Cloud now requires
  enabling the Google Picker API (separately from the Drive API) and
  requires an API key to have at least one API restriction - the guide
  previously said to leave API restrictions unset, which is no longer
  an option in Google Cloud Console. Also clarified that the
  `drive.file` scope shows up under "Your non-sensitive scopes" in the
  Data access panel, and moved the redirect URI copy box to sit inline
  under the step that asks for it instead of after the whole guide.
- Fixed Google Drive OAuth failing with `redirect_uri_mismatch` when
  Backuparr runs behind a TLS-terminating reverse proxy. The redirect
  URI was built from the raw request Backuparr receives (`http://`,
  since the proxy talks to it in plain HTTP), not the `https://` URL
  the browser and Google actually used. `BACKUPARR_FORCE_HTTPS` now
  also makes Backuparr trust that proxy's `X-Forwarded-Proto` (and
  `X-Forwarded-For`, fixing login-lockout tracking seeing the proxy's
  IP instead of the real client's) via Werkzeug's `ProxyFix`.

## [1.0.1-beta] - 2026-09-02

### Fixed

- Fixed the Google Drive "Choose folder" picker showing a blank white
  dialog instead of a folder list. Google's Picker API requires an API
  key (`setDeveloperKey`) and a Cloud project ID (`setAppId`) in
  addition to the OAuth token already in use - without them the picker
  fails silently inside its own iframe. Added an API key field to the
  Google Drive destination (encrypted at rest, like the client secret)
  and updated the in-app Setup guide and README with the extra step.

## [1.0.0-beta] - 2026-09-01

### Added

- Added a GitHub Actions CI/CD pipeline: every PR is gated on the test
  suite passing and a clean multi-arch (`linux/amd64`/`linux/arm64`)
  Docker build; merges to `main` and version tags automatically publish
  to Docker Hub, with tag pushes also creating a GitHub Release with
  notes pulled from this changelog.
- Added a pytest suite (24 tests) covering the security-critical code
  paths: the path-traversal filename allowlist, zip-slip containment,
  secrets encrypt/decrypt round-trip, config load/save round-trip, and
  rclone secret redaction.
- Added Dependabot configuration for pip, Docker, and GitHub Actions
  updates, and enabled its automated security-fix PRs.
- Published the project to Docker Hub (`rsaturns/backuparr`, both
  `linux/amd64` and `linux/arm64`) with a description, overview, and
  category, and documented deploying the published image in the README.
- Added SECURITY.md (private vulnerability reporting) and a CODEOWNERS
  file.

### Changed

- rclone now installs from its own official GitHub release
  (checksum-verified against its published `SHA256SUMS`) instead of
  Alpine's `apk` package, which lagged upstream and carried 53 CVEs
  baked into its bundled Go dependencies - cut the full image's
  vulnerability count from 57 to 15.
- Bumped the Docker base image from `python:3.12-alpine` to
  `python:3.14-alpine`, every Python dependency floor (croniter,
  cryptography, waitress, argon2-cffi, requests) past known CVEs, and
  every pinned GitHub Action past GitHub's Node 20 deprecation.

### Security

- Made the GitHub repository public, protected by a repository ruleset
  on `main`: pull requests required, one approval from a CODEOWNERS
  reviewer, the CI check must pass and be up to date with `main`, and
  no force-pushes or branch deletion.
- Enabled secret scanning and push protection.

## [0.9.0-beta] - 2026-09-01

### Added

- Added a footer version check against GitHub's latest release, showing
  an "Update Available" indicator when a newer version is out.
- Added a README table of contents linking every section, and completed
  the Environment variables reference to cover every env var the code
  actually reads (adding `TZ`, `LOG_LEVEL`, and five previously-
  undocumented file-location overrides), plus an update to the Restoring
  section for recent restore-tab changes.

### Changed

- Updated the tagline from "Secure your Arrs" to "Backup your Arrs" to
  more accurately describe the tool.
- Deduplicated repeated logic across the codebase: a shared parameterized
  helper for `enabled_apps()`/`enabled_destinations()`, shared lock/status/
  thread machinery for backup and restore runs, a shared JS pattern for
  test buttons and status polling, a single app-name-to-restore-action
  dispatch used by both the CLI and the web UI, and consolidated repeated
  Bazarr/Tautulli/SABnzbd explanatory comments and constants.
- Fixed a redundant per-app retention loop (now one `rclone` delete call
  per destination, which also fixes disabled apps' old backups never
  being pruned) and a couple of other minor inefficiencies (an
  unnecessary `rclone config dump` call, copying instead of moving a
  backup file about to be deleted anyway).

### Fixed

- Fixed the Overview page's empty-state message wrapping oddly in a wide
  window, and tightened the setup screen's intro text into two shorter
  paragraphs.

### Security

- Stopped secrets and API keys from leaking through error messages and
  cookies: redacted client secrets/tokens/passwords out of rclone error
  text surfaced in the UI and logs, sanitized Bazarr/Profilarr backup
  filenames before using them in a local path join, stopped Tautulli's
  raw HTTP error (which embedded the API key in its URL) from escaping,
  added an opt-in `BACKUPARR_FORCE_HTTPS` env var for secure session
  cookies, and bumped the Flask/waitress version floors past known CVEs.

## [0.1.0-alpha] - 2026-08-24

### Added

- Initial release: scheduled config/database backups for Radarr, Sonarr,
  Bazarr, Prowlarr, Tdarr, and SABnzbd via each app's own API, uploaded to
  Google Drive via rclone, configured entirely from a Flask + waitress
  web UI with a CLI restore fallback for disaster recovery.
- Added Profilarr (backup-only - Profilarr sanitizes secrets out of its
  own backups and has no restore API) and Tautulli (backup + restore) as
  backed-up services, each with an architecture-diagram entry and a
  README note on its own quirks.
- Added a multi-destination backend, replacing the single rclone remote:
  Local storage and Google Drive (in-app OAuth, `drive.file` scope) at
  first, then OneDrive (via rclone's own built-in OAuth app, personal
  accounts only, after Microsoft's app-registration restrictions ruled
  out a Backuparr-hosted Azure flow) - each with its own Settings card,
  setup guide modal, and Google Picker / `rclone authorize` connection
  flow. Dropbox and a Seerr app card are shown as "coming soon"
  placeholders for visibility.
- Added an Overview landing page (enabled services, destinations,
  schedule, retention, and a per-app status card with a download-latest
  link), a light/dark theme toggle, an unsaved-changes guard on Settings,
  and delete/filter/download actions on History rows.
- Redesigned Settings into collapsible per-app cards with icons and a
  single sticky save toolbar; added a Daily/Weekly/Every-N-hours schedule
  picker, with raw cron syntax kept behind an "Advanced" toggle.
- Added a version footer, backed by a new top-level `VERSION` file.
- Added a live progress bar, spinner, and cancel button to backup runs,
  plus a restore-target override and live per-step progress on the
  Restore tab.
- Added notification support for Discord, Slack, Telegram, and Gotify
  webhook shapes in `notify_url` (alongside the existing ntfy.sh/generic
  case), a Test button for it, and per-app checklist-formatted
  run-completion messages.
- Added an AGPL-3.0 LICENSE, a README architecture diagram, and bug
  report / feature request issue templates.
- Added a Dockerfile `HEALTHCHECK` and a `.dockerignore`.

### Changed

- Rebranded the project from arr-backup to Backuparr across the UI,
  Docker assets, and internal env vars/volume paths.
- Removed the `WEBUI_USERNAME`/`WEBUI_PASSWORD` Basic Auth and
  `RUN_ON_START` env vars, both superseded by the new login system and
  the Run tab's manual trigger.
- Lowered the default backup retention from 14 to 7 days.
- Sped up Overview/History loading by listing each destination with one
  recursive `rclone lsjson` call instead of one call per app.
- Replaced raw `requests` exception text with clean, human-readable
  connection-failure messages across Test Connection, backup runs, and
  (in a later pass) the remaining restore and OAuth routes.
- Polished the UI: increased the base font size and scaled the whole
  stylesheet proportionally, aligned and bolded the Overview stat labels,
  centered the Destinations icon row, and fixed Run/History cards
  shrinking to their own content width instead of filling the page.
- Trimmed verbose, narrative-style code comments and README rationale
  down to concise reference content ahead of public posting.

### Fixed

- Fixed `rclone_util.lsf()` returning a 500 instead of an empty list for
  apps with no backups yet.
- Fixed scheduled backups never actually running - `crond` was started in
  a way that left it as a permanent zombie process - then replaced
  cron-based scheduling entirely with an in-process scheduler thread
  after finding cron also wouldn't hot-reload a schedule changed at
  runtime.
- Fixed Zip-Slip protection in restore extraction that had silently never
  worked (`zipfile.extractall` has no `filter=` parameter, unlike
  `tarfile`), breaking every Tdarr/SABnzbd/Tautulli restore until
  replaced with manual member-path validation.
- Fixed a batch of restore bugs found while exercising each connector
  end-to-end: Radarr/Sonarr/Prowlarr restores silently never applying
  (the required app restart was never triggered), SABnzbd restoring
  against the wrong API path and self-locking-out by overwriting its own
  API key mid-restore, Tautulli's database-import restore being
  unreachable due to an upstream Tautulli API bug (now handled as
  best-effort), and Bazarr restore failing on an incompatible filename, a
  truncated-download race, and a false failure on its
  restart-drops-the-connection response.
- Fixed a logging bug where per-app connector warnings never reached the
  Run & Status log or `backup.log`.
- Fixed assorted stale README claims and setup-screen instructions that
  had drifted from the current code (OneDrive's actual connection flow,
  the old "delete auth.json" recovery hint, encryption-at-rest coverage),
  and a broken link in the OneDrive setup guide.

### Security

- Required login by default via a first-run admin setup screen and
  session-based auth, replacing opt-in HTTP Basic Auth; later switched
  password hashing from scrypt to Argon2id, and replaced the "delete
  auth.json" recovery instructions with an in-app Reset flow that clears
  all local secrets and backups.
- Encrypted secrets at rest: app API keys and other secrets in
  `config.json` via Fernet, and `rclone.conf`'s mirrored OAuth tokens/
  client secrets via rclone's own built-in config encryption.
- Fixed a path-traversal vulnerability in restore file selection and a
  Zip-Slip vulnerability in zip extraction.
- Added login rate limiting (exponential backoff after repeated failures)
  and basic security headers (`X-Frame-Options`, `X-Content-Type-Options`,
  `Referrer-Policy`).
- Switched the container to run as a non-root user, resolved via
  `PUID`/`PGID` at startup.
- Documented that `/api/reset` is intentionally reachable without a
  session (it's the account-recovery path), and removed dead code
  surfaced during the security review.
