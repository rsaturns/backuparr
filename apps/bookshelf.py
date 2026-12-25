"""Bookshelf (#286), the revival of Readarr, on the shared Servarr driver
against Readarr's API v1 (pennydreadful/bookshelf at 3ac41f7e3142, its
0.4.21.182 images: BackupController, SystemController, BackupService).

What it adds to the shared driver:
- Test connection, each run and each restore first read /system/status
  and refuse a version before 0.4.19.39, the first that restores onto a new
  install (0.4.19.30 answered HTTP 500 there until it had made a backup).
  That refuses Readarr too: its last release is 0.4.18.2805, and its last
  nightlies, 0.4.19.2806 to 0.4.19.2811 (linuxserver/readarr:nightly), are
  refused by their build number: Bookshelf's 0.4.19 builds were .30 to .85.
  They also refuse another app's API v1 (Lidarr, Prowlarr) at the URL.
  Bookshelf still calls itself "Readarr" there. On PostgreSQL its backup
  leaves the database out (BackupService.BackupDatabase), so the shared
  driver dumps it beside the backup and restores it database first (#301).
- After a restore, it waits for Bookshelf to restart (in a container, for
  the user to restart the container: #325) and checks the card's API key:
  the restored config.xml brings back the key the backup was made with.
  Bookshelf keeps the key it started with until it restarts (checked in
  the lab on 0.4.21.182), so the restart shows as a new startTime, or as
  the key that worked a moment before being refused.
"""
import logging
import re

import requests

from apps.base import poll_until
from apps.servarr import MOVED, ServarrApp, ServarrError, UnsendableError, backup_key_changed, own_restart_loops

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (0, 4, 19, 39)
# Readarr's own numbering: its builds were past 2800 when it moved to 0.4.19.
_READARR_BUILDS = 2000
# Its /system/status appName: still Readarr's, and Bookshelf's in case it
# renames itself.
_APP_NAMES = {"readarr", "bookshelf"}
# How long a restore waits for Bookshelf to come back from its own restart,
# outside a container (#325). About a second in the lab; padded for a Pi.
BACK_UP_S = 5 * 60
_POLL_S = 3
# Then how long the card's own key gets to be answered.
_KEY_CHECK_S = 60


class BookshelfError(ServarrError):
    # Bookshelf answered, and it's one Backuparr can't use: the Restore tab's
    # version check shows the reason as it is (restore_version).
    refusal = True


def _version_tuple(version):
    text = str(version or "").strip()
    return tuple(int(part) for part in text.split(".")) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", text) else None


def _shown(name):
    """An app's name as its server sent it, safe to show and log."""
    return re.sub(r"[^A-Za-z0-9 ]", "", name)[:40].strip()


class BookshelfApp(ServarrApp):
    api_version = "v1"
    # Not Disabled for Local Addresses: its docs recommend only the login.
    other_login_fix = ("In Bookshelf, set Settings > General > Security > Authentication to Forms or Basic, and "
                       "enter that login in Settings.")

    def __init__(self, url, api_key, **kwargs):
        super().__init__("bookshelf", url, api_key, **kwargs)

    @staticmethod
    def _check_app(status):
        """Refuses another app at the URL, a Bookshelf before MIN_VERSION
        and Readarr, from its /system/status."""
        if not isinstance(status, dict):
            raise BookshelfError("bookshelf: this URL is another app, not Bookshelf - check it")
        app_name = str(status.get("appName") or "")
        if app_name.lower() not in _APP_NAMES:
            raise BookshelfError(f"bookshelf: this URL is {_shown(app_name) or 'another app'}, not Bookshelf - check it")
        version = _version_tuple(status.get("version"))
        if (version is None or version < MIN_VERSION
                or (version[:3] == (0, 4, 19) and len(version) > 3 and version[3] >= _READARR_BUILDS)):
            raise BookshelfError("bookshelf: update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported.")

    def _ready(self):
        """Refuses anything but a Bookshelf Backuparr can back up and
        restore. Returns its /system/status."""
        status = self._status()
        self._check_app(status)
        return status

    def test_connection(self):
        self._ready()
        return super().test_connection()

    def app_version(self):
        """Bookshelf's version, once it's sure the URL is Bookshelf: the
        Restore tab's version check asks this before the restore's own
        checks."""
        status = self._status()
        self._check_app(status)
        return status.get("version")

    def backup(self, dest_dir):
        return super().backup(dest_dir, status=self._ready())

    def restore_upload(self, file_path, card_key=None):
        """Uploads the backup, then waits for Bookshelf to restart and checks
        the card's API key. Bookshelf is asked to restart, then waited for
        up to BACK_UP_S, unless its own restart would loop in a container
        (servarr.own_restart_loops(), #325): then the user restarts the
        container, waited for up to servarr.START_WAIT_S. card_key is the
        card's own key, None when this restore went to another URL: a saved
        key only goes to the card's own URL.

        Returns {"container": whether the container was waited for, "back":
        it restarted in time, "staged": it didn't, but kept answering as
        before: the restore is staged until it next starts, "moved": it came
        back on another URL base, "key_ok": the card's key works (None: not
        checked), "key_refused": the key this restore used stopped working,
        "key_changed": the backup's config.xml brings back another key than
        the card's}."""
        status = self._ready()
        if str(status.get("databaseType") or "").lower() == "postgresql":
            # Its own backup always holds its SQLite database (#301).
            raise BookshelfError("bookshelf: this backup holds a SQLite database and Bookshelf now uses PostgreSQL.")
        # A URL already redirected to a URL base it lacks says nothing new
        # after the restart: then the checks follow it, as before.
        follow = self._redirected()
        container = own_restart_loops(status)
        self.upload_restore(file_path)
        new_key = self._brings_new_key(file_path)
        if container:
            answer, staged = self._wait_for_container(status.get("startTime"), follow, new_key)
        else:
            self.restart()
            logger.info("bookshelf: waiting for Bookshelf to restart...")
            answer, staged = self._restarted(status.get("startTime"), follow, BACK_UP_S, _POLL_S, new_key=new_key)
        result = {"container": container, "key_changed": backup_key_changed(file_path, card_key)}
        if answer is None:
            return {**result, "back": False, "staged": staged, "moved": False, "key_ok": None, "key_refused": None}
        moved = answer == MOVED
        if card_key is None:
            key_ok = None
        elif card_key == self.session.headers["X-Api-Key"]:
            key_ok = answer in (200, MOVED)  # it redirects only a key it takes; 401 for any other
        else:
            key_ok = self._key_works(card_key, follow)
            if key_ok == MOVED:
                moved, key_ok = True, True
        return {**result, "back": True, "staged": False, "moved": moved, "key_ok": key_ok, "key_refused": answer == 401}

    def _key_works(self, key, follow):
        """Whether the restarted Bookshelf takes key, MOVED when it
        redirects the URL (unless follow), or None if it doesn't answer
        within _KEY_CHECK_S."""
        def answer():
            try:
                res = self.session.get(self._api("/system/status"), headers={"X-Api-Key": key}, timeout=10,
                                       allow_redirects=follow)
            except UnsendableError:
                return False  # it never will be
            except requests.RequestException:
                return None
            if res.is_redirect:
                return MOVED
            return {200: True, 401: False}.get(res.status_code)

        return poll_until(answer, _KEY_CHECK_S, _POLL_S)
