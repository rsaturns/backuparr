---
title: Settings
nav_order: 8
---

# Settings

The **Settings** tab holds, from top to bottom:

| Section | What it holds |
|---|---|
| **Apps** | A card per app, grouped by category (Media Management, Downloaders, Media Servers, ...). See [App cards](#app-cards) and [Apps](apps/index.md). |
| **Destinations** | A card per destination: see [Destinations](destinations.md). Each card can set its own [retention](backups.md#retention). Click its heading to fold it. |
| **Schedule & Notifications** | The default retention, the schedule and the [Notify URL](notifications.md). Under each retention field, a line says [how much room](backups.md#how-much-room-backups-need) its backups need. |
| **Service Authentication** | Headers for apps behind a login proxy: see [below](#service-authentication-headers). |
| **Restore Backuparr** | See [Restoring Backuparr itself](restoring.md#restoring-backuparr-itself). |

App, destination and schedule changes apply when you click **Save settings**.

## App cards

- **Setting one up:** switch the app on, enter its URL and API key, and click
  **Test connection**. The **?** next to the app's name opens its page in
  these docs, at **Setting it up**: where its key comes from and what else it
  needs.
- **[Custom folder](apps/custom-folder.md)** has a name and a folder instead of a
  URL and key, for an app that has no card.
- **Encrypt backup** is on unless you turn it off (see
  [Encrypted backups](security.md#encrypted-backups)).
- **Categories:** click one to open or close it. Its header counts the enabled
  apps, with a dot that turns red when one of them failed its last backup.
- **A category starts closed** and opens once one of its apps is set up. After
  that it stays as you left it, in this browser.
- **Within a category,** enabled apps come first.
- **Backuparr's own card** starts the **Server** category: its switch turns
  [Backuparr's own backup](security.md#backuparrs-own-backup) on or off.

## Prowlarr discovery

Optional. Enter Prowlarr's URL and API key on its card and click **Discover
services**. Backuparr fills in the Radarr, Sonarr, Lidarr, Whisparr,
LazyLibrarian, SABnzbd and NZBGet that Prowlarr knows, and lets you choose
when there are several. Add extra Radarr, Sonarr, Lidarr and Whisparr
instances with **Add as instance**.

- **Only empty fields are filled,** and nothing is saved until you save.
- **Keys and passwords:** Prowlarr masks API keys and NZBGet's password, so
  Backuparr reads them from a temporary Prowlarr backup, which it then
  deletes. With Prowlarr on PostgreSQL, or a login proxy blocking `/backup/`,
  only the URLs are filled in.
- **Prowlarr's own login:** if Prowlarr asks for one, the card shows its
  username and password. Fill them in and discover again.
- **The URLs** are the ones Prowlarr uses; **Test connection** confirms
  Backuparr can reach them.
- **Other fields,** such as LazyLibrarian's data folder, are entered by hand.

## More than one instance

These apps can each run more than once: Radarr, Sonarr, Lidarr, Whisparr,
Bookshelf, Pi-hole, OPNsense, pfSense, UniFi, Immich, Dispatcharr, Home
Assistant, Unraid, Synology DSM, QNAP QuTS hero, Reactive Resume, Mealie,
Stirling-PDF, Portainer, TrueNAS, AdGuard Home, Technitium DNS Server,
Audiobookshelf, Jellystat and LiteLLM. So can [Custom
folder](apps/custom-folder.md). Each Dispatcharr instance has its own Data folder, each AdGuard Home
instance its own Backup method and folders, and each Reactive Resume
instance backs up one account.

Click **Add another** under the app's card, there once the app is switched on,
and name the instance, such as `4K` or `Anime`. Each instance has its own
settings, backups, History and Restore entry, and can get its own
[authentication headers](#service-authentication-headers).

- **The name** also sets the instance's backup folder and archive names: `4K`
  gives `radarr-4k/radarr-4k_<date>_<time>.zip.enc`. Renaming it later keeps
  the folder.
- **Removing an instance** keeps its backups: they stay in History, and
  retention keeps the newest.
- **Up to 10 extra instances** per app.

## Trusting a certificate

Firewalls, NAS and other appliances often serve HTTPS with a self-signed
certificate, which Backuparr refuses until you trust it on the app's card.
OPNsense, pfSense, UniFi, Unraid, Synology DSM, QNAP QuTS hero, Home
Assistant, Bitwarden, GitLab, Reactive Resume, Mealie, Stirling-PDF,
Portainer, TrueNAS, AdGuard Home, Technitium DNS Server, Audiobookshelf,
Jellystat and LiteLLM can be trusted this way.

1. Click **Test connection**. It says the certificate isn't trusted and shows
   it: its name and expiry, and its SHA-256 fingerprint when you point at the
   **?** next to SHA-256 (or tap it).
2. Compare the fingerprint with the one the app shows; its page here says
   where.
3. If they match, click **Trust**, then **Save**. From then on Backuparr
   accepts only that certificate.

{% include screenshot.html name="opnsense-certificate" alt="OPNsense card: Test connection says the certificate isn't trusted, the ? next to SHA-256 shows its fingerprint in four rows, and a Trust button below" %}

**If the certificate changes** (the app made a new one, or you replaced it):

- Backups stop with "...certificate changed. Check it and trust the new one to
  resume backups." Nothing is sent to the app until then.
- The failure on the Overview and in Run & Status links to the card. **Test
  connection** shows the new certificate next to the one trusted until now.
- **Trust**, then **Save**, resumes backups.

{: .note }
A certificate from a trusted CA, such as Let's Encrypt, is checked as usual
and needs no trusting.

## Service authentication headers

For apps behind an authenticating reverse proxy, add headers under **Settings
→ Service Authentication**.

- **Where they go:** with every request to the apps - tests, discovery,
  backups and restores - but never to cloud destinations, OAuth providers or
  notification webhooks, nor over a certificate you trust for one restore only
  (Portainer, Technitium DNS Server and TrueNAS).
- **Values** are encrypted like API keys.
- **Which apps:** a header goes to **all apps** unless you open **Apps** under
  it and pick some. One header name can be used on several rows, as long as no
  app gets it twice.
- **The app's own authentication wins** over a header of the same name -
  NZBGet's `Authorization`, Jellyfin's `Authorization: MediaBrowser`. Use
  another header name (such as `Proxy-Authorization`) for the proxy.
- **Cookies:** a configured `Cookie` is added alongside the app's cookies; a
  cookie the app already set wins.
- **Redirects:** requests to an app with headers must stay on its configured
  scheme, host and port, redirects included, so use its final URL.
  `BACKUPARR_ALLOW_CROSS_HOST_REDIRECTS` doesn't override this.
- **HTTP 401 and 403:** when an app answers with one and headers are set, the
  error also points here: a proxy refusing a request looks the same as the app
  refusing a wrong API key.
- **Generate Basic authentication** turns a username and password into a
  `Basic …` value for the header you choose, in your browser; only the header
  is saved.

{: .note }
If the API and backup downloads have different access rules, run a backup as
well as **Test connection**.
