"""The copy an app keeps of each backup Backuparr asks it to make (#304):
deleted only once Backuparr's own backup is confirmed good (checked, and
on at least one destination), else one copy stays in the app."""
import json
import logging
import os
import stat
from types import SimpleNamespace

import pytest
import requests

from apps.base import AppError, listed, note_copy, note_late
from backups import app_copies, archive_check, backup, manifest, runlog
from destinations import destination_util, rclone_util

URL = "http://radarr:7878"


class FakeRadarr:
    """An app that keeps each backup it makes, as Radarr does. Built afresh
    for each run, as the backup run builds its driver."""

    def __init__(self, server, url, folder=None):
        self.server, self.url, self.folder = server, url, folder

    def backup(self, dest_dir):
        number = len(self.server.made) + 1
        name = f"radarr_backup_{number}.zip"
        details = {"id": number, "size": 100 + number, "time": f"2026-12-0{number}T03:00:00Z"}
        if self.server.still_running:  # the app finishes it after Backuparr stops waiting
            if self.server.late_by_name:  # as Home Assistant: Backuparr names the backup itself
                note_late(self, "radarr", name=name)
            else:
                note_late(self, "radarr", before=[c["name"] for c in self.copies_now()])
            self.server.made.append(name)
            self.server.late.append({"name": name, **details})
            raise AppError("radarr: backup command timed out after 300s")
        self.server.copies[name] = {"name": name, **details}
        self.server.made.append(name)
        note_copy(self, "radarr", name, **details)
        self.server.events.append(("made", name))
        if self.server.download_fails:
            raise AppError("radarr: could not connect while downloading the backup")
        path = os.path.join(dest_dir, name)
        with open(path, "wb") as f:
            f.write(b"archive")
        return path

    def app_version(self):
        return "6.0.4.10291"

    def copy_place(self):
        return [self.url, self.folder]

    def copies_now(self):
        if self.server.unreachable:
            raise AppError("radarr: could not connect")
        return list(self.server.copies.values())

    def copy_present(self, copy):
        if self.server.unreachable == "http":
            raise requests.ConnectionError(f"Max retries exceeded with url: {self.url}/api?apikey=SECRETKEY")
        if self.server.unreachable:
            raise AppError("radarr: could not connect")
        return listed(copy, self.server.copies.values())

    def delete_copy(self, copy):
        if self.server.delete_fails == "http":  # requests' own text has the URL
            res = requests.Response()
            res.status_code, res.url = 500, f"{self.url}/api/v3/system/backup/1?apikey=SECRETKEY"
            raise requests.HTTPError(f"500 Server Error: Internal Server Error for url: {res.url}", response=res)
        if self.server.delete_fails:
            raise AppError("radarr: HTTP 500")
        self.server.events.append(("deleted", copy["name"]))
        del self.server.copies[copy["name"]]


@pytest.fixture
def radarr(monkeypatch):
    server = SimpleNamespace(copies={}, made=[], events=[], download_fails=False, delete_fails=False,
                             unreachable=False, check_fails=False, fail_upload=set(), cancel_at=None,
                             still_running=False, late=[], late_by_name=False)
    server.finish = lambda: [server.copies.update({c["name"]: c}) for c in server.late] and server.late.clear()
    server.cfg = {"apps": {"radarr": {"url": URL, "api_key": "k"}}, "destinations": {"local": {}, "gdrive": {}}}
    monkeypatch.setattr(backup, "enabled_apps", lambda cfg: ["radarr"])
    monkeypatch.setattr(backup, "enabled_destinations", lambda cfg: ["local", "gdrive"])
    monkeypatch.setattr(destination_util, "sync", lambda cfg: None)
    monkeypatch.setattr(destination_util, "remote_root", lambda dest_id, cfg: f"{dest_id}:")
    monkeypatch.setattr(backup, "build_app", lambda name, app_cfg: FakeRadarr(server, app_cfg["url"],
                                                                              app_cfg.get("backup_dir")))
    monkeypatch.setattr(backup, "apply_retention", lambda *args, **kwargs: None)

    def check(app, path, own_file=False):
        server.events.append(("checked",))
        if server.check_fails:
            raise archive_check.ArchiveCheckError("radarr: config.xml is missing from it")

    def copyto(src, dst):
        dest_id = dst.split(":")[0]
        if dest_id in server.fail_upload:
            raise rclone_util.RcloneError("copyto failed", "quota exceeded")
        server.events.append(("uploaded", dest_id))

    monkeypatch.setattr(archive_check, "check", check)
    monkeypatch.setattr(rclone_util, "copyto", copyto)

    def go():
        server.events.clear()
        polls = iter(range(1, 100))
        cancel = None if server.cancel_at is None else (lambda: next(polls) >= server.cancel_at)
        return backup.run_backup(server.cfg, should_cancel=cancel, only="radarr")

    server.go = go
    return server


def kept_name():
    entry = app_copies.kept("radarr")
    return entry and entry["copy"]["name"]


# ------------------------------------------------- one run, in order ----

def test_the_copy_is_deleted_after_the_check_and_the_uploads(radarr):
    ok, failed = radarr.go()
    assert (ok, failed) == (["radarr"], [])
    assert radarr.events == [("made", "radarr_backup_1.zip"), ("checked",), ("uploaded", "local"),
                             ("uploaded", "gdrive"), ("deleted", "radarr_backup_1.zip")]
    assert radarr.copies == {} and kept_name() is None


def test_one_upload_that_works_is_enough(radarr):
    radarr.fail_upload = {"local"}
    ok, failed = radarr.go()
    assert failed == ["radarr: failed on local: quota exceeded"]
    assert radarr.events[-1] == ("deleted", "radarr_backup_1.zip") and radarr.copies == {}


def test_the_copy_stays_when_every_upload_fails(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert "radarr_backup_1.zip" in radarr.copies and ("deleted", "radarr_backup_1.zip") not in radarr.events
    assert app_copies.kept("radarr")["checked"] is True and kept_name() == "radarr_backup_1.zip"
    assert "radarr: radarr_backup_1.zip stays in Radarr until a backup works, then Backuparr deletes it" in caplog.text


def test_the_copy_stays_when_the_full_check_fails(radarr):
    radarr.check_fails = True
    ok, failed = radarr.go()
    assert len(failed) == 1 and "config.xml is missing from it" in failed[0]
    assert not any(event[0] == "uploaded" for event in radarr.events)
    assert "radarr_backup_1.zip" in radarr.copies
    assert app_copies.kept("radarr")["checked"] is False


def test_the_copy_is_remembered_and_named_when_the_download_fails(radarr, caplog):
    radarr.download_fails = True
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert kept_name() == "radarr_backup_1.zip" and "radarr_backup_1.zip" in radarr.copies
    assert "radarr: the app saved this backup as radarr_backup_1.zip" in caplog.text


def test_a_kept_copy_is_deleted_after_the_next_good_backup(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.fail_upload = set()
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert ("deleted", "radarr_backup_1.zip") in radarr.events and ("deleted", "radarr_backup_2.zip") in radarr.events
    assert radarr.copies == {} and kept_name() is None
    assert "deleted radarr_backup_1.zip from Radarr, the copy an earlier run left there" in caplog.text


def test_the_saved_record_is_private_and_holds_no_url(radarr, tmp_path):
    radarr.cfg["apps"]["radarr"]["url"] = "http://admin:hunter2@radarr:7878"
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    path = app_copies.path()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    text = open(path, encoding="utf-8").read()
    assert "hunter2" not in text and "radarr:7878" not in text
    assert json.loads(text)["apps"]["radarr"]["copy"]["name"] == "radarr_backup_1.zip"


def test_an_app_that_keeps_no_copy_tracks_nothing(radarr, monkeypatch):
    class Sabnzbd(FakeRadarr):
        def backup(self, dest_dir):
            path = os.path.join(dest_dir, "out.zip")
            with open(path, "wb") as f:
                f.write(b"archive")
            return path

    monkeypatch.setattr(backup, "build_app", lambda name, app_cfg: Sabnzbd(radarr, URL))
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    assert not os.path.exists(app_copies.path())


# ------------------------------------------------------- cancelled runs ----

def test_cancelled_before_any_upload_the_copy_stays(radarr):
    radarr.cancel_at = 2  # the first poll is before the app; the second, before the first upload
    ok, failed = radarr.go()
    assert failed == ["run cancelled"]
    assert not any(event[0] == "uploaded" for event in radarr.events)
    assert kept_name() == "radarr_backup_1.zip" and "radarr_backup_1.zip" in radarr.copies


def test_cancelled_between_two_uploads_the_backup_is_recorded_and_the_copy_deleted(radarr):
    radarr.cancel_at = 3  # after the first upload, before the second
    ok, failed = radarr.go()
    assert (ok, failed) == ([], ["run cancelled"])
    assert radarr.events[-2:] == [("uploaded", "local"), ("deleted", "radarr_backup_1.zip")]
    saved = runlog.latest()["radarr"]
    assert saved["ok"] is False and saved["error"] == "the run was cancelled"
    assert saved["destinations"] == {"local": {"ok": True, "error": None}, "gdrive": None}
    entry = manifest.get("radarr", saved["file"])
    assert entry["destinations"] == ["local"] and entry["backuparr_version"] and entry["app_version"] == "6.0.4.10291"
    assert radarr.copies == {} and kept_name() is None


def test_an_upload_that_failed_before_the_run_was_cancelled_is_still_said(radarr):
    radarr.fail_upload, radarr.cancel_at = {"local"}, 3
    ok, failed = radarr.go()
    assert (ok, failed) == ([], ["radarr: failed on local: quota exceeded", "run cancelled"])
    assert runlog.latest()["radarr"]["error"] == "the run was cancelled; failed on local: quota exceeded"
    assert kept_name() == "radarr_backup_1.zip"


# --------------------------------------------- at most one kept copy ----

def test_repeated_failed_runs_never_leave_more_than_one_copy(radarr):
    radarr.fail_upload = {"local", "gdrive"}
    for _ in range(3):
        radarr.go()
    assert list(radarr.copies) == ["radarr_backup_3.zip"] and kept_name() == "radarr_backup_3.zip"


def test_a_newer_copy_takes_the_place_of_one_that_failed_its_check(radarr):
    radarr.check_fails = True
    radarr.go()
    radarr.check_fails, radarr.fail_upload = False, {"local", "gdrive"}
    radarr.go()
    assert list(radarr.copies) == ["radarr_backup_2.zip"]
    assert app_copies.kept("radarr")["checked"] is True


def test_a_newer_copy_that_failed_its_check_is_deleted_and_the_kept_one_stays(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.check_fails = True
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert list(radarr.copies) == ["radarr_backup_1.zip"] and kept_name() == "radarr_backup_1.zip"
    assert "deleted radarr_backup_2.zip from Radarr: the copy an earlier run left there (radarr_backup_1.zip) " \
           "stays instead" in caplog.text


def test_with_no_older_copy_an_unchecked_one_stays(radarr):
    radarr.download_fails = True
    radarr.go()
    radarr.go()
    assert list(radarr.copies) == ["radarr_backup_1.zip"] and kept_name() == "radarr_backup_1.zip"


# ------------------------------------- only the right copy is deleted ----

@pytest.mark.parametrize("change", [
    lambda cfg: cfg["apps"]["radarr"].update(url="http://radarr-new:7878"),
    lambda cfg: cfg["apps"]["radarr"].update(backup_dir="/backups/other"),
])
def test_a_kept_copy_is_left_once_the_card_points_elsewhere(radarr, caplog, change):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.fail_upload = set()
    change(radarr.cfg)
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert list(radarr.copies) == ["radarr_backup_1.zip"] and kept_name() is None
    assert "radarr: radarr_backup_1.zip stays where an earlier run left it: Radarr's address or folder has " \
           "changed since" in caplog.text


@pytest.mark.parametrize("detail, value", [("id", 99), ("size", 1), ("time", "2026-12-09T03:00:00Z"), ("name", None)])
def test_a_kept_copy_whose_details_changed_is_left_and_no_longer_tracked(radarr, caplog, detail, value):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    if detail == "name":  # renamed in the app
        radarr.copies["renamed.zip"] = {**radarr.copies.pop("radarr_backup_1.zip"), "name": "renamed.zip"}
    else:
        radarr.copies["radarr_backup_1.zip"][detail] = value
    radarr.fail_upload = set()
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert ("deleted", "radarr_backup_1.zip") not in radarr.events and ("deleted", "renamed.zip") not in radarr.events
    assert len(radarr.copies) == 1 and kept_name() is None
    assert "radarr_backup_1.zip isn't in Radarr as an earlier run left it" in caplog.text


def test_a_kept_copy_is_checked_again_after_the_app_couldnt_say(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.fail_upload, radarr.unreachable = set(), True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        assert radarr.go()[0] == ["radarr"]
    assert "couldn't check radarr_backup_1.zip in Radarr" in caplog.text
    assert kept_name() == "radarr_backup_1.zip"
    radarr.unreachable = False
    radarr.go()
    assert radarr.copies == {} and kept_name() is None


def test_a_kept_copy_where_the_card_no_longer_points_doesnt_count(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.cfg["apps"]["radarr"]["url"] = "http://radarr-new:7878"
    radarr.check_fails = True  # a copy that failed its check, but the only one at the new address
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert sorted(radarr.copies) == ["radarr_backup_1.zip", "radarr_backup_2.zip"]
    assert kept_name() == "radarr_backup_2.zip"
    assert "radarr_backup_1.zip stays where an earlier run left it" in caplog.text


# ------------------------------------------------------ failed deletes ----

def test_a_failed_delete_is_a_warning_and_is_tried_again_after_the_next_good_backup(radarr, caplog):
    radarr.delete_fails = True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        ok, failed = radarr.go()
    assert (ok, failed) == (["radarr"], []) and runlog.latest()["radarr"]["ok"] is True
    assert "couldn't delete radarr_backup_1.zip from Radarr (HTTP 500) - Backuparr tries again after the next " \
           "backup that works" in caplog.text
    assert kept_name() == "radarr_backup_1.zip"
    radarr.delete_fails = False
    radarr.go()
    assert radarr.copies == {} and kept_name() is None


def test_when_both_deletes_fail_this_runs_copy_is_tracked_and_the_other_named(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.fail_upload, radarr.delete_fails = set(), True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert kept_name() == "radarr_backup_2.zip"
    assert "radarr: couldn't delete radarr_backup_1.zip from Radarr (HTTP 500) - it stays there, and Backuparr no " \
           "longer tracks it: delete it there" in caplog.text
    assert "radarr_backup_1.zip from Radarr (HTTP 500) - Backuparr tries again" not in caplog.text


def test_a_copy_that_couldnt_be_deleted_after_a_failed_run_is_named(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.check_fails, radarr.delete_fails = True, True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert "couldn't delete radarr_backup_2.zip from Radarr (HTTP 500) - delete it there" in caplog.text
    assert kept_name() == "radarr_backup_1.zip"


def test_errors_in_the_log_never_carry_the_apps_url_or_key(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.fail_upload, radarr.unreachable, radarr.delete_fails = set(), "http", "http"
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert "couldn't check radarr_backup_1.zip in Radarr (couldn't connect" in caplog.text
    assert "couldn't delete radarr_backup_2.zip from Radarr (radarr:7878 had an internal error (HTTP 500)" \
        in caplog.text
    assert "SECRETKEY" not in caplog.text and "/api" not in caplog.text


# ------------------------------------------------------------ the file ----

def test_an_unreadable_file_is_only_a_warning(radarr, caplog):
    with open(app_copies.path(), "w", encoding="utf-8") as f:
        f.write("{not json")
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        assert radarr.go() == (["radarr"], [])
    assert "earlier runs' copies are no longer tracked" in caplog.text


def test_a_file_that_cant_be_written_never_fails_the_run(radarr, monkeypatch, caplog):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(app_copies.atomic_file, "write_private", full)
    radarr.fail_upload = {"local", "gdrive"}
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert "couldn't save which copy stays in Radarr (No space left on device), so Backuparr won't delete " \
           "radarr_backup_1.zip later - delete it there once a backup works" in caplog.text
    assert "until a backup works, then Backuparr deletes it" not in caplog.text


def test_reset_forgets_the_kept_copies(authed_client, isolated_webui):
    app_copies._set("radarr", {"place": "x", "checked": True, "copy": {"name": "radarr_backup_1.zip"}})
    assert app_copies.kept("radarr")
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert app_copies.kept("radarr") is None


# ------------------------------------------------- review fixes (#304) ----

def test_a_newer_unchecked_copy_stays_when_the_kept_one_is_gone(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    del radarr.copies["radarr_backup_1.zip"]  # deleted in the app, or by its own cleanup
    radarr.download_fails = True
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert list(radarr.copies) == ["radarr_backup_2.zip"] and kept_name() == "radarr_backup_2.zip"
    assert "radarr_backup_1.zip isn't in Radarr as an earlier run left it" in caplog.text


def test_a_newer_unchecked_copy_isnt_deleted_when_the_kept_one_cant_be_checked(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.download_fails, radarr.unreachable = True, True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert sorted(radarr.copies) == ["radarr_backup_1.zip", "radarr_backup_2.zip"]
    assert kept_name() == "radarr_backup_1.zip"
    assert "radarr_backup_2.zip stays in Radarr, and Backuparr doesn't track it" in caplog.text


@pytest.fixture
def same_copy_again(radarr, monkeypatch):
    """Run 1 keeps radarr_backup_1.zip; later runs get that copy again, as when
    Radarr folds the command into a scheduled backup and the newest manual
    one is the kept copy."""
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()

    def again(self, dest_dir):
        copy = self.server.copies["radarr_backup_1.zip"]
        note_copy(self, "radarr", copy["name"], **{k: v for k, v in copy.items() if k != "name"})
        path = os.path.join(dest_dir, copy["name"])
        with open(path, "wb") as f:
            f.write(b"archive")
        return path

    monkeypatch.setattr(FakeRadarr, "backup", again)
    return radarr


def test_the_kept_copy_given_again_to_a_failed_run_stays_the_one_copy(same_copy_again, caplog):
    with caplog.at_level(logging.INFO, logger="backuparr"):
        same_copy_again.go()
    assert list(same_copy_again.copies) == ["radarr_backup_1.zip"] and kept_name() == "radarr_backup_1.zip"
    assert ("deleted", "radarr_backup_1.zip") not in same_copy_again.events


def test_the_kept_copy_given_again_to_a_good_run_is_deleted_once(same_copy_again, caplog):
    same_copy_again.fail_upload = set()
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        same_copy_again.go()
    assert same_copy_again.copies == {} and kept_name() is None
    assert same_copy_again.events.count(("deleted", "radarr_backup_1.zip")) == 1
    assert "couldn't" not in caplog.text and "isn't in" not in caplog.text


def test_a_late_backup_found_by_its_name_is_deleted_after_a_good_run(radarr, caplog):
    radarr.late_by_name = radarr.still_running = True
    radarr.copies["radarr_backup_users.zip"] = {"name": "radarr_backup_users.zip", "id": 50}  # the user's own
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert app_copies.kept("radarr")["late"] == {"name": "radarr_backup_1.zip"}
    assert "if Radarr finishes radarr_backup_1.zip, the next run deletes it once a backup works" in caplog.text
    radarr.finish()
    radarr.still_running = False
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert list(radarr.copies) == ["radarr_backup_users.zip"] and kept_name() is None
    assert "found radarr_backup_1.zip in Radarr, the backup an earlier run stopped waiting for" in caplog.text


def test_a_late_backup_that_cant_be_told_apart_is_named_never_deleted(radarr, caplog):
    radarr.still_running = True
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert app_copies.kept("radarr")["late"] == {"before": []}
    assert "the next run names it in the log, for you to delete" in caplog.text
    assert "deletes it" not in caplog.text
    radarr.finish()
    radarr.still_running = False
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert list(radarr.copies) == ["radarr_backup_1.zip"] and kept_name() is None
    assert "Radarr has a new backup since an earlier run stopped waiting (radarr_backup_1.zip). Backuparr can't " \
           "tell whether one is its own, so it leaves it" in caplog.text


def test_a_backup_the_user_makes_after_a_late_run_is_never_deleted(radarr):
    radarr.still_running = True
    radarr.go()
    radarr.late.clear()  # the app never finished it
    radarr.copies["radarr_backup_users.zip"] = {"name": "radarr_backup_users.zip", "id": 50}
    radarr.still_running = False
    radarr.go()
    assert list(radarr.copies) == ["radarr_backup_users.zip"] and kept_name() is None


def test_a_late_backup_that_never_appears_is_let_go(radarr, caplog):
    radarr.still_running = True
    radarr.go()
    radarr.still_running = False
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert radarr.copies == {} and app_copies.kept("radarr") is None
    assert "no other new backup in Radarr since an earlier run stopped waiting: it didn't finish it, or it's this " \
           "run's own copy (radarr_backup_2.zip)" in caplog.text


def test_with_two_new_backups_since_a_late_one_none_is_deleted(radarr, caplog):
    radarr.still_running = True
    radarr.go()
    radarr.finish()
    radarr.copies["radarr_backup_users.zip"] = {"name": "radarr_backup_users.zip", "id": 50}  # made meanwhile
    radarr.still_running = False
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert sorted(radarr.copies) == ["radarr_backup_1.zip", "radarr_backup_users.zip"] and kept_name() is None
    assert "has new backups since an earlier run stopped waiting (radarr_backup_1.zip, radarr_backup_users.zip). " \
           "Backuparr can't tell whether one is its own, so it leaves them" in caplog.text


def test_a_late_backup_is_looked_for_again_when_the_app_cant_say(radarr):
    radarr.late_by_name = radarr.still_running = True
    radarr.go()
    radarr.finish()
    radarr.still_running, radarr.unreachable = False, True
    radarr.go()
    assert app_copies.kept("radarr")["late"] == {"name": "radarr_backup_1.zip"}
    radarr.unreachable = False
    radarr.go()
    assert radarr.copies == {} and app_copies.kept("radarr") is None


def test_a_late_run_after_the_card_moved_tracks_the_late_backup(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.cfg["apps"]["radarr"]["url"] = "http://radarr-new:7878"
    radarr.late_by_name = radarr.still_running = True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert app_copies.kept("radarr")["late"] == {"name": "radarr_backup_2.zip"}
    assert "radarr_backup_1.zip stays where an earlier run left it" in caplog.text


def test_a_late_backup_while_a_copy_is_kept_is_named_not_tracked(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.still_running = True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert kept_name() == "radarr_backup_1.zip"
    assert "if Radarr finishes this backup, Backuparr won't look for it, as it already keeps radarr_backup_1.zip - " \
           "check its backups there later" in caplog.text
    assert "next run" not in caplog.text  # one thing said about it, not two


def test_a_failed_check_of_the_kept_copy_says_once_what_happens_to_it(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.unreachable = True  # the new copy passed its check, but every upload fails again
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert "couldn't check radarr_backup_1.zip in Radarr (could not connect) - it stays there, and Backuparr no " \
           "longer tracks it: delete it there" in caplog.text
    assert "tries again" not in caplog.text
    assert kept_name() == "radarr_backup_2.zip"


def test_the_file_goes_once_nothing_is_kept(radarr):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    assert os.path.exists(app_copies.path())
    radarr.fail_upload = set()
    radarr.go()
    assert not os.path.exists(app_copies.path())


def test_a_copy_kept_for_an_app_thats_off_is_named_and_let_go(radarr, monkeypatch, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    monkeypatch.setattr(backup, "enabled_apps", lambda cfg: ["sonarr"])
    radarr.cfg["apps"]["sonarr"] = {"url": "http://sonarr:8989", "api_key": "k"}
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        backup.run_backup(radarr.cfg, only="sonarr")
    assert app_copies.kept("radarr") is None and "radarr_backup_1.zip" in radarr.copies
    assert "radarr: radarr_backup_1.zip stays in Radarr: it's turned off or removed in Backuparr, so Backuparr no " \
           "longer tracks it - delete it there" in caplog.text


def test_an_empty_file_left_behind_goes_at_the_next_run(radarr):
    with open(app_copies.path(), "w", encoding="utf-8") as f:
        f.write('{"apps": {}, "schema": 1}')
    radarr.go()
    assert not os.path.exists(app_copies.path())


def test_a_late_backup_named_by_backuparr_is_named_in_the_log_when_a_copy_is_kept(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    radarr.late_by_name = radarr.still_running = True
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert kept_name() == "radarr_backup_1.zip"
    assert "if Radarr finishes radarr_backup_2.zip, it stays there, as Backuparr already keeps radarr_backup_1.zip " \
           "- delete it there" in caplog.text


@pytest.mark.parametrize("entry", [
    {"place": "x", "late": {}},
    {"place": "x", "copy": {"id": 1}},
    {"late": {"name": "radarr_backup_1.zip"}},
    {"place": "x", "late": {"before": [1, 2]}},
])
def test_an_entry_backuparr_doesnt_write_is_ignored_and_the_run_still_tidies(radarr, caplog, entry):
    with open(app_copies.path(), "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "apps": {"radarr": entry}}, f)
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        assert radarr.go() == (["radarr"], [])
    assert radarr.copies == {} and not os.path.exists(app_copies.path())
    assert "left out what app_copies.json held for radarr, as it isn't what Backuparr writes" in caplog.text
    assert "couldn't tidy up" not in caplog.text


def test_packed_and_cleaned_keep_only_what_backuparr_writes():
    good = {"radarr": {"place": "x", "checked": True, "copy": {"name": "a.zip", "id": 1}},
            "homeassistant": {"place": "y", "checked": False, "late": {"name": "Backuparr 1"}},
            "jellyfin": {"place": "z", "checked": False, "late": {"before": ["b.zip"]}}}
    with open(app_copies.path(), "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "apps": {**good, "sonarr": {"place": "w", "late": {}}}}, f)
    assert json.loads(app_copies.packed())["apps"] == good
    assert app_copies.cleaned(app_copies.packed()) == (app_copies.packed(), False)
    data, left_out = app_copies.cleaned(json.dumps({"apps": {**good, "sonarr": {"late": {}}}}).encode())
    assert json.loads(data)["apps"] == good and left_out
    for bad in (b"[]", b"{}", b"not json", json.dumps({"apps": {"radarr": {"place": "x", "late": {}}}}).encode()):
        assert app_copies.cleaned(bad) == (None, True)
    assert app_copies.cleaned(None) == (None, False)


def test_a_bad_entry_is_dropped_at_the_start_of_a_run_and_good_ones_stay(radarr, caplog):
    radarr.fail_upload = {"local", "gdrive"}
    radarr.go()
    data = json.load(open(app_copies.path()))
    data["apps"]["sonarr"] = {"place": "x", "late": {}}
    with open(app_copies.path(), "w") as f:
        json.dump(data, f)
    radarr.fail_upload = set()
    radarr.copies["radarr_backup_users.zip"] = {"name": "radarr_backup_users.zip"}
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert "left out what app_copies.json held for sonarr" in caplog.text
    assert list(radarr.copies) == ["radarr_backup_users.zip"] and not os.path.exists(app_copies.path())


def test_a_late_backup_known_only_by_the_list_is_never_named_as_a_file(radarr, monkeypatch, caplog):
    radarr.still_running = True
    radarr.go()
    assert app_copies.dropped_by(None, lambda app_id: "Radarr") == [
        "Backuparr no longer looks for a backup Radarr may have made after an earlier run stopped waiting: check its "
        "backups there."]
    monkeypatch.setattr(backup, "enabled_apps", lambda cfg: ["sonarr"])
    radarr.cfg["apps"]["sonarr"] = {"url": "http://sonarr:8989", "api_key": "k"}
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        backup.run_backup(radarr.cfg, only="sonarr")
    assert "Radarr is turned off or removed in Backuparr, so Backuparr no longer looks for a backup it may have made " \
           "after an earlier run stopped waiting - check its backups there" in caplog.text
    assert "the backup an earlier run stopped waiting for stays" not in caplog.text


def test_a_second_late_run_reports_the_first_then_keeps_its_own_list(radarr, caplog):
    radarr.still_running = True
    radarr.go()
    radarr.finish()  # Radarr finishes the first one
    with caplog.at_level(logging.INFO, logger="backuparr"):
        radarr.go()
    assert "Radarr has a new backup since an earlier run stopped waiting (radarr_backup_1.zip)" in caplog.text
    assert app_copies.kept("radarr")["late"] == {"before": ["radarr_backup_1.zip"]}
    assert "radarr_backup_1.zip" in radarr.copies  # named, never deleted


def test_a_late_backup_given_up_on_is_never_named_as_a_file(radarr, caplog):
    radarr.still_running = True
    radarr.go()  # a late backup, known only by the list before
    radarr.still_running, radarr.unreachable = False, True  # it can't be looked for...
    radarr.fail_upload = {"local", "gdrive"}  # ...and this run keeps its own copy instead
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        radarr.go()
    assert kept_name() == "radarr_backup_2.zip"
    assert "radarr: Backuparr no longer looks for a backup Radarr may have made after an earlier run stopped " \
           "waiting - check its backups there" in caplog.text
    assert "stopped waiting for stays" not in caplog.text
