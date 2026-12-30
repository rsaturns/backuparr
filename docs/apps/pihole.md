---
title: Pi-hole
parent: Apps
nav_order: 19
---

# Pi-hole

Pi-hole v6 or newer is backed up over its API with Teleporter, the same
archive as Pi-hole's **Settings > Teleporter > Export**. No folder is mounted.

## Setting it up

Pi-hole's card needs an app password, and Pi-hole must let app passwords use
Teleporter:

1. In Pi-hole, switch Settings to **Expert** (the toggle at the top of any
   Settings page).
2. **Settings > Web interface / API > Configure app password**: click
   **Enable new app password** and copy it. Pi-hole shows it only once.
3. **Settings > All settings > Webserver and API**: turn on
   [`webserver.api.app_sudo`](https://docs.pi-hole.net/ftldns/configfile/#app_sudo),
   then **Save & Apply**. With Docker you can set
   `FTLCONF_webserver_api_app_sudo: "true"` in its environment instead.
4. On Backuparr's Pi-hole card, enter the URL (for example
   `http://192.168.1.2`, without `/admin`) and the app password, then
   **Test connection**.

Good to know:

- **Use `http://`.** Pi-hole's own `https://` certificate is self-signed,
  which Backuparr refuses.
- **No 2FA code:** an app password never asks for one.
- **No API session used up:** each backup signs in, exports, and logs out
  again.
- **For a second Pi-hole,** use **Add instance** on the card.

## What's in a backup

| What | In the backup |
|---|---|
| Pi-hole's settings (`pihole.toml`), local DNS records included | Yes |
| Adlists, allowed and denied domains, groups and clients | Yes |
| DHCP leases | Yes |
| The domains downloaded from adlists | No: Pi-hole fetches them again on its next gravity update (**Tools > Update Gravity** runs one now) |

The archive holds Pi-hole's password hashes and 2FA secret, so its backups are
always encrypted.

## Restoring

A restore replaces Pi-hole's settings with the backup's, including its web
password, app password and 2FA. Settings forced by an environment variable
(`FTLCONF_...`) stay as they are. Pi-hole restarts to apply the backup, which
takes a second or two. Backuparr then signs in again and tells you if:

- **The app password on the card no longer works,** because the backup
  brought back the app password it was made with. Put that one on the card,
  or make a new one in Pi-hole.
- **The backup turned `webserver.api.app_sudo` off,** so backups would fail.
  Turn it on again.

{: .note }
You can restore one Pi-hole's backup onto another, for example to rebuild a
secondary from the primary. It brings everything across, including the
primary's passwords and its DHCP settings.

The [version check](../restoring.md#the-version-check) compares Pi-hole's FTL
version, which is shown at the bottom of Pi-hole's web page (for example
`FTL v6.8`).

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. In Pi-hole, open **Settings > Teleporter**.
3. Under **Import previously exported configuration**, pick the `.zip` and
   import it.
