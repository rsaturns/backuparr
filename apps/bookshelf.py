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
  They also refuse a PostgreSQL database, which Bookshelf's backup leaves
  out (BackupService.BackupDatabase), and another app's API v1 (Lidarr,
  Prowlarr) at the URL. Bookshelf still calls itself "Readarr" there.
- After a restore, it waits for Bookshelf to restart and checks the card's
  API key: the restored config.xml brings back the key the backup was made
  with. Bookshelf keeps the key it started with until it restarts (checked
  in the lab on 0.4.21.182), so the restart shows as a new startTime, or as
  the key that worked a moment before being refused.
"""
import logging
import re

import requests

from apps.base import poll_until
from apps.servarr import ServarrApp, ServarrError

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (0, 4, 19, 39)
# Readarr's own numbering: its builds were past 2800 when it moved to 0.4.19.
_READARR_BUILDS = 2000
# Its /system/status appName: still Readarr's, and Bookshelf's in case it
# renames itself.
_APP_NAMES = {"readarr", "bookshelf"}
# How long a restore waits for Bookshelf to come back from its restart.
# About a second in the lab; padded for a Pi.
BACK_UP_S = 5 * 60
_POLL_S = 3
# Then how long the card's own key gets to be answered.
_KEY_CHECK_S = 60
# A restarted Bookshelf redirecting the URL to a URL base it lacks: the
# backup's config.xml brought another one back.
_MOVED = "moved"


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

    def _ready(self, for_restore=False):
        """Refuses anything but a Bookshelf Backuparr can back up and
        restore. Returns its /system/status."""
        status = self._status()
        self._check_app(status)
        if str(status.get("databaseType") or "").lower() == "postgresql":
            if for_restore:
                raise BookshelfError("bookshelf: this Bookshelf keeps its data in PostgreSQL, so Backuparr can't "
                                     "restore into it.")
            raise BookshelfError("bookshelf: Bookshelf's backup leaves out a PostgreSQL database, so Backuparr "
                                 "can't back it up.")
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
        self._ready()
        return super().backup(dest_dir)

    def restore_upload(self, file_path, card_key=None):
        """Uploads the backup and restarts Bookshelf (ServarrApp), then waits
        for it to come back and checks the card's API key. card_key is the
        card's own key, None when this restore went to another URL: a saved
        key only goes to the card's own URL.

        Returns {"back": it restarted within BACK_UP_S, "staged": it didn't,
        but kept answering as before: the restore is staged until it next
        starts, "moved": it came back on another URL base, "key_ok": the
        card's key works (None: not checked), "key_changed": the key this
        restore used stopped working}."""
        status = self._ready(for_restore=True)
        # A URL already redirected to a URL base it lacks says nothing new
        # after the restart: then the checks follow it, as before.
        follow = self._redirected()
        super().restore_upload(file_path)
        logger.info("bookshelf: waiting for Bookshelf to restart...")
        answer, staged = self._restarted(status.get("startTime"), follow)
        if answer is None:
            return {"back": False, "staged": staged, "moved": False, "key_ok": None, "key_changed": None}
        if status.get("isDocker"):
            # Seen after every restart in the lab (lsio-based image, s6).
            logger.warning('bookshelf: restart Bookshelf\'s container when you can: after its own restart, the '
                           'container relaunches a second copy every few seconds ("address already in use") until then')
        moved = answer == _MOVED
        if card_key is None:
            key_ok = None
        elif card_key == self.session.headers["X-Api-Key"]:
            key_ok = answer in (200, _MOVED)  # it redirects only a key it takes; 401 for any other
        else:
            key_ok = self._key_works(card_key, follow)
            if key_ok == _MOVED:
                moved, key_ok = True, True
        return {"back": True, "staged": False, "moved": moved, "key_ok": key_ok, "key_changed": answer == 401}

    def _redirected(self):
        """Whether the URL's /system/status answers with a redirect."""
        try:
            return self.session.get(self._api("/system/status"), timeout=10, allow_redirects=False).is_redirect
        except requests.RequestException:
            return False

    def _restarted(self, started, follow):
        """(200 once Bookshelf answers with a new startTime, 401 once it
        refuses the key this restore used - only the restarted one can -,
        _MOVED once it redirects (unless follow), or None if none of those
        happens within BACK_UP_S; whether its last answer was still the old
        one: it never restarted)."""
        seen_down = False
        old = False

        def answer():
            nonlocal seen_down, old
            old = False
            try:
                res = self.session.get(self._api("/system/status"), timeout=10, allow_redirects=follow)
                body = res.json() if res.status_code == 200 else None
            except (requests.RequestException, ValueError):
                seen_down = True
                return None
            if res.status_code == 401:
                return 401
            if res.is_redirect:
                return _MOVED  # the old one answered here, so it's the restarted one
            start = body.get("startTime") if isinstance(body, dict) else None
            if res.status_code == 200 and (start != started or (started is None and seen_down)):
                return 200
            old = res.status_code == 200 and start is not None
            return None

        def waiting(seconds):
            logger.info("bookshelf: waiting for Bookshelf to restart (%ds)...", seconds)

        result = poll_until(answer, BACK_UP_S, _POLL_S, on_wait=waiting)
        return result, result is None and old

    def _key_works(self, key, follow):
        """Whether the restarted Bookshelf takes key, _MOVED when it
        redirects the URL (unless follow), or None if it doesn't answer
        within _KEY_CHECK_S."""
        def answer():
            try:
                res = self.session.get(self._api("/system/status"), headers={"X-Api-Key": key}, timeout=10,
                                       allow_redirects=follow)
            except requests.RequestException:
                return None
            if res.is_redirect:
                return _MOVED
            return {200: True, 401: False}.get(res.status_code)

        return poll_until(answer, _KEY_CHECK_S, _POLL_S)
