---
title: Login and security
nav_order: 9
---

# Login and security

## Login

The admin account from the setup screen is required by default.

- **Changing the password:** click your username at the top right and choose
  **Change password**. Enter the current password and the new one twice (at
  least 8 characters). Every other signed-in browser is signed out, and wrong
  current passwords count towards the login lockout.
- **Signing out** ends the session on the server too, so a copy of its cookie
  stops working.
- **Sessions:** Backuparr keeps the list of signed-in browsers in
  `sessions.json`, as hashes, never the session ids themselves. When it can't
  be changed, as on a read-only disk, signing out says so: change the password
  once the disk works again.

**Authentication at a reverse proxy:** if your proxy (e.g. Authelia) already
protects every request, set `BACKUPARR_DISABLE_AUTH=true` and recreate the
container. The UI and API then need no local login, and the setup, login,
logout, password change and reset endpoints return `403`.

{: .warning }
With `BACKUPARR_DISABLE_AUTH=true`, **block direct access to ports 8990 and
8991**: anyone who reaches them has full access, stored credentials included.

If you open Backuparr at your own domain name, list it in
`BACKUPARR_ALLOWED_HOSTS`.

## Addresses Backuparr knows

Whatever works without a login only answers at an address Backuparr knows:

- an IP address, such as `192.168.1.10`
- a name without a dot, such as `backuparr` or `tower`
- a name ending in `.local`, `.lan`, `.home`, `.home.arpa`, `.internal`,
  `.localdomain` or `.localhost`
- the names in `BACKUPARR_ALLOWED_HOSTS`, separated by commas

**With the login on,** this covers the first-run setup and the forgot-password
reset. Signing in and everything after it work at any address, so most
installs need no change. To set up or reset Backuparr at another name, open it
by its IP address instead, or list the name.

**With `BACKUPARR_DISABLE_AUTH=true`,** it covers the whole UI and API, except
Home Assistant's status, which has its own token. List the domain name your
proxy serves Backuparr at and recreate the container:

```yaml
environment:
  - BACKUPARR_DISABLE_AUTH=true
  - BACKUPARR_ALLOWED_HOSTS=backuparr.example.com
```

List each name in full, as wildcards don't work. A refused name is in
Backuparr's log.

## HTTPS

Backuparr answers on two ports:

| Port | Protocol | What crosses the network |
|---|---|---|
| **8991** | HTTPS, always on | Your password, session and API keys, encrypted |
| **8990** | Plain HTTP, until you switch on **HTTPS only** | Everything, your password included, readable |

Signing in over HTTP and over HTTPS are separate: each keeps its own login.

### Backuparr's certificate

On first start Backuparr makes a **self-signed certificate**, so your browser
warns the first time. Check that the SHA-256 fingerprint it shows matches the
one on the Backuparr card (**Settings**, **Server**: point at the **?** next to
SHA-256, or tap it), then continue.

- **It lasts 825 days,** the longest Apple devices accept.
- **It's renewed 30 days before it runs out,** with the same key, so Home
  Assistant's [integration](home-assistant.md) keeps trusting it.
- **It's in `/config/backuparr/tls/`** and in
  [Backuparr's own backup](#backuparrs-own-backup), so a restored install
  keeps it.

### Your own certificate

Set `BACKUPARR_TLS_CERT` and `BACKUPARR_TLS_KEY` to a PEM certificate (with
its chain) and its unencrypted key, for example files in `/config/backuparr/`.

- Backuparr checks them twice a day, and loads replaced files without a
  restart.
- If they can't be used, the Backuparr card and the log say why, and Backuparr
  serves its own certificate meanwhile.

### HTTPS only

Switch on **HTTPS only** on the Backuparr card to close port 8990 straight
away.

- It can only be switched on from a page opened over HTTPS on port 8991, so it
  can't lock you out of a container that doesn't publish that port.
- `BACKUPARR_HTTPS_ONLY=true` does the same from your compose file, and locks
  the switch. If you're ever locked out, set `BACKUPARR_HTTPS_ONLY=false` and
  recreate the container.
- Restoring [Backuparr's own backup](#backuparrs-own-backup) keeps this
  install's HTTPS only setting.

### Behind a reverse proxy

If the proxy serves HTTPS, set `BACKUPARR_FORCE_HTTPS=true` and
`BACKUPARR_TRUSTED_PROXY` (see [Environment variables](environment-variables.md)),
and point it at `http://backuparr:8990` or `https://backuparr:8991`. To switch
on HTTPS only, the proxy must use 8991.

If it serves plain HTTP, point it at `http://backuparr:8990` and leave
`BACKUPARR_FORCE_HTTPS` unset, or login fails.

## Forgot your password?

There's no email recovery. There are two ways back in:

| | Keep your settings | Start over |
|---|---|---|
| **How** | Delete `auth.json` from Backuparr's config folder (`/config/backuparr`), then open Backuparr. The setup screen asks for a new username and password, and your [encryption key](#your-encryption-key). | Click **Reset Backuparr** on the login screen. After two confirmations it returns to the setup screen of a new install. |
| **Kept** | Your settings, cloud connections, backups and run logs | Backups already in a cloud destination |
| **Gone** | Every other browser's sign-in | Every app's settings and API key, every cloud connection, the admin account, Backuparr's backups in Local Storage (its own included; other files in that folder are left alone), the backup record and run logs, and which [copies kept in apps](backups.md#the-apps-own-copy) Backuparr still had to delete (they stay in the apps) |

Good to know:

- **Wrong keys** on the setup screen count towards the login lockout.
- **Lost the key as well?** It's in `secrets.key` in the same folder, unless
  you set `BACKUPARR_SECRETS_KEY`.
- **While a backup or restore is running,** the reset waits: try again when it
  finishes.
- **What the reset can't delete,** such as backups in a folder that's
  read-only, it names once it's done: delete that by hand.
- **The reset works without logging in,** gated only by a confirmation phrase
  that's public in this repo. Other websites can't trigger it (or any other
  change): Backuparr only accepts changes sent as JSON from its own page, and
  the reset only at [an address it knows](#addresses-backuparr-knows).

{: .warning }
**Don't expose Backuparr's ports to an untrusted network:** put it behind a
reverse proxy with its own login.

## Encryption at rest

These are encrypted in `config.json`:

- every app's API key or token, password and 2FA device token, and
  OPNsense's API secret
- service authentication header values
- Google Drive's client secret, API key and refresh token, and OneDrive's and
  Dropbox's tokens
- Cloud Storage's access key ID and secret access key
- the Notify URL

Encryption is always on:

- **The key** is `secrets.key`, generated on first run. Set
  `BACKUPARR_SECRETS_KEY` to keep it off the volume.
- **Proton Drive's session** is encrypted with the same key, in the
  `proton-drive` folder beside `config.json`.
- **`rclone.conf`** is encrypted with rclone's own config encryption, using a
  generated password in `rclone.pass` (or `RCLONE_CONFIG_PASS`).

{: .note }
If the key changes (say, a mistyped `BACKUPARR_SECRETS_KEY`), the stored
secrets show up blank but aren't lost: saving settings keeps them encrypted as
they were, and they work again once the original key is back.

## Encrypted backups

App backups are encrypted with your [encryption key](#your-encryption-key)
before they're uploaded, so a destination only ever holds files it can't read.
An encrypted backup is named `<app>_<date>_<time>.<ext>.enc` (for example
`radarr_20261108_030000.zip.enc`). History and the Overview mark a backup
that isn't as **Not encrypted**.

- **Encrypt backup** on each app's card under Settings turns it off for that
  app. It's on for every app unless you turn it off, including apps set up
  before 3.0 (Backuparr says so once after the update).
- **Always encrypted:** apps whose backups hold secrets that must never sit
  readable anywhere have no option. Their card says "Always encrypted for
  safety".
- **Older backups:** backups made before encryption, or with it off, stay as
  they are. They still restore, unless Backuparr has
  [no record of them](restoring.md#backups-without-a-record).
- **Checks:** each backup is checked before encryption (see
  [The check before upload](backups.md#the-check-before-upload)), and the
  encrypted file is checked to decrypt back to it before it's uploaded.
- **Room:** encrypting needs room for a second copy of the backup in the
  container's temporary folder while it runs. The files a restart leaves there
  during a run are deleted at the next start.
- **Downloading:** a backup downloaded from History or the Overview is
  decrypted first, and Backuparr then warns that the file on your computer can
  be read by anyone with access to it. Backuparr's own backup downloads as it
  is (still encrypted), ready for
  [Restoring Backuparr itself](restoring.md#restoring-backuparr-itself).
- **Restoring** decrypts the backup for you. A backup made with another key -
  say, before you changed `BACKUPARR_SECRETS_KEY` - asks for that key on the
  Restore tab.

### Decrypting without Backuparr

The image has a `decrypt` command. With the key in `BACKUPARR_SECRETS_KEY`, or
typed in when asked:

```bash
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" \
  rsaturns/backuparr decrypt /work/radarr_20261108_030000.zip.enc
```

It writes `radarr_20261108_030000.zip` beside it, and never overwrites a file.

- **In a running Backuparr container,** `docker exec -it backuparr python
  /app/decrypt.py <file>` uses the install's own key.
- **Backuparr's own backup** becomes a `.zip`, though the secrets in its
  `config.json` stay encrypted. One from before 3.0 needs Backuparr 2.5.7.

### The format

For anyone writing their own tool, each encrypted file is:

| Part | Size | |
|---|---|---|
| Magic | 8 bytes | `BKPARR`, a zero byte, then the format version (1) |
| Salt | 16 bytes | random for each file |
| Chunk size | 4 bytes | big-endian; 1 MiB |
| Key check | 16 bytes | from the key derivation below |
| Chunks | the rest | each chunk of the archive, AES-256-GCM encrypted, with its 16-byte tag |

- **The encryption key** is 44 characters of URL-safe base64.
- **Key derivation:** its 32 decoded bytes and the salt go into HKDF-SHA256
  (info `backuparr archive v1`) for 48 bytes. The first 32 are the file's
  AES-256 key, the last 16 the key check.
- **Nonces:** chunk *n* (from 0) uses the nonce *n* as 11 big-endian bytes,
  followed by `01` for the last chunk or `00` for any other.
- **Associated data:** the 44-byte header, for every chunk.
- **The last chunk** may be empty.

## Your encryption key

The key that encrypts those secrets also encrypts your
[backups](#encrypted-backups) and Backuparr's own backup (below). After the
admin account is created, and once after updating to 2.5.0, Backuparr shows
the key and does nothing else until you confirm you've saved it. If you set
`BACKUPARR_SECRETS_KEY`, that's the key shown.

{: .warning }
The key is never shown again, so save it in a password manager. Without it,
encrypted backups and Backuparr's own backup can't be opened, and its stored
secrets can't be read.

{% include screenshot.html name="encryption-key" width="360" height="442" alt='Save Your Encryption Key: the key with a Copy button, and "Yes, I have saved my encryption key"' %}

## Backuparr's own backup

At the end of each full run (not a single app's), Backuparr backs up its own
configuration to every destination as `backuparr/backuparr_<date>_<time>.enc`,
kept like the app backups. It's encrypted with your encryption key and can't
be read or changed without it.

| In it | Not in it |
|---|---|
| Its settings and destinations, the cloud connections, the admin login, the backup record, the run logs, the copies apps keep that it still has to delete, and its own [HTTPS certificate](#https) | The key itself, the session key, `rclone.pass`, Proton Drive's sign-in, and your own certificate from `BACKUPARR_TLS_CERT` |

- **Its card:** it has its own **Backuparr** card under **Server** on the
  Settings tab. Switch it off there.
- **On its own:** **Run & Status** can back it up on its own (pick
  **Backuparr**).
- **History** lists these backups under Server, for download and delete, and
  the Overview shows the latest one on its Backuparr card.

See [Restoring Backuparr itself](restoring.md#restoring-backuparr-itself).

## Home Assistant's token

The [Home Assistant](home-assistant.md) integration has a token of its own,
kept only as a SHA-256 hash.

- It opens nothing but its two read-only status addresses.
- It's needed even with `BACKUPARR_DISABLE_AUTH`.
- A wrong one counts towards the login lockout.
- Switching the integration off removes it.
