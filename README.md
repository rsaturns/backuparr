<div align="center">

<a href="https://backuparr.com"><img src="webui/static/logo.png" alt="Backuparr logo" width="160"></a>

# Backuparr

**Everything you host, backed up.**

Scheduled backups of the apps you host, sent to every destination you enable.

<a href="https://github.com/rsaturns/backuparr/releases/latest"><img src="https://img.shields.io/github/v/release/rsaturns/backuparr?style=for-the-badge&labelColor=1c1f26&label=Release&color=2a56db" alt="Latest release"></a>
<a href="#star-history"><img src="https://img.shields.io/github/stars/rsaturns/backuparr?style=for-the-badge&labelColor=1c1f26&label=Stars&color=265a89" alt="GitHub stars"></a>
<a href="LICENSE"><img src="https://img.shields.io/github/license/rsaturns/backuparr?style=for-the-badge&labelColor=1c1f26&label=License&color=123e6c" alt="License: AGPL-3.0"></a>
<a href="https://buymeacoffee.com/rsaturns"><img src="https://img.shields.io/badge/Sponsor-Buy_Me_a_Coffee-d4b97f?style=for-the-badge&labelColor=1c1f26&logo=buymeacoffee&logoColor=white" alt="Sponsor: Buy Me a Coffee"></a>

[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/17050/badge)](https://www.bestpractices.dev/projects/17050)
[![OpenSSF Baseline](https://www.bestpractices.dev/projects/17050/baseline)](https://www.bestpractices.dev/projects/17050)

**[Website](https://backuparr.com)** &nbsp;·&nbsp; **[Documentation](https://docs.backuparr.com/)** &nbsp;·&nbsp; [Quick start](#quick-start) &nbsp;·&nbsp; [Screenshots](#screenshots) &nbsp;·&nbsp; [Features](#features) &nbsp;·&nbsp; [Changelog](CHANGELOG.md)

</div>

> [!NOTE]
> **AI disclosure:** This project was built with substantial assistance
> from Claude (Anthropic) - code, documentation, and commit history
> included. Reviewed and maintained by a human.

<div align="center">

If you like Backuparr, give it a ⭐ star - it helps the project grow.

<a href="docs/screenshots/overview.png"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/overview-dark.png"><img src="docs/screenshots/overview.png" alt="Overview tab: enabled services, destinations, schedule, retention, what each run uploads and the storage each destination needs beside what's used and free, a line saying all 39 backups succeeded, and each app's last backup" width="900"></picture></a>

</div>

## What it backs up

| Category | Apps |
|---|---|
| **Media Management** | <a href="https://docs.backuparr.com/apps/servarr/"><kbd><img src="webui/static/icons/radarr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Radarr</kbd></a> <a href="https://docs.backuparr.com/apps/servarr/"><kbd><img src="webui/static/icons/sonarr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Sonarr</kbd></a> <a href="https://docs.backuparr.com/apps/servarr/"><kbd><img src="webui/static/icons/lidarr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Lidarr</kbd></a> <a href="https://docs.backuparr.com/apps/whisparr/"><kbd><img src="webui/static/icons/whisparr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Whisparr</kbd></a> <a href="https://docs.backuparr.com/apps/bookshelf/"><kbd><img src="webui/static/icons/bookshelf.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Bookshelf</kbd></a> <a href="https://docs.backuparr.com/apps/servarr/"><kbd><img src="webui/static/icons/prowlarr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Prowlarr</kbd></a> <a href="https://docs.backuparr.com/apps/profilarr/"><kbd><img src="webui/static/icons/profilarr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Profilarr</kbd></a> <a href="https://docs.backuparr.com/apps/bazarr/"><kbd><img src="webui/static/icons/bazarr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Bazarr</kbd></a> <a href="https://docs.backuparr.com/apps/tdarr/"><kbd><img src="webui/static/icons/tdarr.png" alt="" width="20" height="20" align="absmiddle">&nbsp;Tdarr</kbd></a> <a href="https://docs.backuparr.com/apps/lazylibrarian/"><kbd><img src="webui/static/icons/lazylibrarian.png" alt="" width="20" height="20" align="absmiddle">&nbsp;LazyLibrarian</kbd></a> |
| **Downloaders** | <a href="https://docs.backuparr.com/apps/sabnzbd/"><kbd><img src="webui/static/icons/sabnzbd.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;SABnzbd</kbd></a> <a href="https://docs.backuparr.com/apps/nzbget/"><kbd><img src="webui/static/icons/nzbget.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;NZBGet</kbd></a> |
| **Media Servers** | <a href="https://docs.backuparr.com/apps/tautulli/"><kbd><img src="webui/static/icons/tautulli.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Tautulli</kbd></a> <a href="https://docs.backuparr.com/apps/jellyfin/"><kbd><img src="webui/static/icons/jellyfin.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Jellyfin</kbd></a> <a href="https://docs.backuparr.com/apps/emby/"><kbd><img src="webui/static/icons/emby.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Emby</kbd></a> <a href="https://docs.backuparr.com/apps/plex/"><kbd><img src="webui/static/icons/plex.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Plex</kbd></a> <a href="https://docs.backuparr.com/apps/seerr/"><kbd><img src="webui/static/icons/seerr.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Seerr</kbd></a> <a href="https://docs.backuparr.com/apps/immich/"><kbd><img src="webui/static/icons/immich.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Immich</kbd></a> <a href="https://docs.backuparr.com/apps/dispatcharr/"><kbd><picture><source media="(prefers-color-scheme: dark)" srcset="webui/static/icons/dispatcharr-light.svg"><img src="webui/static/icons/dispatcharr.svg" alt="" width="20" height="20" align="absmiddle"></picture>&nbsp;Dispatcharr</kbd></a> <a href="https://docs.backuparr.com/apps/audiobookshelf/"><kbd><img src="webui/static/icons/audiobookshelf.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Audiobookshelf</kbd></a> <a href="https://docs.backuparr.com/apps/navidrome/"><kbd><img src="webui/static/icons/navidrome.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Navidrome</kbd></a> <a href="https://docs.backuparr.com/apps/jellystat/"><kbd><img src="webui/static/icons/jellystat.png" alt="" width="20" height="20" align="absmiddle">&nbsp;Jellystat</kbd></a> |
| **Network** | <a href="https://docs.backuparr.com/apps/adguardhome/"><kbd><img src="webui/static/icons/adguard-home.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;AdGuard&nbsp;Home</kbd></a> <a href="https://docs.backuparr.com/apps/technitium/"><kbd><img src="webui/static/icons/technitium.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Technitium&nbsp;DNS&nbsp;Server</kbd></a> <a href="https://docs.backuparr.com/apps/pihole/"><kbd><img src="webui/static/icons/pi-hole.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Pi-hole</kbd></a> <a href="https://docs.backuparr.com/apps/opnsense/"><kbd><img src="webui/static/icons/opnsense.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;OPNsense</kbd></a> <a href="https://docs.backuparr.com/apps/pfsense/"><kbd><img src="webui/static/icons/pfsense.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;pfSense</kbd></a> <a href="https://docs.backuparr.com/apps/unifi/"><kbd><img src="webui/static/icons/ubiquiti-unifi.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;UniFi</kbd></a> |
| **Security** | <a href="https://docs.backuparr.com/apps/bitwarden/"><kbd><img src="webui/static/icons/bitwarden.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Bitwarden</kbd></a> <a href="https://docs.backuparr.com/apps/vaultwarden/"><kbd><picture><source media="(prefers-color-scheme: dark)" srcset="webui/static/icons/vaultwarden-light.svg"><img src="webui/static/icons/vaultwarden.svg" alt="" width="20" height="20" align="absmiddle"></picture>&nbsp;Vaultwarden</kbd></a> |
| **Home Automation** | <a href="https://docs.backuparr.com/apps/homeassistant/"><kbd><img src="webui/static/icons/home-assistant.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Home&nbsp;Assistant</kbd></a> |
| **Productivity** | <a href="https://docs.backuparr.com/apps/gitlab/"><kbd><img src="webui/static/icons/gitlab.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;GitLab</kbd></a> <a href="https://docs.backuparr.com/apps/mealie/"><kbd><img src="webui/static/icons/mealie.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Mealie</kbd></a> <a href="https://docs.backuparr.com/apps/reactive-resume/"><kbd><picture><source media="(prefers-color-scheme: dark)" srcset="webui/static/icons/reactive-resume-light.svg"><img src="webui/static/icons/reactive-resume.svg" alt="" width="20" height="20" align="absmiddle"></picture>&nbsp;Reactive&nbsp;Resume</kbd></a> <a href="https://docs.backuparr.com/apps/stirling-pdf/"><kbd><img src="webui/static/icons/stirling-pdf.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Stirling-PDF</kbd></a> <a href="https://docs.backuparr.com/apps/silverbullet/"><kbd><img src="webui/static/icons/silverbullet.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;SilverBullet</kbd></a> |
| **Server** | <a href="https://docs.backuparr.com/apps/litellm/"><kbd><picture><source media="(prefers-color-scheme: dark)" srcset="webui/static/icons/litellm-light.svg"><img src="webui/static/icons/litellm.svg" alt="" width="20" height="20" align="absmiddle"></picture>&nbsp;LiteLLM</kbd></a> <a href="https://docs.backuparr.com/apps/portainer/"><kbd><img src="webui/static/icons/portainer.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Portainer</kbd></a> <a href="https://docs.backuparr.com/apps/qnap/"><kbd><picture><source media="(prefers-color-scheme: dark)" srcset="webui/static/icons/qnap-light.svg"><img src="webui/static/icons/qnap.svg" alt="" width="20" height="20" align="absmiddle"></picture>&nbsp;QNAP&nbsp;QuTS&nbsp;hero</kbd></a> <a href="https://docs.backuparr.com/apps/synology/"><kbd><img src="webui/static/icons/synology.png" alt="" width="20" height="20" align="absmiddle">&nbsp;Synology&nbsp;DSM</kbd></a> <a href="https://docs.backuparr.com/apps/truenas/"><kbd><img src="webui/static/icons/truenas.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;TrueNAS</kbd></a> <a href="https://docs.backuparr.com/apps/unraid/"><kbd><img src="webui/static/icons/unraid.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Unraid</kbd></a> |

Most apps are backed up through their own API or web UI; some also need
their folder mounted into Backuparr, and the PostgreSQL databases of the
Servarr apps, Bazarr, Seerr, Vaultwarden and LiteLLM are included. For any other app, a
[Custom folder](https://docs.backuparr.com/apps/custom-folder/) backs up the
folder it keeps its data in. See the
[full list of apps](https://docs.backuparr.com/apps/). How your
backups and credentials are kept safe:
[Security principles](https://docs.backuparr.com/security-principles/).

**Where backups go:** <kbd><img src="webui/static/icons/local.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Local&nbsp;Storage</kbd> <kbd><img src="webui/static/icons/google-drive.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Google&nbsp;Drive</kbd> <kbd><img src="webui/static/icons/microsoft-onedrive.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;OneDrive</kbd> <kbd><img src="webui/static/icons/dropbox.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Dropbox</kbd> <kbd><img src="webui/static/icons/proton-drive.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;Proton&nbsp;Drive</kbd> <kbd><img src="webui/static/icons/cloud-storage.svg" alt="" width="20" height="20" align="absmiddle">&nbsp;S3-compatible&nbsp;Cloud&nbsp;Storage</kbd>

## Screenshots

<table>
  <tr>
    <td width="50%" align="center"><a href="docs/screenshots/settings.png"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/settings-dark.png"><img src="docs/screenshots/settings.png" alt="Settings tab: apps grouped by category on the left, each category folding away under a header with its enabled count, Server open on Backuparr's own card, and destinations on the right, Local Storage's retention saying how many backups of each app it keeps and their size"></picture></a><br><b>Settings</b></td>
    <td width="50%" align="center"><a href="docs/screenshots/run.png"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/run-dark.png"><img src="docs/screenshots/run.png" alt="Run and Status tab: a backup in progress with its live log"></picture></a><br><b>Run &amp; Status</b></td>
  </tr>
  <tr>
    <td width="50%" align="center"><a href="docs/screenshots/history.png"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/history-dark.png"><img src="docs/screenshots/history.png" alt="History tab: each category's apps, Backuparr's own backups under Server, with each app's newest backups, their version, size and date"></picture></a><br><b>History</b></td>
    <td width="50%" align="center"><a href="docs/screenshots/restore.png"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/restore-dark.png"><img src="docs/screenshots/restore.png" alt="Restore tab: Radarr and a backup picked, with the check saying the backup is from the installed Radarr version"></picture></a><br><b>Restore</b></td>
  </tr>
</table>

## Features

Backups are encrypted with your own key by default, and most apps restore
from the web UI. Everything - apps, destinations, schedule, retention and restores - is set up
in the web UI, not env vars.

<table>
  <tr>
    <td width="50%" valign="top">
      <b>The apps you host</b><br>
      Radarr, Sonarr, SABnzbd, Plex, Jellyfin and the rest of your media stack, plus your network, passwords, smart home, photos and servers. They're all in <a href="#what-it-backs-up">What it backs up</a>.
    </td>
    <td width="50%" valign="top">
      <b>Every destination at once</b><br>
      Local Storage, Google Drive, OneDrive, Dropbox, Proton Drive and S3-compatible Cloud Storage, set up in the web UI with retention set once or per destination.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <b>Encrypted with your key</b><br>
      Before upload - always for sensitive apps such as password managers, firewalls and Home Assistant - and the image's <code>decrypt</code> command opens a backup without Backuparr.
    </td>
    <td width="50%" valign="top">
      <b>Restores from the web UI</b><br>
      For most apps, onto the app version the backup came from. Apps restored in their own UI, such as firewalls, UniFi and Unraid, get the download and the steps on the Restore tab.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <b>How much room backups need</b><br>
      What each run uploads, and the storage each destination's retention needs beside what's used and free.
    </td>
    <td width="50%" valign="top">
      <b>Secure by default</b><br>
      HTTPS on port 8991 with a certificate Backuparr makes itself, self-signed app certificates pinned rather than skipped, credentials encrypted at rest, and signed images with an SBOM. See <a href="https://docs.backuparr.com/security-principles/">Security principles</a>.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <b>At a glance</b><br>
      The Overview sums up every app's last backup, a summary after each run goes to Discord, Slack, Telegram, Gotify, ntfy or a webhook, and the <a href="https://github.com/rsaturns/ha-backuparr">Home Assistant integration</a> gives a sensor per app that turns on when its backup fails.
    </td>
    <td width="50%" valign="top">
      <b>Backs itself up</b><br>
      Backuparr's own settings, login and backup record, encrypted, restored from the setup screen on a new install.
    </td>
  </tr>
</table>

All of it is in [Features](https://docs.backuparr.com/features/).

## Quick start

### Docker

Add a `backuparr` service to the compose file that already defines your apps,
so it shares their network and can reach them by name.

```yaml
services:
  backuparr:
    image: rsaturns/backuparr:latest
    container_name: backuparr
    restart: unless-stopped
    environment:
      - TZ=America/Los_Angeles
      - PUID=1000
      - PGID=1000
    ports:
      - "8990:8990"   # HTTP
      - "8991:8991"   # HTTPS, self-signed certificate
    volumes:
      # config.json, rclone.conf, and local-destination backups.
      - /share/Container/backuparr:/config/backuparr
```

```sh
docker compose up -d
```

<details>
<summary><b>Or without Compose</b></summary>

```sh
docker run -d --name backuparr --restart unless-stopped \
  -e TZ=America/Los_Angeles -e PUID=1000 -e PGID=1000 \
  -p 8990:8990 -p 8991:8991 \
  -v /share/Container/backuparr:/config/backuparr \
  rsaturns/backuparr:latest
```

</details>

<details>
<summary><b>Platforms, tags and registries</b></summary>

- **Platforms:** published for `linux/amd64` and `linux/arm64`.
- **Tags:** `latest` is the newest full release; a beta gets only its own tag,
  so `latest` never moves to one. Pin a version (such as
  `rsaturns/backuparr:3.5.0`) to control upgrades.
- **Registries:** tags are on [Docker Hub](https://hub.docker.com/r/rsaturns/backuparr),
  and the same images are on GitHub Container Registry as
  [`ghcr.io/rsaturns/backuparr`](https://github.com/rsaturns/backuparr/pkgs/container/backuparr).

</details>

[Docker](https://docs.backuparr.com/getting-started/docker/) has the
full example, with the folders some apps need mounted and the optional
settings, and
[Build from source](https://docs.backuparr.com/getting-started/build-from-source/)
covers building the image yourself.

### Unraid

On the **Apps** tab, search for **Backuparr** and click **Install**. The
template uses the same image, with appdata in `/mnt/user/appdata/backuparr`;
fill in the folders of the apps that need one - see
[Unraid](https://docs.backuparr.com/getting-started/unraid/).

### First run

Open `https://<host>:8991` (or `http://<host>:8990`) and create the admin account on the setup screen
(or [restore Backuparr](https://docs.backuparr.com/restoring/#restoring-backuparr-itself) from its own
backup).

> [!IMPORTANT]
> Save the encryption key Backuparr then shows - you need it to restore
> Backuparr.

Then, on the **Settings** tab:

1. Switch on each app to back up, enter its URL (e.g. `http://radarr:7878` on
   the same Compose network, or `IP:port` for apps on host networking) and its
   API key, and click **Test connection**. Using Prowlarr? Set it up first and
   click **Discover services** - see [Prowlarr discovery](https://docs.backuparr.com/settings/#prowlarr-discovery).
2. Enable at least one [destination](https://docs.backuparr.com/destinations/).
3. Set retention and a schedule. Retention deletes each app's backups older
   than the number of days you set, but always keeps its newest one.
4. Click **Save settings**.

After that:

| Tab | What it does |
|---|---|
| **Run & Status** | Runs a backup now - of every app, or just one - and shows it live |
| **History** | Lists, downloads and deletes backups |
| **Restore** | Restores them |

## Documentation

| Guide | What's in it |
|---|---|
| **[Features](https://docs.backuparr.com/features/)** | Everything Backuparr does, in one list |
| **[Getting started](https://docs.backuparr.com/getting-started/)** | Docker, Unraid, building from source, the first run and updating |
| **[Apps](https://docs.backuparr.com/apps/)** | How each app is backed up and restored |
| **[Destinations](https://docs.backuparr.com/destinations/)** | Local Storage, Google Drive, OneDrive, Dropbox, Proton Drive and S3-compatible Cloud Storage |
| **[Settings](https://docs.backuparr.com/settings/)** | Prowlarr discovery, multiple instances of an app, reverse-proxy headers |
| **[Backups and history](https://docs.backuparr.com/backups/)** | Schedule, retention, run logs, History |
| **[Restoring](https://docs.backuparr.com/restoring/)** | Apps, the version check, and Backuparr itself |
| **[Login and security](https://docs.backuparr.com/security/)** | Login, HTTPS and encryption |
| **[Notifications](https://docs.backuparr.com/notifications/)** | Discord, Slack, Telegram, Gotify, ntfy and others |
| **[Home Assistant](https://docs.backuparr.com/home-assistant/)** | The [Backuparr integration](https://github.com/rsaturns/ha-backuparr) and a read-only status |
| **[Environment variables](https://docs.backuparr.com/environment-variables/)** | Plus the [configuration reference](https://docs.backuparr.com/configuration/) |

## Feedback and contributing

<table>
  <tr>
    <td><b>Found a bug?</b></td>
    <td>Open a <a href="https://github.com/rsaturns/backuparr/issues/new?template=bug_report.yml">bug report</a>.</td>
  </tr>
  <tr>
    <td><b>Want a feature or another app?</b></td>
    <td>Open a <a href="https://github.com/rsaturns/backuparr/issues/new?template=feature_request.yml">feature request</a>.</td>
  </tr>
  <tr>
    <td><b>Found a security problem?</b></td>
    <td>Don't open an issue - report it privately, as <a href="SECURITY.md">SECURITY.md</a> explains.</td>
  </tr>
  <tr>
    <td><b>No GitHub account?</b></td>
    <td>Send any of these from <a href="https://backuparr.com/report/">backuparr.com/report</a>. The maintainer reads each one first.</td>
  </tr>
  <tr>
    <td><b>Want to help?</b></td>
    <td>See <a href="CONTRIBUTING.md">CONTRIBUTING.md</a> and the <a href="CODE_OF_CONDUCT.md">Code of Conduct</a>.</td>
  </tr>
</table>

## Credits

Most app and destination icons (`webui/static/icons/`) are from the [selfh.st icon
collection](https://selfh.st/icons/) ([selfhst/icons on
GitHub](https://github.com/selfhst/icons)), licensed
[CC BY 4.0](https://github.com/selfhst/icons/blob/main/LICENSE).
The Synology DSM icon (`synology.png`) comes from [Synology](https://www.synology.com/).

Cloud Storage uses the colored S3, Backblaze, Cloudflare, and MinIO marks from
the selfh.st collection, with a light-colored MinIO stork for dark backgrounds.
The Wasabi icon uses the brand's green.
[Simple Icons artwork](https://github.com/simple-icons/simple-icons/blob/develop/icons/wasabi.svg),
[Wasabi logo](https://a-us.storyblok.com/f/1019449/300x70/28cf78e9fb/secondary-logo-full-color-rgb.svg).

The Server category's icons (`server-outline.png`, `server-filled.png`):
<a href="https://www.flaticon.com/free-icons/server" title="server icons">Server icons created by Magnific - Flaticon</a>

## License

[GNU AGPLv3](LICENSE) - if you run a modified version as a network service,
its source must be available to its users too.

<div align="center">

## Star history

Thank you for using Backuparr - it continues to grow because of awesome people like you.

[![Star History of rsaturns/backuparr](https://starhistory.link/rsaturns/backuparr.svg?theme=blue)](https://starhistory.link/rsaturns/backuparr)

</div>
