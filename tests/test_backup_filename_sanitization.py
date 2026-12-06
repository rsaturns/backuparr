"""Tests for the os.path.basename() sanitization applied to API-sourced
backup filenames in apps/bazarr.py and apps/profilarr.py, so a malicious
filename reported by the remote app's own API can't be used to write
outside the intended destination directory."""
import io
import os
import sqlite3
import tempfile
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from apps.bazarr import BazarrApp
from apps.profilarr import ProfilarrApp, ProfilarrError


def _valid_zip_bytes():
    """Bazarr's backup: a bazarr.db with Bazarr's tables, as its check needs (#301)."""
    with tempfile.TemporaryDirectory() as work:
        db_path = os.path.join(work, "bazarr.db")
        db = sqlite3.connect(db_path)
        for table in ("system", "table_shows", "table_movies", "table_settings_languages"):
            db.execute(f"CREATE TABLE {table} (id INTEGER)")
        db.commit()
        db.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.write(db_path, "bazarr.db")
            zf.writestr("config.yaml", "auth:\n  apikey: fake-api-key\n")
        return buf.getvalue()


def test_bazarr_backup_sanitizes_malicious_filename(tmp_path):
    app = BazarrApp("http://bazarr.example", "fake-api-key")
    malicious_name = "../../etc/evil.zip"

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.iter_content = lambda chunk_size: [_valid_zip_bytes()]
    fake_response.__enter__.return_value = fake_response
    fake_response.raise_for_status = MagicMock()

    with patch.object(app, "trigger_backup", return_value=None), patch.object(
        app, "list_backups", side_effect=[[], [{"filename": malicious_name}], [{"filename": malicious_name}]]
    ), patch.object(app.session, "get", return_value=fake_response):
        dest = app.backup(str(tmp_path))

    # os.path.basename() must strip the traversal - the file lands squarely
    # inside dest_dir, never above it.
    assert os.path.dirname(dest) == str(tmp_path)
    assert os.path.basename(dest) == "evil.zip"
    assert os.path.exists(dest)
    assert not (tmp_path.parent / "evil.zip").exists()
    assert app.made_copy == {"name": "evil.zip"}  # what a later delete names


def test_profilarr_download_latest_sanitizes_malicious_filename(tmp_path):
    app = ProfilarrApp("http://profilarr.example", "fake-api-key")
    malicious_name = "/etc/evil.zip"

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.raise_for_status = MagicMock()
    fake_response.iter_content = lambda chunk_size: iter([_valid_zip_bytes()])
    fake_response.__enter__.return_value = fake_response

    with patch.object(
        app, "list_backups", return_value=[{"filename": malicious_name}]
    ), patch.object(app.session, "get", return_value=fake_response):
        dest, filename = app.download_latest(str(tmp_path))

    assert filename == "evil.zip"
    assert os.path.dirname(dest) == str(tmp_path)
    assert os.path.exists(dest)


def test_bazarr_restore_file_stays_readable_by_bazarr_under_a_private_umask(tmp_path):
    source = tmp_path / "bazarr_20261006_171108.zip"
    source.write_bytes(_valid_zip_bytes())
    bazarr_dir = tmp_path / "bazarr-backup"
    bazarr_dir.mkdir()
    app = BazarrApp("http://bazarr.example", "fake-api-key")

    previous = os.umask(0o077)
    try:
        # BACK_UP_S 0: this checks the file it places, not Bazarr coming back.
        with patch.object(app.session, "get", return_value=MagicMock()), \
             patch.object(app.session, "patch", return_value=MagicMock()), patch("apps.bazarr.BACK_UP_S", 0):
            app.restore_from_file(str(source), str(bazarr_dir))
    finally:
        os.umask(previous)

    placed = bazarr_dir / "bazarr_backup_vbazarr_20261006_171108.zip"
    assert placed.read_bytes() == source.read_bytes()
    assert placed.stat().st_mode & 0o777 == 0o644


def test_profilarr_refuses_a_download_that_isnt_an_archive(tmp_path):
    app = ProfilarrApp("http://profilarr.example", "fake-api-key")
    fake_response = MagicMock(status_code=200)
    fake_response.iter_content = lambda chunk_size: iter([b'{"error": "unauthorized"}'])
    fake_response.__enter__.return_value = fake_response
    with patch.object(app, "list_backups", return_value=[{"filename": "backup.tar.gz"}]), \
            patch.object(app.session, "get", return_value=fake_response):
        with pytest.raises(ProfilarrError, match="didn't download as a backup archive"):
            app.download_latest(str(tmp_path))


def test_profilarr_notes_a_backup_still_running_as_late(tmp_path):
    from apps.profilarr import ProfilarrStillRunning
    app = ProfilarrApp("http://profilarr.example", "fake-api-key")

    def still_running(**kwargs):
        app.backup_started = True  # Profilarr took the job
        raise ProfilarrStillRunning("profilarr: backup job timed out after 300s")

    listing = [{"filename": "backup-2026-12-01-030000.tar.gz", "size": 5, "created": "2026-12-01T03:00:00Z"}]
    with patch.object(app, "list_backups", return_value=listing), patch.object(app, "trigger_backup", still_running):
        with pytest.raises(ProfilarrStillRunning):
            app.backup(str(tmp_path))
        assert app.late_copy == {"before": ["backup-2026-12-01-030000.tar.gz"]}
        assert app.copies_now() == [{"name": "backup-2026-12-01-030000.tar.gz", "size": 5,
                                     "time": "2026-12-01T03:00:00Z"}]



def test_profilarr_never_takes_a_backup_that_was_there_before_as_this_runs(tmp_path):
    app = ProfilarrApp("http://profilarr.example", "fake-api-key")
    listing = [{"filename": "backup-2026-12-01-030000.tar.gz", "size": 5, "created": "2026-12-01T03:00:00Z"}]
    with patch.object(app, "list_backups", return_value=listing), patch.object(app, "trigger_backup", lambda: None):
        with pytest.raises(ProfilarrError, match="didn't make a new backup"):
            app.backup(str(tmp_path))
    assert getattr(app, "made_copy", None) is None


def test_profilarr_takes_the_new_backup_even_after_one_with_a_later_time(tmp_path):
    app = ProfilarrApp("http://profilarr.example", "fake-api-key")
    old = {"filename": "backup-2099-01-01-000000.tar.gz", "size": 5, "created": "2099-01-01T00:00:00Z"}
    new = {"filename": "backup-2026-12-02-030000.tar.gz", "size": 6, "created": "2026-12-02T03:00:00Z"}
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.raise_for_status = MagicMock()
    fake_response.iter_content = lambda chunk_size: iter([b"\x1f\x8b" + b"x" * 10])
    fake_response.__enter__.return_value = fake_response
    with patch.object(app, "list_backups", side_effect=[[old], [old, new]]), \
            patch.object(app, "trigger_backup", lambda: None), \
            patch.object(app.session, "get", return_value=fake_response), \
            patch("apps.profilarr.tarfile.is_tarfile", return_value=True):
        assert app.backup(str(tmp_path)).endswith("backup-2026-12-02-030000.tar.gz")


@pytest.mark.parametrize("job_failed", [False, True])
def test_profilarr_notes_a_late_backup_when_the_list_fails_but_not_when_the_job_failed(tmp_path, job_failed):
    import requests
    from apps.profilarr import _NoBackup
    app = ProfilarrApp("http://profilarr.example", "fake-api-key")
    lists = iter([[], requests.ReadTimeout("read timed out")])

    def listing():
        value = next(lists)
        if isinstance(value, Exception):
            raise value
        return value

    def trigger():
        app.backup_started = True
        if job_failed:
            raise _NoBackup("profilarr: backup job failed")

    with patch.object(app, "list_backups", listing), patch.object(app, "trigger_backup", trigger):
        with pytest.raises(Exception):
            app.backup(str(tmp_path))
    assert (getattr(app, "late_copy", None) is None) == job_failed
