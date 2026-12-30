---
title: SilverBullet
parent: Apps
nav_order: 38
---

# SilverBullet

## Setting it up

SilverBullet has no backup API, so Backuparr reads **SilverBullet's data
folder**: the folder SilverBullet runs on (`SB_FOLDER`). It is `/data` in
the official image.

1. Check SilverBullet's version: 3.0.0 or newer, and a release build.
2. Mount the data folder into Backuparr:

   ```yaml
       volumes:
         - /share/Container/silverbullet/data:/mnt/silverbullet:ro   # drop :ro to restore from the web UI
   ```

3. On SilverBullet's card, enter the URL: the address Backuparr reaches it
   on, for example `http://silverbullet:3000`.
4. Set **Data folder** to `/mnt/silverbullet`.
5. Click **Test connection**.
