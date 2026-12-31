"""Backup driver for Profilarr's own backup API - backup only, no restore.

Profilarr manages Radarr/Sonarr quality profiles and custom formats. Its REST
API (/api/v1/openapi.json): POST /backups starts a `backup.create` job
(polled at /jobs/{id}), GET /backups lists them newest first, and GET/DELETE
/backups/{filename} downloads or removes one.

A download is sanitized by design: arr URLs and API keys, sync configs,
history, notification webhooks, users and sessions, and linked-database, AI
and TMDB keys are stripped, so a restored Profilarr needs those re-added.

There's no restore() because Profilarr has no restore API: its restore is a
SvelteKit form action behind a browser session, which only stages the file
for the next container restart. POST /backups/upload just stores a file.
docs/apps/profilarr.md has the manual steps.
"""
import logging
import os
import tarfile
import zipfile

from apps.base import AppError, listed, note_copy, note_late, poll_until, reached_app, save_stream
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")


class ProfilarrError(AppError):
    pass


class ProfilarrStillRunning(ProfilarrError):
    """The backup job was still running when Backuparr stopped waiting."""


class _NoBackup(ProfilarrError):
    """The job failed, or finished with no new backup: nothing to look for."""


class ProfilarrApp:
    def __init__(self, url, api_key, timeout=30):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})

    def _api(self, path):
        return f"{self.url}/api/v1{path}"

    def test_connection(self):
        res = self.session.get(self._api("/status"), timeout=10)
        if res.status_code == 401:
            raise ProfilarrError("profilarr: unauthorized - check the API key")
        res.raise_for_status()
        info = res.json()
        return f"profilarr {info.get('version', '?')} reachable"

    def app_version(self):
        res = self.session.get(self._api("/status"), timeout=10)
        res.raise_for_status()
        return res.json().get("version")

    def trigger_backup(self, poll_interval=2, timeout_s=300):
        res = self.session.post(self._api("/backups"), timeout=self.timeout)
        res.raise_for_status()
        job_id = res.json()["jobId"]
        self.backup_started = True  # Profilarr took it: it may make a backup now, whatever happens next
        logger.info("profilarr: backup job %s started, waiting for it to finish...", job_id)

        def finished():
            res = self.session.get(self._api(f"/jobs/{job_id}"), timeout=self.timeout)
            res.raise_for_status()
            status = res.json().get("status")
            if status in ("failed", "cancelled"):
                raise _NoBackup(f"profilarr: backup job {status}")
            return True if status == "success" else None

        if not poll_until(finished, timeout_s, poll_interval,
                          lambda waited: logger.info("profilarr: still waiting on the backup job (%ds)...", waited)):
            raise ProfilarrStillRunning(f"profilarr: backup job timed out after {timeout_s}s")

    def list_backups(self):
        res = self.session.get(self._api("/backups"), timeout=self.timeout)
        res.raise_for_status()
        return res.json()

    @staticmethod
    def _copy_of(backup):
        """A listed backup in apps.base.note_copy()'s form."""
        return {"name": os.path.basename(str(backup.get("filename") or "")), "size": backup.get("size"),
                "time": backup.get("created")}

    def download_latest(self, dest_dir, before=None):
        """Downloads the newest backup. before: the names listed before the
        job; a newest one among them isn't this run's, so the run fails and
        leaves it alone (#304)."""
        backups = self.list_backups()
        if not backups:
            raise _NoBackup("profilarr: no backup found after trigger")
        if before is not None:  # only one that wasn't there before can be this run's
            backups = [b for b in backups if os.path.basename(str(b.get("filename") or "")) not in before]
            if not backups:
                raise _NoBackup("profilarr: Profilarr didn't make a new backup - see its log")
        filename = os.path.basename(backups[0]["filename"])  # API returns newest first
        note_copy(self, "profilarr", filename, size=backups[0].get("size"), time=backups[0].get("created"))

        dest = os.path.join(dest_dir, filename)
        with self.session.get(self._api(f"/backups/{filename}"), timeout=self.timeout, stream=True) as res:
            res.raise_for_status()
            save_stream(res, dest)
        if not (tarfile.is_tarfile(dest) or zipfile.is_zipfile(dest)):
            raise ProfilarrError(f"profilarr: {filename} didn't download as a backup archive - check the URL and API key")
        return dest, filename

    def delete_backup(self, filename):
        res = self.session.delete(self._api(f"/backups/{filename}"), timeout=self.timeout)
        res.raise_for_status()

    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self.copies_now())

    def copies_now(self):
        return [self._copy_of(b) for b in self.list_backups() if isinstance(b, dict)]

    def delete_copy(self, copy):
        self.delete_backup(copy["name"])

    def backup(self, dest_dir):
        """Makes a backup and downloads it. The copy stays in Profilarr until
        the backup run deletes it (#304)."""
        before = [copy["name"] for copy in self.copies_now()]
        self.backup_started = False
        try:
            self.trigger_backup()
            return self.download_latest(dest_dir, before)[0]
        except _NoBackup:
            raise
        except Exception as exc:
            # Profilarr took the job (or the request reached it), but this run
            # doesn't know the backup it made: the wait ended, or the list or a
            # poll failed. Names only.
            if (self.backup_started or reached_app(exc)) and getattr(self, "made_copy", None) is None:
                note_late(self, "profilarr", before=before)
            raise
