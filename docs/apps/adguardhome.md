---
title: AdGuard Home
parent: Apps
nav_order: 1
---

# AdGuard Home

AdGuard Home has no backup or export of its own, so Backuparr backs it up one
of two ways, chosen on its card as the **Backup method**:

| Backup method | For | What it holds |
|---|---|---|
| **Mounted folders** (the default) | AdGuard Home in Docker beside Backuparr | Everything: its settings file, users, DHCP leases and filter lists, as [AdGuard's own update guide](https://adguard-dns.io/kb/adguard-home/faq/#manual-update) copies them |
| **API (settings only)** | AdGuard Home on another machine, such as a Raspberry Pi or a router | Only the settings its API returns: no users, TLS or settings only its file has |

A backup is only restored the way it was made: the Restore tab refuses the
other kind and says which **Backup method** to choose.

| | Mounted folders | API (settings only) |
|---|---|---|
| Oldest version | v0.107.29 | v0.107.68 |
| Tested on | v0.107.29 and v1.0.2 | v0.107.68 and v1.0.2 |

{: .important }
**Use v1.0.2 or newer.** It fixes a crash that one DNS query from anywhere
could cause
([GHSA-8xv2-p3c9-j63f](https://github.com/AdguardTeam/golibs/security/advisories/GHSA-8xv2-p3c9-j63f)).
Older releases also have a login bypass, fixed in v0.107.73
([GHSA-5fg6-wrq4-w5gh](https://github.com/AdguardTeam/AdGuardHome/security/advisories/GHSA-5fg6-wrq4-w5gh)),
and two smaller fixes in v0.107.75 and v0.107.76
([GHSA-xgx4-4h9w-53pv](https://github.com/AdguardTeam/AdGuardHome/security/advisories/GHSA-xgx4-4h9w-53pv),
[GHSA-73vv-3434-p64c](https://github.com/AdguardTeam/AdGuardHome/security/advisories/GHSA-73vv-3434-p64c)).

## Setting it up

Both methods sign in with an **AdGuard Home login**. AdGuard Home has no API
keys or roles, so any of its users can change every setting.

1. Add a user just for Backuparr. AdGuard Home adds users only in
   `AdGuardHome.yaml`: stop it, add a `name` and a bcrypt `password` hash under
   `users:` as AdGuard's [password
   reset](https://adguard-dns.io/kb/adguard-home/configuration/#password-reset)
   shows, then start it again. Your own login works too.
2. On Backuparr's AdGuard Home card, enter its URL (for example
   `http://adguardhome`), the username and the password.
3. Choose the **Backup method**, then follow its steps below.

### Mounted folders

AdGuard Home's Docker image keeps its files in two folders,
`/opt/adguardhome/conf` and `/opt/adguardhome/work`
([AdGuard Home in Docker](https://adguard-dns.io/kb/adguard-home/docker/)).
Backuparr reads both, so AdGuard Home must run as Backuparr's user.

1. Set AdGuard Home up as usual first: it won't do its first start as another
   user.
2. Stop it, and give both folders to Backuparr's `PUID` and `PGID` (here
   `1000:1000`): `sudo chown -R 1000:1000 /opt/adguardhome/conf /opt/adguardhome/work`.
3. Add `user: "1000:1000"` to AdGuard Home's service and start it again
   ([running without
   superuser](https://adguard-dns.io/kb/adguard-home/getting-started/#running-without-superuser)).
   The image can still use port 53.
4. Mount both folders into Backuparr, by the same host paths AdGuard Home
   uses:

   ```yaml
       volumes:
         - /opt/adguardhome/conf:/mnt/adguardhome/conf:ro   # drop :ro to restore from the web UI
         - /opt/adguardhome/work:/mnt/adguardhome/work:ro
   ```

5. Set **Config folder** to `/mnt/adguardhome/conf` and **Work folder** to
   `/mnt/adguardhome/work`. An install that keeps both in one folder, such as
   `/opt/AdGuardHome`, has both point at it.
6. Click **Test connection**.

{: .warning }
**Don't change its user while its DHCP server is on.** AdGuard Home's DHCP
server doesn't work as another user than root: it says DHCP is on, and only
its log shows it isn't. Folder backups and restores don't support DHCP for
now, so Test connection and backups refuse while it's on. Use the API method
instead, or set up DHCP somewhere else.

### API (settings only)

1. Make sure AdGuard Home's web address is reachable from Backuparr.
2. Choose **API (settings only)**: no folders are needed.
3. Click **Test connection**.

Good to know:

- **The login is tried once.** AdGuard Home blocks an address for 15 minutes
  after 5 wrong logins, and then refuses even the right one. Backuparr never
  retries a refused login; check the username and password, and wait out a
  block before testing again.
- **Behind a reverse proxy,** AdGuard Home counts the proxy's address, so a
  block stops everyone signing in through that proxy.
- **Use HTTPS when you can:** the login can change every setting. With a
  self-signed certificate, click **Test connection**, check it and click
  **Trust** ([Trusting a certificate](../settings.md#trusting-a-certificate)).
  HTTP works too ([Encryption](https://adguard-dns.io/kb/adguard-home/encryption/)).
- **Redirect to HTTPS:** with AdGuard Home's "redirect to HTTPS" on, use its
  `https://` address. Backuparr doesn't follow the redirect, as it would drop
  the login.
- **A second AdGuard Home,** kept in step with adguardhome-sync for example:
  use **Add another AdGuard Home** on the card. Each instance has its own
  login, method and folders.
- **A run changes nothing in AdGuard Home,** which keeps no backups of its
  own.
- **The AdGuard Home app for Home Assistant** is in Home Assistant's own
  backup, which Backuparr already takes, with **Apps** set to include it:
  see [Home Assistant](homeassistant.md).

### What Test connection says

| Message | What to do |
|---|---|
| AdGuard Home refused the login | Check the username and password. Too many wrong ones block Backuparr's address for a while, even for the right login |
| AdGuard Home redirects to HTTPS | Use its `https://` address as the URL |
| Too old for folder (or API) backups | Update AdGuard Home to the version it names |
| Backuparr can't read AdGuard Home's files | Run AdGuard Home as the user it names, Backuparr's `PUID:PGID` (steps 2-3 above) |
| The AdGuard Home at this URL isn't using the Work folder | The folder is an old copy, another install's, or mounted by another host path than AdGuard Home's container uses. On Unraid, mount the same `/mnt/user/...` or `/mnt/cache/...` path as AdGuard Home, not the other or a disk path |
| AdGuard Home's DHCP server is on | Folder backups don't support it yet: use the API method |
| Backuparr can't write its files | Backups work; mount both folders read-write to restore |

The Work folder check uses the lock AdGuard Home holds on `data/sessions.db`
while it runs. That lock is only seen through the path AdGuard Home uses, so a
folder mounted by another path is refused, even when it's the same folder.

## What's in a backup

| What | In the backup |
|---|---|
| `AdGuardHome.yaml`: users and their password hashes, DNS settings, filter lists and rules, clients, rewrites, DHCP settings, TLS | Folder backups: Yes. API backups: the settings its API returns, without users, TLS or settings only the file has |
| DHCP leases (`data/leases.json`) | Folder backups: Yes. API backups: static leases only |
| The downloaded filter lists (`data/filters`) | Folder backups: Yes, so they block as soon as AdGuard Home starts after a restore. API backups: No, only the lists' addresses |
| Local filter files (`userfilters`) | Folder backups: Yes. API backups: No |
| The query log and statistics | Only with **Include query log and statistics** on (folder backups) |
| Sign-ins (`data/sessions.db`) | No: a restore never brings old sign-ins back |

Backups are always encrypted with your
[encryption key](../security.md#your-encryption-key): a folder backup holds
every user's password hash, a pasted-in TLS private key and any proxy login,
and both kinds can hold private tokens in the addresses of DNS servers and
filter lists.

- **Include query log and statistics** is off by default, as the query log
  can be large. The query log is copied up to its last full line. If
  `stats.db` keeps changing while it's copied, it's left out with a warning
  and the rest is backed up.
- **Large filter lists** make folder backups bigger.

## Restoring

Only backups Backuparr recorded when it made them are restored, and onto the
exact AdGuard Home version they came from: a refusal names the version to
install ([The version check](../restoring.md#the-version-check)).

### A folder backup

{: .warning }
**Stop AdGuard Home first:** the restore is refused while it's running.
Devices that only use it for DNS have none until you start it again.

1. Install the backup's exact version. For a new install, set it up and start
   it first, so its version can be checked.
2. Pick the backup on the Restore tab while AdGuard Home still runs: its
   version is checked then, and the restore is refused if its DHCP server is
   on there, as the restored settings would turn it off.
3. Stop AdGuard Home, then click **Restore** within 6 hours.
4. Start AdGuard Home, then click **Test connection**: the login must be a
   user in the restored settings.

Backuparr checks that AdGuard Home doesn't answer at its URL and that nothing
holds `data/sessions.db` before it writes anything, and refuses links.

- **Restored files** are written at `0600`, AdGuard Home's own mode, where
  Backuparr can. Files the backup doesn't have are left alone.
- **A new install's own login** stops working: use a user from the backup.
- **Restore to a different target:** enter the other AdGuard Home's URL,
  login and both folders. They're used for that restore only.
- **On another server,** AdGuard Home won't start until the web and DNS
  addresses in `AdGuardHome.yaml` (`http: address:` and `dns: bind_hosts:`)
  are ones that server has. With it stopped, change them, for example to
  `0.0.0.0`
  ([the configuration file](https://adguard-dns.io/kb/adguard-home/configuration/#configuration-file)).

**To restore by hand** (also under **Manual restore** on the Restore tab):

1. Install and set up the backup's exact version.
2. Download the backup (it comes back decrypted) and unzip it.
3. Stop AdGuard Home.
4. Copy `AdGuardHome.yaml` into its config folder, and `data` and
   `userfilters` (if included) into its work folder. Anything not in the
   backup stays.
5. Set the copied files' owner to the user AdGuard Home runs as.
6. On another server, check its web and DNS addresses in `AdGuardHome.yaml`.
7. Start AdGuard Home.

### An API backup

{: .warning }
**It replaces AdGuard Home's settings while it runs.** The backup's replace
the current ones, and filter lists, rules, rewrites, clients and static
leases that aren't in the backup are removed. Changes affect your network
straight away and can't be undone.

- **Not changed:** users and passwords, so the card's login still works;
  TLS, which you set up by hand on a new install
  ([Encryption](https://adguard-dns.io/kb/adguard-home/encryption/));
  settings only its file has; and the web interface's language, when the
  backup's follows the browser, which its API can't set.
- **A list that can't be added** (AdGuard Home can't download or read it,
  even if it's turned off) is skipped, and the restore names it at the end.
- **If it stops partway** (another refused change, or a lost connection),
  some settings may already have changed: run it again. Running it again is
  safe.
- **DHCP is never turned on.** If it's already on there, the backup's DHCP
  settings and static leases are skipped. Otherwise they're restored with
  DHCP off: check the network interface, then turn DHCP on. AdGuard Home on
  Windows has no DHCP server, so its backups hold no DHCP settings, and a
  restore onto it skips them.
- **Protection** paused when the backup was made comes back on; turned off
  with no time limit, it stays off.
- **Restore to a different target:** enter the other AdGuard Home's URL and
  login, used for that restore only.

AdGuard Home can't import the backup itself. To enter its settings by hand,
download it from History (it comes back decrypted): it's a JSON file, one
section per AdGuard Home settings page, that opens in any text editor.

## Not covered

| Backup method | Not covered |
|---|---|
| Mounted folders | AdGuard Home with its DHCP server on, for now; certificate, key and DNSCrypt files given by a path outside the two folders; local filter files outside `userfilters`; a query log or statistics folder moved outside the work folder (`dir_path`); sign-ins |
| API (settings only) | Users and their passwords; TLS, with its certificates and keys; local filter files; leases given to devices (only static leases are covered); the query log and statistics; settings only its file has, such as its sign-in limits, trusted proxies, proxy for its own requests, DNS64, cache sizes and logging |
