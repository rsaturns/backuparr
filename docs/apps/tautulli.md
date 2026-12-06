---
title: Tautulli
parent: Apps
nav_order: 20
---

# Tautulli

## Setting it up

1. In Tautulli, open **Settings > Web Interface**, tick **Enable API** under
   **API** and save.
2. Copy the **API key** shown there.
3. On Tautulli's card, enter its URL, for example `http://tautulli:8181`, and
   the key. Click **Test connection**.

## What's in a backup

Fresh copies from Tautulli's `download_database` and `download_config`:

| What | In the backup |
|---|---|
| `tautulli.db`, the database | Yes, without Plex tokens: `download_database` removes them |
| `config.ini`, the settings | Yes, without `PMS_TOKEN` and `JWT_SECRET`: that's all `download_config` removes |

It holds the credentials below, so leave **Encrypt backup** on (the default).

{: .warning }
The Tautulli API key and any notification credentials are in the backup in
plain text: rotate the key if a destination is ever compromised.

## Restoring

A restore uploads the config, then asks Tautulli to apply it:

| Tautulli's login | What happens |
|---|---|
| None set up | The config applies and Tautulli restarts. |
| Enabled | The config is only staged. Log in to Tautulli and open `<your Tautulli URL>/restart_import_config` (the Restore tab shows it). If Tautulli restarts first, the staged config is lost: restore again. |

**The database can't be restored over the API** (an upstream Tautulli bug).
Import `tautulli.db` by hand in Tautulli's **Settings > Import & Backup >
Import Database**, as Tautulli's FAQ describes for
[moving or reinstalling Tautulli](https://docs.tautulli.com/support/frequently-asked-questions#general-q11).
