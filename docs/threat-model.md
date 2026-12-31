---
title: Threat model
nav_order: 2.6
---

# Threat model

[Security principles](security-principles.md) says how Backuparr protects
your backups and credentials. This page looks at it from the other side:
what an attacker would want, where they could come from, what stops them,
and what's left. It covers Backuparr 3.5.0 and is reviewed when a change
adds a way in, such as a new app, destination or API route.

## What's worth attacking

| What | Where it lives | Why it matters |
|---|---|---|
| Your apps' API keys and logins | `config.json`, encrypted | Control of every app Backuparr backs up |
| Cloud tokens | `rclone.conf`, encrypted | Your backups in the cloud, and for OneDrive and Dropbox more of the account |
| Proton Drive's session | The `proton-drive` folder beside `config.json`, encrypted | The whole Proton account: it holds the password that unlocks the account's encryption keys, and Proton has no sign-in limited to Drive or to one folder |
| Cloud Storage access keys | `config.json` and `rclone.conf`, encrypted | Read and write access to the bucket, subject to the key's permissions |
| The encryption key | `secrets.key`, or `BACKUPARR_SECRETS_KEY` | Opens the stored credentials and every encrypted backup |
| Backups | Your destinations | A full copy of each app: password vaults, firewall configs, your smart home, and the keys and logins apps such as Bookshelf keep for their indexers and download clients, or Dispatcharr for its M3U and EPG sources, GitLab's secrets file and SSH host keys, the resumes, job applications and contacts of Reactive Resume accounts, Mealie's signing key and API tokens, Stirling-PDF's API keys and login signing keys, Portainer's registry and Git logins, private keys and environments' TLS keys, TrueNAS's secret seed, dataset keys and SSH keys, Technitium's API tokens, TSIG keys and DNSSEC keys, the secret that signs Audiobookshelf's logins and API keys, Jellystat's accounts' password hashes with who watched what and from which IP address, LiteLLM's provider credentials, with the salt key that opens them when it's on its card, and any prompts in its request logs, Navidrome's users' passwords, with the key that opens them when it's in its `navidrome.toml`, and SilverBullet's users' password hashes, API tokens, SSO secrets and git keys |
| The admin login | `auth.json` (an Argon2id hash) and server-side sessions | Everything above, through the web UI |
| Apps' mounted folders | Mounted into the container, read-write for restores | A restore writes there |

## Who it defends against

- **Someone on your network** who can reach Backuparr's ports.
- **Someone between Backuparr and an app or cloud**, reading or changing
  traffic.
- **A compromised app**: its answers, the backups it hands over, the files in
  its mounted folder.
- **Someone who gets your backups**: the cloud provider, a stolen cloud
  account, a copied disk.
- **Someone with a copy of Backuparr's config volume.**
- **A compromised dependency**, GitHub Action or base image.

Trusted: you, the admin, and the host Backuparr runs on. Anyone with root on
the host, or with the config volume and the encryption key together, can read
everything; that's outside what Backuparr can defend.

## Ways in

| Way in | What it is |
|---|---|
| The web UI | Port 8990 (HTTP) and 8991 (HTTPS). Without signing in, only these answer: sign-in, first-run setup (only until an account exists), the forgot-password reset, static files, and the Home Assistant status (with its own token). Everything else needs a session. Setup and the reset only answer at [an address Backuparr knows](security.md#addresses-backuparr-knows). |
| Uploads | Backuparr's own backup, restored from the setup screen or Settings. |
| Connections out | To your apps (with their keys or logins), to your cloud destinations (through rclone), and to the Notify URL. |
| Files | Backups read from and restored into apps' mounted folders. |
| The build | GitHub Actions, Docker Hub and GitHub Container Registry. |

## Threats and what stops them

Each table's last column is the risk that's left, if any.

### The web UI

| Threat | What stops it | What's left |
|---|---|---|
| Guessing or stealing the admin login | The password is an Argon2id hash, repeated wrong passwords lock the address out, and only two password checks run at once. Sessions live on the server, so signing out ends a copied cookie, and cookies can't be read by scripts. | On plain HTTP (port 8990) the password crosses your network unencrypted. Use HTTPS, or turn on **HTTPS only**. |
| Another website acting through your browser | State-changing requests must be JSON, which a cross-site page can't send. The pages have a strict Content Security Policy with no inline scripts, and can't be framed. What works without a login only answers at an address Backuparr knows: an IP address, a local name or one you listed. With `BACKUPARR_DISABLE_AUTH` that's the whole UI and API. | A proxy that passes on any name it's asked for, without saying which, hides the name from this check. |
| The forgot-password reset, which works without signing in | It wipes Backuparr's own state (settings, login, backups in Local storage) but not your cloud backups, and only from a JSON request at an address Backuparr knows, so not from another site. | Someone on your network can use it to wipe Backuparr. This is an accepted trade-off for a single admin (see SECURITY.md). |
| The Home Assistant token | It opens only two read-only status addresses, and Backuparr keeps only its hash. | - |

### Your apps

| Threat | What stops it | What's left |
|---|---|---|
| Reading or changing traffic to an app | Certificates are verified; a self-signed one is pinned by its fingerprint and checked before a byte of the request is sent. Keys and logins go only to the app's own address: Backuparr refuses redirects to another host, and **Restore to a different target** needs that target's own key. | An app you connect over plain HTTP receives its key unencrypted across your network, and the login on its card too, such as Bookshelf's. |
| Reading or changing traffic to a PostgreSQL database | SCRAM logins only, so the password itself is never sent. With TLS on, the certificate must be publicly trusted or the pinned one. The database's settings never go to a different target's restore. | With TLS off (the default), traffic is unencrypted unless the server offers TLS, and its certificate isn't checked. A published PostgreSQL port can be reached by anything on that network. |
| A forged database dump | A restore can run code from a dump. Only [backups Backuparr made itself](#your-backups) are restored, and only when their record says they hold a dump. A restore uses the app's own login, from its card, or for a different target's database one given for that restore and never saved. | - |
| A compromised app's database login | Backups and restores connect only with the app's own login, the role that owns its tables on the server (into a database without tables yet, the backup's objects), so anything the app adds to its database runs with no more rights than its own. Backuparr's queries also ignore the database's settings. | Whatever the app's login could already do in its own database. |
| Dispatcharr's admin key | Its backup API is for Admin-level users only, so the card's key can change anything in Dispatcharr: the docs ask for a dedicated user's. Before a restore Backuparr checks the backup and its whole database dump, has Dispatcharr make a backup of its own, and afterwards checks that it has an admin. | The key can do anything an admin can in Dispatcharr. |
| GitLab's token and backups folder | The card's token only reads GitLab's version: a fine-grained token with Metadata: Read, from a user that isn't an admin. The backups folder is mounted read-only, and the docs give it Backuparr's group rather than making the backups readable to everyone. Backuparr copies only GitLab's newest backup and configuration backup, never through a link. | A legacy `read_user` token (GitLab before 19.2) can also list GitLab's users. Anything running with Backuparr's group can read GitLab's backups, `gitlab-secrets.json` included. |
| Mealie's admin token and database login | Mealie's backup API is for admins only, so the card's token can do anything in Mealie: the docs ask for a dedicated admin's. Its backups hold Mealie's signing key and API tokens and are always encrypted. Before a restore Backuparr checks the backup and has Mealie make a backup of its own; on PostgreSQL it checks the database login, which is Mealie's own and changes nothing (the setting Mealie's restore needs is tried in a transaction that's always rolled back). | The token can do anything an admin can in Mealie, and its database login whatever Mealie's own can. |
| Stirling-PDF's admin key | Stirling-PDF's backup API is for admins only, so the card's key can do anything in Stirling-PDF: the docs ask for a dedicated admin's. Its backups hold the older API keys in plain text, password hashes and the keys that sign its logins, and are always encrypted. Before a restore Backuparr checks the backup and has Stirling-PDF make a backup of its own; the copy it imports differs from the backup only in how long or awkward values are written, which Stirling-PDF reads back the same. | The key can do anything an admin can in Stirling-PDF. |
| Portainer's admin token, backup password and setup token | Portainer's backup API is for admins only, so the card's token can do anything in Portainer, including running containers on every environment: the docs ask for a dedicated admin's. Its backups hold registry and Git logins, password hashes, Portainer's private keys and a plain copy of its database, and are always encrypted; the optional backup password is encrypted at rest. A restore goes only onto a new install: Portainer's setup token is asked for on the Restore tab for that restore and never saved, as is a new install's certificate trusted there. | The token can do anything an admin can in Portainer. Until a new Portainer is set up, anyone who can reach it with its setup token can restore onto it or claim it: that's Portainer's own setup. |
| TrueNAS's API key and the restore's token | TrueNAS's configuration export and restore are for Full Admin accounts only, so the card's key is password-equivalent and can change anything on the NAS, and TrueNAS skips 2FA for user-linked API keys: the docs ask for an account made for Backuparr. The key is encrypted at rest and only ever sent over HTTPS: TrueNAS revokes one sent over plain HTTP, so an `http://` address is refused before anything is sent. A restore uploads with a single-use token TrueNAS makes for 5 minutes, never saved and never the key. Its backups hold the secret seed, password hashes, the keys of key-encrypted datasets, SSH keys and certificates' private keys, and are always encrypted. | The key can do anything a Full Admin can on the NAS. A reverse proxy that talks plain HTTP to TrueNAS gets the key revoked on its first use: that's TrueNAS's rule. |
| AdGuard Home's login and folders | AdGuard Home has no API keys or roles, so the card's login can change every setting: the docs ask for a user made for Backuparr and recommend HTTPS, with a self-signed certificate pinned. The login is encrypted at rest, sent only to AdGuard Home's own host, never after a redirect, and never retried once refused, as wrong logins block the address they come from. Its folders are mounted read-only for backups. A folder backup holds every user's password hash, a pasted-in TLS key and any proxy login; both kinds can hold tokens in DNS and filter list addresses; all are always encrypted. A folder restore is refused while AdGuard Home runs and writes its files at `0600`. An API restore replaces the settings it covers, but never users, TLS, or DHCP's on/off. | Over plain HTTP the login can be read on the network. An API restore changes a running DNS server's settings straight away, with no undo. |
| Tautulli's login for a restore | Before 2.19.2, only Tautulli's web UI can apply a config, so a restore signs in with the login typed for it on the Restore tab. It goes only to the URL being restored to, never after a redirect to another host, is tried once, and is never saved or logged. |
| Technitium's API token and the restore's token | The backup needs Settings: Delete, which Technitium's own changelog says can be misused through backup and restore to reach the Administration options: the docs ask for a user with only that permission, and to keep its token as safe as an admin password. Its backups hold API tokens in plain text, password hashes, TOTP secrets, TSIG keys, DNSSEC and TLS private keys and the DNS apps' logins, and are always encrypted. A restore makes the user running it an administrator, so the card's token never restores: an administrator's token is entered for each restore, never saved, checked to be an administrator's first, and logged out afterwards, which deletes it. A cluster restore needs a tick, as it reaches the other nodes. | The card's token can reach admin access through a restore of its own making. Over plain HTTP, the default, the token crosses the network unencrypted: the docs recommend HTTPS with a pinned certificate. If Technitium doesn't come back at the same address after a restore, the one-off token is left for you to delete. |
| Audiobookshelf's admin key | Audiobookshelf's backup API is for admins only, so the card's key can do anything an admin can: the docs ask for a dedicated admin's, not root's. Its backups hold the secret that signs every login and API key, the OpenID client secret and password hashes, and are always encrypted. A restore takes a new install's key for that restore only, never saved. | The key can do anything an admin can in Audiobookshelf. Over plain HTTP it crosses the network unencrypted. Audiobookshelf makes no backup of its own before a restore, and one cut off partway can leave it with part of the backup. |
| Jellystat's admin key | Jellystat's backup and restore routes take only a key with full admin access, so the docs ask for one made for Backuparr. Test connection sends it only once Jellystat says it's version 2 and set up. The backup holds the accounts' password hashes and viewers' IP addresses and devices, not the media servers' API keys, and is always encrypted. A restore takes a new install's key for that restore only, never saved. | The key can do anything an admin can in Jellystat. Jellystat has no HTTPS of its own, so without a proxy the key crosses the network unencrypted. A restore adds the backup's accounts back, with their old passwords, and can't be undone. |
| LiteLLM's virtual key, database login and salt key | The docs ask for a virtual key that can only read LiteLLM's version. It's sent only once the address answers as a LiteLLM with a database. The master key isn't accepted. The database login is LiteLLM's own, used as for any app on PostgreSQL. The salt key is encrypted at rest and never sent to LiteLLM or PostgreSQL: Backuparr checks it on its own side, against credentials read from the database. The config file must be a `.yaml` or `.yml` file, so that setting can't make a backup of Backuparr's own keys. | A backup with the salt key opens every credential in LiteLLM, so it's always encrypted. When LiteLLM has no salt key, that's its master key, which can change anything in LiteLLM. Without it on the card, losing LiteLLM's environment loses those credentials. |
| Navidrome's data folder | Backuparr needs no login for Navidrome; its data folder is mounted, read-only for backups. Its backups hold every user's password, the secret that signs its logins and the keys of the services it and its plugins use, and are always encrypted. A restore writes plugin files that Navidrome then runs, never through a link. | With `PasswordEncryptionKey` in its `navidrome.toml`, one backup holds both the passwords and their key; without it, that key is public. |
| SilverBullet's data folder | Backuparr needs no login for SilverBullet; its data folder is mounted, read-only for backups. Its backups hold users' password hashes, API tokens, SSO secrets and git keys, and are always encrypted. A restore is refused while SilverBullet runs, replaces each space's `.git` wholesale without following links, and only backups Backuparr recorded when it made them, matching that checksum, are restored. | A restore replaces each space's `.git` wholesale: anything committed to a space since the backup is lost. `/.instance` needs no login by design: it reports only a per-boot id and the version. |
| A Custom folder | It's any one folder you mount, read-only for backups. Backuparr refuses its own folder, the Local Storage folder and system folders, also when they're mounted under another path, and never follows a link, so a backup can't take its encryption key. A restore needs a backup Backuparr recorded, writes only inside the folder, never through a link, and makes nothing writable by everyone. | Backuparr can't know what the folder holds, so encryption is on but can be turned off. Nor can it always tell that the app is stopped. |
| Reactive Resume's API key | The card's key only reads: the docs ask for a Read only key, and Test connection says when it can also write or delete. Backuparr reads one account's export with it, the same zip as the account's own Export everything, which never holds its password, keys or two-step codes, and backs it up always encrypted. | A Read only key can still read the whole account. |
| A compromised app | Each backup is checked to be whole before it's uploaded. A restore is checked against the app's version, and unpacked with guards against paths outside its folder. It stops if a symbolic link in the app's folder would send a write elsewhere (GHSA-r2gf-f7v8-j7g2). A backup reads a mounted folder's files without following a link, and a database it copies from one, such as a Dispatcharr plugin's, must be the very file it checked. Error messages never repeat an app's address or key. | - |

### Your backups

| Threat | What stops it | What's left |
|---|---|---|
| Reading backups where they're stored | Each backup is encrypted with AES-256-GCM, with a key derived from your encryption key and a salt of its own; a changed or cut file fails to decrypt. Apps whose backups hold secrets are always encrypted. Google Drive access is limited to files Backuparr made or you picked. | OneDrive and Dropbox connect through rclone's built-in apps, whose tokens reach more than Backuparr's folder, so treat those tokens like a password. A backup you turn encryption off for, or download, is readable. |
| Misusing Proton Drive's session | It's encrypted with your encryption key, never leaves the server, not even in Backuparr's own backup, and only Proton's CLI gets it. You sign in on Proton's page, so Backuparr never has your password or 2FA code. | It opens the whole account, so someone who has both it and the encryption key can use it until you revoke it at Proton. Proton's **Confirm sign in** page doesn't name Backuparr, so confirm only a sign-in you just started. |
| A backup changed or replaced where it's stored | A restore takes only a backup Backuparr recorded when it made it, matching the checksum in that record. The record is in Backuparr's config folder and in its own encrypted backup. | Someone who can write to a destination can still delete or damage backups there. A backup you download and restore by hand isn't checked. |
| A forged backup of Backuparr itself | Restoring one needs your install's encryption key, and a backup from a newer Backuparr is refused. | - |
| Losing the key | It's shown once, until you confirm you've saved it. | Without it no one can open your backups, Backuparr included. |

### The config volume

| Threat | What stops it | What's left |
|---|---|---|
| A copy of the volume | Credentials and cloud tokens are encrypted. | By default the key sits on the same volume, so a copy of the whole volume opens them. Set `BACKUPARR_SECRETS_KEY` to keep it apart. |
| Watching the container's processes | - | When a cloud destination is connected or changed, its token or access keys are briefly in rclone's command line. Accepted; see SECURITY.md. |
| `BACKUPARR_DISABLE_AUTH`, which turns the login off for a reverse proxy that signs you in | - | Backuparr then trusts anything that reaches it, so the container must be reachable only through that proxy. |

### The build

| Threat | What stops it | What's left |
|---|---|---|
| A compromised dependency, Action or base image | Every Python package is pinned with its hash and the base image by its digest; Proton's CLI is built from its source at a pinned commit, with its packages pinned by hash; a new version waits a week before it's proposed; Actions are pinned to commits. Every change runs the tests, CodeQL and a Trivy scan, and high or critical findings block it. Releases are built from scratch, the job that holds the registry credentials runs only after those checks, and each image carries signed provenance and an SBOM. See [How the code is checked](security-principles.md#how-the-code-is-checked). | The scan can't look inside Proton's CLI, which is compiled into one file with its packages. A weekly check says when Proton has a newer one. |

## Not covered

- Root on the host, or the config volume together with the key.
- The security of the apps themselves and of your cloud accounts.
- Backuparr exposed directly to the internet: keep it on your network or
  behind a reverse proxy with its own login.
- Denial of service from inside your network, beyond the limits on password
  checks and uploads before sign-in.
