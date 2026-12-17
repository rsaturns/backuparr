---
title: GitLab
parent: Apps
nav_order: 7
---

# GitLab

This is a self-hosted GitLab, installed with the Linux package or the Docker
image, version 15.2 or newer. GitLab has no backup API: it makes its own
backups on its server, and Backuparr copies the newest one from GitLab's
backups folder, mounted into it.

## Setting it up

GitLab makes the backups on its own schedule, from a cron line you add. The
steps below use a Docker container named `gitlab`. For the Linux package,
run the same commands on the server with `sudo` instead of
`docker exec -t gitlab`.

1. Make a GitLab user for Backuparr that isn't an administrator, for example
   `backuparr`. If an administrator set its password, sign in as it once:
   GitLab refuses its tokens until it sets its own.
2. Signed in as that user, make its token, as below in
   [The access token](#the-access-token).
3. Let Backuparr read GitLab's backups, as below in
   [Permissions](#permissions).
4. Add the cron line in [The cron line](#the-cron-line), then run it once
   now, so there's a backup to copy.
5. Mount GitLab's backups folder into Backuparr, read-only:

   ```yaml
       volumes:
         # Docker: the backups folder in GitLab's data volume.
         - /srv/gitlab/data/backups:/mnt/gitlab-backups:ro
         # The Linux package: its backups folder.
         #- /var/opt/gitlab/backups:/mnt/gitlab-backups:ro
   ```

6. On GitLab's card, enter the URL you open GitLab at (for example
   `http://gitlab`), the token, and the backups folder,
   `/mnt/gitlab-backups`.
7. Click **Test connection**. It names GitLab's version and its newest
   backup, and says if anything is missing.

If GitLab uses a self-signed certificate, trust it on the card, as
[Trusting a certificate](../settings.md#trusting-a-certificate) describes.

### The access token

Backuparr only reads GitLab's version with it (`GET /api/v4/metadata`), to
tell you when GitLab has been updated since its newest backup. On GitLab
19.2 and newer, make a
[fine-grained token](https://docs.gitlab.com/auth/tokens/fine_grained_access_tokens/#create-a-fine-grained-personal-access-token):

1. Open **User settings > Access > Personal access tokens**, then
   **Generate token > Fine-grained token**.
2. Fill in **Name** and **Description** (both are needed), and set
   **Expiration date** as far ahead as GitLab allows (365 days by default).
3. Under **Add resource permissions**, choose **Global**, then
   **System Access > Metadata**, and set its permission to **Read**. Add
   nothing else.
4. Click **Generate token** and copy it into Backuparr.

On GitLab 15.2 to 19.1, make a
[legacy token](https://docs.gitlab.com/user/profile/personal_access_tokens/#create-a-personal-access-token)
with only the `read_user` scope instead. It can also read the list of
users, which GitLab gives every `read_user` token.

When the token expires, backups fail until you make a new one. GitLab emails
the token's user before it expires.

### Permissions

GitLab keeps its backups readable only by its own user, and puts its
backups folder back that way each time it reconfigures (each start, in
Docker). Instead, let Backuparr's group read them, the group of Backuparr's
`PGID` (`100` below):

1. Add these lines to GitLab's `gitlab.rb` (Docker: in its config volume),
   as GitLab's [Manually manage backup
   directory](https://docs.gitlab.com/omnibus/settings/backups/#manually-manage-backup-directory)
   and [Backup archive
   permissions](https://docs.gitlab.com/administration/backup_restore/backup_gitlab/#backup-archive-permissions)
   describe:

   ```ruby
   gitlab_rails['manage_backup_path'] = false
   gitlab_rails['backup_archive_permissions'] = 0640
   ```

2. Apply them: `docker exec -t gitlab gitlab-ctl reconfigure`.
3. Give the backups folder, and a `config` folder in it for the
   configuration backups, Backuparr's group:

   ```sh
   docker exec -t gitlab sh -c 'cd /var/opt/gitlab/backups && mkdir -p config && chgrp 100 . config && chmod 2750 . config'
   ```

The `2` in `2750` makes every backup GitLab writes there take the folder's
group.

{: .warning }
Everything running with that group can read GitLab's backups, its secrets
included, wherever this folder is mounted. On Unraid, group `100` is the
`users` group most containers share: mount GitLab's backups folder only into
Backuparr. If Backuparr can run with a group of its own, use that one.

### The cron line

GitLab's backup
[leaves out its configuration](https://docs.gitlab.com/administration/backup_restore/backup_gitlab/#storing-configuration-files),
including `gitlab-secrets.json`, the key to the encrypted parts of its
database. So the cron line also runs
[`gitlab-ctl backup-etc`](https://docs.gitlab.com/omnibus/settings/backups/#backup-and-restore-configuration-on-a-linux-package-installation),
then lets Backuparr's group read what it made. In the server's root crontab
(`sudo crontab -e`), for Docker:

```text
0 2 * * * docker exec -t gitlab sh -c 'gitlab-backup create CRON=1 && gitlab-ctl backup-etc --backup-path /var/opt/gitlab/backups/config && chmod 0640 /var/opt/gitlab/backups/config/gitlab_config_*.tar'
```

For the Linux package:

```text
0 2 * * * /opt/gitlab/bin/gitlab-backup create CRON=1 && /opt/gitlab/bin/gitlab-ctl backup-etc --backup-path /var/opt/gitlab/backups/config && chmod 0640 /var/opt/gitlab/backups/config/gitlab_config_*.tar
```

Schedule Backuparr's backups after it, as GitLab's backup can take a while.

## What's in a backup

| What | In the backup |
|---|---|
| GitLab's newest finished backup (`<backup ID>_gitlab_backup.tar`): its database, repositories, wikis, uploads, CI/CD artifacts and job logs, LFS objects, packages, Pages and Terraform state | Yes, as GitLab made it |
| The newest configuration backup (`gitlab_config_<date>.tar`): `/etc/gitlab`, with `gitlab-secrets.json` and `gitlab.rb` (and, in Docker, the SSH host keys) | Yes, as GitLab made it |
| Parts left out with `SKIP=` | No: the run log names them |
| Repositories left out with `REPOSITORIES_SERVER_SIDE`, `REPOSITORIES_PATHS`, `SKIP_REPOSITORIES_PATHS` or `REPOSITORIES_STORAGES` ([GitLab's options](https://docs.gitlab.com/administration/backup_restore/backup_gitlab/#back-up-specific-repositories)) | No: the run log names them |
| Data in object storage, Redis, and server and file hooks | No: GitLab's backup leaves them out |
| The Linux package's SSH host keys (`/etc/ssh`) | No: back them up yourself |

Backups are always encrypted with your encryption key. The configuration
backup holds `gitlab-secrets.json` (the key to 2FA secrets, CI/CD variables
and other encrypted columns), the SSH host keys' private keys, the TLS
certificate's private key when GitLab serves HTTPS itself (`/etc/gitlab/ssl`,
Let's Encrypt's too) and, if GitLab still has it, the first root password.
The database holds your users' password hashes.

## Good to know

- **Backuparr doesn't make or delete GitLab's backups.** It copies the
  newest each run. GitLab's own
  [`backup_keep_time`](https://docs.gitlab.com/administration/backup_restore/backup_gitlab/#limit-backup-lifetime-for-local-files-prune-old-backups)
  deletes old ones, except those named with `BACKUP=`.
- **Only a finished backup is taken.** GitLab writes its backup straight to
  its final name, so Backuparr skips one changed in the last 5 minutes, or
  that doesn't end like a whole tar, and takes the one before.
- **The version comes from the backup.** Backuparr records the version
  GitLab wrote into the backup (`backup_information.yml`), the version a
  restore needs installed, even when the file has another name.
- **Backup names:** a name given with
  [`BACKUP=`](https://docs.gitlab.com/administration/backup_restore/backup_gitlab/#backup-filename)
  must use only letters, digits and `._+-`. Backuparr never takes another
  name, as it goes into the zip and the log, and Test connection and the run
  log say when it passed one over.
- **The run log warns** when GitLab's version isn't its newest backup's,
  when that backup is more than 2 days old or left out parts or
  repositories, and when there's no configuration backup or it has no
  `gitlab-secrets.json`.
- **Another compression:** a backup made with GitLab's
  [`COMPRESS_CMD`](https://docs.gitlab.com/administration/backup_restore/backup_gitlab/#backup-compression)
  is backed up too. The check decompresses zstd parts whole, as it does
  gzip, and reads uncompressed ones (`tee`) through. zstd's `--long` can go
  up to 27: a larger window is refused, as it takes up to 2 GiB of memory to
  read. Restore it with the matching `DECOMPRESS_CMD`, as that page shows.
- **Not covered:** GitLab installed with the Helm chart or the Operator
  (they back up to object storage), GitLab built from source, data in object
  storage, the Linux package's `/etc/ssh`, and GitLab.com.

## Restoring

Restores are by hand, with GitLab's own
[restore](https://docs.gitlab.com/administration/backup_restore/restore_gitlab/).
The Restore tab gives you the download (decrypted), names the GitLab version
the backup is from, and lists these steps.

{: .important }
GitLab restores a backup only onto
[exactly the same version and edition](https://docs.gitlab.com/administration/backup_restore/restore_gitlab/#restore-prerequisites)
(CE or EE) it came from, and the restore replaces everything in it. Install
that version first, even for a new server.

**Docker**, following GitLab's
[Restore for Docker image installations](https://docs.gitlab.com/administration/backup_restore/restore_gitlab/#restore-for-docker-image-installations):

1. Run the `gitlab/gitlab-ce` (or `gitlab-ee`) image of the backup's version,
   for example `gitlab/gitlab-ce:19.6.3-ce.0`, and let it start once.
2. Unzip the download. It holds GitLab's `_gitlab_backup.tar` and a
   `gitlab_config_` tar of `/etc/gitlab`.
3. Put `gitlab-secrets.json` and `gitlab.rb` back in GitLab's config volume,
   then restart the container:

   ```sh
   sudo tar -xf gitlab_config_*.tar -C /srv/gitlab/config --strip-components=2 /etc/gitlab/gitlab-secrets.json /etc/gitlab/gitlab.rb
   docker restart gitlab
   ```

4. Copy the `_gitlab_backup.tar` into GitLab's backups folder, then make it
   GitLab's:
   `docker exec -t gitlab chown git:git /var/opt/gitlab/backups/<file>`.
5. Stop the services that use the database:
   `docker exec -t gitlab gitlab-ctl stop puma`, then the same with
   `sidekiq`.
6. Restore it, with the file's name without `_gitlab_backup.tar`, and answer
   `yes` when it asks:
   `docker exec -it gitlab gitlab-backup restore BACKUP=<backup ID>`. If
   GitLab's cron line sets `COMPRESS_CMD`, give the matching
   `DECOMPRESS_CMD` too (`docker exec -e DECOMPRESS_CMD=...`).
7. Prepare the restored database for queries, as
   [GitLab asks](https://docs.gitlab.com/administration/backup_restore/restore_gitlab/#prepare-the-restored-databases-for-queries):
   `docker exec -t gitlab gitlab-psql -c 'SET statement_timeout = 0; ANALYZE;'`.
8. Restart the container: `docker restart gitlab`.
9. Check it: `docker exec -t gitlab gitlab-rake gitlab:check SANITIZE=true`,
   and `gitlab-rake gitlab:doctor:secrets` the same way, which says if
   anything can't be decrypted.

**Linux package**, following GitLab's
[Restore for Linux package installations](https://docs.gitlab.com/administration/backup_restore/restore_gitlab/#restore-for-linux-package-installations):

1. Install the backup's version and edition of GitLab, and run
   `sudo gitlab-ctl reconfigure` once.
2. Unzip the download, and put `gitlab-secrets.json` and `gitlab.rb` back in
   `/etc/gitlab`:
   `sudo tar -xf gitlab_config_*.tar -C / /etc/gitlab/gitlab-secrets.json /etc/gitlab/gitlab.rb`.
   Then run `sudo gitlab-ctl reconfigure`.
3. Copy the `_gitlab_backup.tar` into `/var/opt/gitlab/backups`, and run
   `sudo chown git:git` on it.
4. Stop the services that use the database: `sudo gitlab-ctl stop puma` and
   `sudo gitlab-ctl stop sidekiq`.
5. Restore it: `sudo gitlab-backup restore BACKUP=<backup ID>`, answering
   `yes` when it asks. With a `COMPRESS_CMD`, add the matching
   `DECOMPRESS_CMD`.
6. Prepare the restored database for queries:
   `sudo gitlab-psql -c 'SET statement_timeout = 0; ANALYZE;'`.
7. Run `sudo gitlab-ctl reconfigure`, then `sudo gitlab-ctl restart`.
8. Check it: `sudo gitlab-rake gitlab:check SANITIZE=true` and
   `sudo gitlab-rake gitlab:doctor:secrets`.

After a restore:

- **The token:** GitLab has the tokens it had when the backup was made. If
  Test connection says the token was refused, make a new one.
- **Permissions:** the restored `gitlab.rb` keeps the
  [Permissions](#permissions) settings, but a new server's backups folder
  needs its group set again (step 3 there) before Backuparr can read it.
