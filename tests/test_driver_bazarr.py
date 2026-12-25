"""Bazarr's driver: its own backup, read back whole, and its restore, which
restarts Bazarr inside the restore request (a dropped connection - or a
reverse proxy's gateway error for it - means it started), then waits for
Bazarr to answer again and checks the API key (#301). Bazarr on PostgreSQL:
tests/test_bazarr_postgres.py."""
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from apps.bazarr import BazarrApp, BazarrError

# Bazarr's own tables (apps/bazarr.py), as its database has them.
TABLES = ("system", "table_shows", "table_movies", "table_settings_languages")
CONFIG = "auth:\n  apikey: card-key\n"
# Bazarr on PostgreSQL with its settings in config.yaml, as its wiki sets it up.
PG_CONFIG = "auth:\n  apikey: card-key\npostgresql:\n  database: bazarr\n  enabled: true\n  host: postgres\n"


def reply(status, data=None):
    res = requests.Response()
    res.status_code = status
    if data is not None:
        res._content = json.dumps(data).encode()
    return res


def backup_zip_bytes(database="sqlite", config=CONFIG, tables=TABLES):
    """Bazarr's backup zip: config.yaml and, for "sqlite", a bazarr.db with
    tables; "empty" an empty bazarr.db, as Bazarr makes with its PostgreSQL
    settings in environment variables; "none" no bazarr.db, as on
    PostgreSQL."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        if database == "sqlite":
            with tempfile.TemporaryDirectory() as work:
                path = os.path.join(work, "bazarr.db")
                db = sqlite3.connect(path)
                for table in tables:
                    db.execute(f"CREATE TABLE {table} (id INTEGER)")
                db.commit()
                db.close()
                archive.write(path, "bazarr.db")
        elif database == "empty":
            archive.writestr("bazarr.db", b"")
        archive.writestr("config.yaml", config)
    return buffer.getvalue()


class FakeRestore:
    """Bazarr's status and restore requests, as Bazarr 1.6.2 answered them in
    #301's lab trial. after: what its status says once the restore was
    asked for - "restarted" (a new start time), "key refused" (the restored
    settings brought another API key), "down" or "same" (it never
    restarted)."""

    def __init__(self, engine="Sqlite 3.53.4", patch_result=None, after="restarted", status_error=None,
                 no_start_time=False):
        self.engine, self.patch_result, self.after, self.status_error = engine, patch_result, after, status_error
        self.no_start_time = no_start_time  # Bazarr before 1.1.0
        self.patched = []
        self.deleted = []
        self.after_calls = 0

    def get(self, url, **kwargs):
        assert url.endswith("/api/system/status"), url
        if self.status_error:
            raise self.status_error
        if self.patched and self.after == "key refused":
            return reply(401)
        if self.patched and self.after == "down":
            raise requests.ConnectionError("refused")
        if self.patched and self.after == "down, then up":
            self.after_calls += 1
            if self.after_calls == 1:
                raise requests.ConnectionError("refused")
        started = 200.0 if self.patched and self.after == "restarted" else 100.0
        data = {"bazarr_version": "1.6.2", "database_engine": self.engine, "start_time": started}
        if self.no_start_time:
            del data["start_time"]
        return reply(200, {"data": data})

    def delete(self, url, params=None, headers=None, **kwargs):
        self.deleted.append((params["filename"], (headers or {}).get("X-API-KEY")))
        return reply(204)

    def patch(self, url, params=None, **kwargs):
        self.patched.append(params["filename"])
        if isinstance(self.patch_result, Exception):
            raise self.patch_result
        return self.patch_result if self.patch_result is not None else reply(204)


@pytest.fixture
def restore(tmp_path, monkeypatch):
    source = tmp_path / "bazarr_20261028_210819.zip"
    target_dir = tmp_path / "bazarr-backup"
    target_dir.mkdir()
    # Never back: no 5-minute wait in a test.
    monkeypatch.setattr("apps.bazarr.BACK_UP_S", 0)

    def run(database="sqlite", card_key="card-key", elsewhere=False, config=CONFIG, **fake):
        source.write_bytes(backup_zip_bytes(database, config=config))
        app = BazarrApp("http://bazarr.example", "card-key")
        app.session = FakeRestore(**fake)
        return (app.restore_from_file(str(source), str(target_dir), card_key=card_key, elsewhere=elsewhere),
                app.session)

    run.source, run.target_dir = source, target_dir
    run.placed = target_dir / "bazarr_backup_vbazarr_20261028_210819.zip"
    return run


@pytest.mark.parametrize("status", [502, 503, 504, 520, 524])
def test_a_proxy_gateway_error_during_the_restart_counts_as_started(restore, status, caplog):
    caplog.set_level("INFO")
    result, _ = restore(patch_result=reply(status))
    assert result["back"] is True and f"HTTP {status}" in caplog.text


def test_a_dropped_connection_during_the_restart_counts_as_started(restore):
    result, fake = restore(patch_result=requests.exceptions.ConnectionError("reset"))
    assert result == {"back": True, "key_ok": True, "settings_only": False, "elsewhere": False}
    assert fake.patched == ["bazarr_backup_vbazarr_20261028_210819.zip"]


def test_other_errors_from_the_restore_request_still_fail(restore):
    with pytest.raises(requests.exceptions.HTTPError):
        restore(patch_result=reply(500))


def test_an_unreachable_bazarr_fails_before_anything_is_placed_or_sent(restore):
    with pytest.raises(requests.exceptions.ConnectionError):
        restore(status_error=requests.exceptions.ConnectionError("refused"))
    assert list(restore.target_dir.iterdir()) == []


def test_the_restore_waits_for_bazarr_to_answer_again_and_checks_the_key(restore):
    result, _ = restore(after="key refused")
    assert (result["back"], result["key_ok"]) == (True, False)
    result, _ = restore(after="down")
    assert (result["back"], result["key_ok"]) == (False, None)
    # Still answering as before, with its old start time: it never restarted.
    result, _ = restore(after="same")
    assert result["back"] is False


def test_a_bazarr_reporting_no_start_time_is_back_once_it_was_seen_down(restore, monkeypatch):
    """Bazarr before 1.1.0's status has no start_time."""
    monkeypatch.setattr("apps.bazarr.BACK_UP_S", 2)
    monkeypatch.setattr("apps.base.time.sleep", lambda seconds: None)
    result, _ = restore(no_start_time=True, after="down, then up")
    assert (result["back"], result["key_ok"]) == (True, True)
    # Never seen down: it hasn't restarted yet.
    result, _ = restore(no_start_time=True, after="same")
    assert result["back"] is False


def test_a_link_bazarr_left_at_the_archives_name_is_never_written_through(restore, tmp_path):
    """GHSA-r2gf-f7v8-j7g2."""
    outside = tmp_path / "auth.json"
    outside.write_text("Backuparr's login")
    restore.placed.symlink_to(outside)
    with pytest.raises(BazarrError, match="is a link - Backuparr won't write through it$"):
        restore()
    assert outside.read_text() == "Backuparr's login"


def test_the_archive_is_placed_readable_to_bazarr(restore):
    restore()
    assert restore.placed.read_bytes() == restore.source.read_bytes()
    assert restore.placed.stat().st_mode & 0o777 == 0o644


def test_a_sqlite_backup_onto_bazarr_on_postgresql_is_refused(restore):
    with pytest.raises(BazarrError, match=r"^bazarr: this backup holds a SQLite database and Bazarr now uses "
                                          r"PostgreSQL\.$"):
        restore(engine="Postgresql 18.7")
    assert list(restore.target_dir.iterdir()) == []


@pytest.mark.parametrize("database", ["none", "empty"])
def test_a_backup_without_a_database_onto_bazarr_on_sqlite_is_refused(restore, database):
    """Bazarr's restore would put an empty bazarr.db in place of its database,
    or, with none, restore nothing (#301)."""
    with pytest.raises(BazarrError, match="this backup holds no database, and Bazarr on SQLite restores its settings "
                                          "only with one"):
        restore(database)
    assert list(restore.target_dir.iterdir()) == []


def test_a_settings_only_backup_onto_bazarr_on_postgresql_gets_an_empty_database(restore, monkeypatch):
    """As 3.0.x made of a Bazarr on PostgreSQL: Bazarr's restore needs a
    bazarr.db, and on PostgreSQL leaves it unused (#301)."""
    seen = {}
    real = BazarrApp._wait_back

    def look(self, before):
        with zipfile.ZipFile(restore.placed) as placed:
            seen.update({name: placed.read(name) for name in placed.namelist()})
        return real(self, before)

    monkeypatch.setattr(BazarrApp, "_wait_back", look)
    result, _ = restore("none", engine="Postgresql 18.7", config=PG_CONFIG)
    assert result["settings_only"] is True and result["back"] is True
    assert sorted(seen) == ["bazarr.db", "config.yaml"]
    assert seen["bazarr.db"] == b"" and seen["config.yaml"] == PG_CONFIG.encode()


def test_an_empty_database_from_environment_variables_is_handed_over_as_it_is(restore, monkeypatch):
    seen = {}
    real = BazarrApp._wait_back

    def look(self, before):
        seen["bytes"] = restore.placed.read_bytes()
        return real(self, before)

    monkeypatch.setattr(BazarrApp, "_wait_back", look)
    result, _ = restore("empty", engine="Postgresql 18.7")
    assert result["settings_only"] is True and seen["bytes"] == restore.source.read_bytes()


def test_a_settings_only_backup_naming_a_database_isnt_restored_to_a_different_target(restore):
    """Its settings would point that Bazarr at the original database (#328's review)."""
    with pytest.raises(BazarrError, match="name a PostgreSQL database and would point that Bazarr at it, so they "
                                          "aren't restored to a different target"):
        restore("none", engine="Postgresql 18.7", config=PG_CONFIG, card_key=None, elsewhere=True)
    assert list(restore.target_dir.iterdir()) == []
    # Without settings naming one (environment variables), it goes ahead.
    result, _ = restore("empty", engine="Postgresql 18.7", card_key=None, elsewhere=True)
    assert result["back"] is True


def test_a_sqlite_era_settings_only_backup_onto_bazarr_on_postgresql_is_refused(restore):
    """No bazarr.db at all, and PostgreSQL off: Bazarr's own SQLite backup
    had failed. It would move Bazarr back to SQLite (#328's review)."""
    with pytest.raises(BazarrError, match="its settings would move Bazarr from PostgreSQL to SQLite"):
        restore("none", engine="Postgresql 18.7")
    assert list(restore.target_dir.iterdir()) == []


def test_the_live_status_decides_what_bazarr_uses(restore):
    """Not the Restore tab's earlier check (#328's review)."""
    with pytest.raises(BazarrError, match="now uses PostgreSQL"):
        restore(engine="Postgresql 18.7")


def test_the_copy_bazarr_was_given_is_deleted_once_it_is_back(restore):
    """Bazarr lists it among its own backups (#328's review)."""
    _, fake = restore()
    assert fake.deleted == [("bazarr_backup_vbazarr_20261028_210819.zip", None)]
    # The restored settings brought another key: that one deletes it.
    _, fake = restore(after="key refused", config="auth:\n  apikey: old-key\n")
    assert fake.deleted == [("bazarr_backup_vbazarr_20261028_210819.zip", "old-key")]
    # Not back: nothing to ask.
    _, fake = restore(after="down")
    assert fake.deleted == []


def test_a_restore_to_another_url_says_so(restore):
    result, _ = restore(card_key=None)
    assert result["elsewhere"] is True


# --- backup: the downloaded zip must read back intact ---------------------------

def zip_bytes(corrupt=False):
    """Bazarr's SQLite backup, with a stored member to damage: a CRC
    mismatch with the same central directory."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(backup_zip_bytes())) as source, \
            zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name in source.namelist():
            archive.writestr(name, source.read(name))
        archive.writestr("notes.txt", b"A" * 100)
    data = buffer.getvalue()
    return data.replace(b"A" * 100, b"A" * 99 + b"B", 1) if corrupt else data


class FakeBazarr:
    def __init__(self, downloads, engine="Sqlite 3.53.4"):
        self.downloads = downloads
        self.engine = engine
        self.listed = 0
        self.deleted = []

    def get(self, url, **kwargs):
        res = reply(200)
        if url.endswith("/api/system/status"):
            res._content = json.dumps({"data": {"bazarr_version": "1.6.2", "database_engine": self.engine}}).encode()
        elif url.endswith("/api/system/backups"):
            self.listed += 1
            files = [] if self.listed == 1 else [{"type": "backup", "filename": "bazarr_backup_v1.zip",
                                                  "size": "1.2 KB", "date": "Nov 30 2026"}]
            res._content = json.dumps({"data": files}).encode()
        else:
            assert kwargs.get("stream") is True  # never the whole archive in memory
            res._content = self.downloads.pop(0)
        res._content_consumed = True  # iter_content() then serves _content
        return res

    def post(self, url, **kwargs):
        return reply(200)

    def delete(self, url, params=None, **kwargs):
        self.deleted.append(params["filename"])
        return reply(200)


def run_backup(tmp_path, downloads, timeout_s=180):
    app = BazarrApp("http://bazarr.example", "fake-api-key")
    fake = FakeBazarr(downloads)
    fake.app = app
    with patch.object(app, "session", fake):
        return app.backup(str(tmp_path), poll_interval=0, timeout_s=timeout_s), fake


def test_a_download_with_a_bad_crc_is_fetched_again(tmp_path):
    good = zip_bytes()  # built once: a zip holds the time it was made
    with patch("apps.base.time.sleep"):
        path, fake = run_backup(tmp_path, [zip_bytes(corrupt=True), good])
    assert open(path, "rb").read() == good and fake.downloads == []
    # The backup run deletes it once Backuparr's own is confirmed good (#304),
    # matching the size and date Bazarr lists once the file is whole.
    assert fake.deleted == []
    copy = fake.app.made_copy
    assert copy == {"name": "bazarr_backup_v1.zip", "size": "1.2 KB", "date": "Nov 30 2026"}
    with patch.object(fake.app, "session", fake):
        assert fake.app.copy_present(copy)
        assert not fake.app.copy_present({**copy, "size": "1.3 KB"})
        fake.app.delete_copy(copy)
    assert fake.deleted == ["bazarr_backup_v1.zip"]


@pytest.mark.parametrize("download", [backup_zip_bytes("none"), backup_zip_bytes("empty"),
                                      backup_zip_bytes(tables=("system", "table_shows"))])
def test_a_backup_without_bazarrs_database_fails(tmp_path, download):
    """Bazarr writes its zip without bazarr.db when its own SQLite backup
    fails; a Bazarr older than 1.4.5 on PostgreSQL doesn't say so (#301)."""
    with pytest.raises(BazarrError) as error:
        run_backup(tmp_path, [download])
    assert str(error.value) == ("bazarr: Bazarr's backup holds no database: see Bazarr's log, and if Bazarr uses "
                                "PostgreSQL, update it to 1.4.5 or later.")


def test_a_download_that_fails_still_names_the_copy(tmp_path):
    app = BazarrApp("http://bazarr.example", "fake-api-key")
    fake = FakeBazarr([])
    fake.get = lambda url, **kwargs: (FakeBazarr.get(fake, url, **kwargs) if url.endswith(("/backups", "/status"))
                                      else (_ for _ in ()).throw(BazarrError("bazarr: download failed")))
    with patch.object(app, "session", fake), pytest.raises(BazarrError):
        app.backup(str(tmp_path), poll_interval=0)
    assert app.made_copy == {"name": "bazarr_backup_v1.zip"} and fake.deleted == []


def test_a_download_that_never_reads_back_fails_and_keeps_the_server_copy(tmp_path):
    downloads = [zip_bytes(corrupt=True)] * 3
    # The deadline, the listing wait, the time left and the download wait
    # start; then it has passed.
    clock = iter([0, 0, 0, 0])
    fake_time = SimpleNamespace(monotonic=lambda: next(clock, 1000), sleep=lambda seconds: None)
    with patch("apps.bazarr.time", fake_time), patch("apps.base.time", fake_time):
        with pytest.raises(BazarrError, match="never finished writing"):
            run_backup(tmp_path, downloads)
    assert len(downloads) == 2  # one download, then the deadline had passed


def sqlite_status(app, monkeypatch):
    monkeypatch.setattr(app, "_status", lambda: {"bazarr_version": "1.6.2", "database_engine": "Sqlite 3.53.4"})


def test_a_backup_bazarr_hasnt_listed_in_time_is_noted_as_late(tmp_path, monkeypatch):
    app = BazarrApp("http://bazarr.example", "fake-api-key")
    sqlite_status(app, monkeypatch)
    monkeypatch.setattr(app, "list_backups", lambda: [{"filename": "bazarr_backup_v0.zip", "size": "1 KB"}])
    monkeypatch.setattr(app, "trigger_backup", lambda: None)
    with pytest.raises(BazarrError, match="did not produce a new file in time"):
        app.backup(str(tmp_path), poll_interval=0, timeout_s=0)
    assert app.late_copy == {"before": ["bazarr_backup_v0.zip"]}
    assert [c["name"] for c in app.copies_now()] == ["bazarr_backup_v0.zip"]


@pytest.mark.parametrize("failure, late", [("listing-fails", True), ("trigger-read-timeout", True),
                                           ("trigger-refused", False)])
def test_bazarr_notes_a_late_backup_only_when_it_may_have_made_it(tmp_path, monkeypatch, failure, late):
    from urllib3.exceptions import MaxRetryError, NewConnectionError
    app = BazarrApp("http://bazarr.example", "fake-api-key")
    sqlite_status(app, monkeypatch)
    calls = []

    def listing():
        calls.append(1)
        if failure == "listing-fails" and len(calls) > 1:
            raise requests.ReadTimeout("read timed out")
        return []

    def trigger():
        if failure == "trigger-read-timeout":
            raise requests.ReadTimeout("read timed out")
        if failure == "trigger-refused":
            raise requests.ConnectionError(MaxRetryError(None, "/", reason=NewConnectionError(None, "refused")))

    monkeypatch.setattr(app, "list_backups", listing)
    monkeypatch.setattr(app, "trigger_backup", trigger)
    with pytest.raises(Exception):
        app.backup(str(tmp_path), poll_interval=0, timeout_s=5)
    assert (getattr(app, "late_copy", None) is not None) == late
