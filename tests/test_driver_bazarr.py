"""Bazarr restore: it restarts inside the restore request, so a dropped
connection - or a reverse proxy's gateway error for it - means success."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from apps.bazarr import BazarrApp


def reply(status):
    res = requests.Response()
    res.status_code = status
    return res


@pytest.fixture
def restore(tmp_path):
    source = tmp_path / "bazarr_20261028_210819.zip"
    source.write_bytes(b"zip")
    target_dir = tmp_path / "bazarr-backup"
    target_dir.mkdir()
    app = BazarrApp("http://bazarr.example", "fake-api-key")

    def run(get=None, patch_result=None):
        get = get or MagicMock(return_value=MagicMock(json=lambda: {"data": []}))
        sent = patch_result if isinstance(patch_result, Exception) else None
        with patch.object(app.session, "get", get), \
             patch.object(app.session, "patch", side_effect=sent, return_value=patch_result) as patched:
            return app.restore_from_file(str(source), str(target_dir)), patched

    run.target_dir = target_dir
    return run


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_proxy_gateway_error_during_the_restart_counts_as_success(restore, status, caplog):
    caplog.set_level("INFO")
    result, _ = restore(patch_result=reply(status))
    assert result is None and f"HTTP {status}" in caplog.text


def test_a_dropped_connection_during_the_restart_counts_as_success(restore):
    result, _ = restore(patch_result=requests.exceptions.ConnectionError("reset"))
    assert result is None


def test_other_errors_from_the_restore_request_still_fail(restore):
    with pytest.raises(requests.exceptions.HTTPError):
        restore(patch_result=reply(500))


def test_an_unreachable_bazarr_fails_before_anything_is_placed_or_sent(restore):
    down = MagicMock(side_effect=requests.exceptions.ConnectionError("refused"))
    with pytest.raises(requests.exceptions.ConnectionError):
        restore(get=down)
    assert list(restore.target_dir.iterdir()) == []


# --- backup: the downloaded zip must read back intact ---------------------------

def zip_bytes(corrupt=False):
    import io
    import zipfile
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("bazarr.db", b"A" * 100)
        archive.writestr("config.yaml", b"general: {}\n")
    data = buffer.getvalue()
    # Same central directory, one changed byte in a member: a CRC mismatch.
    return data.replace(b"A" * 100, b"A" * 99 + b"B", 1) if corrupt else data


class FakeBazarr:
    def __init__(self, downloads):
        self.downloads = downloads
        self.listed = 0
        self.deleted = []

    def get(self, url, **kwargs):
        res = reply(200)
        if url.endswith("/api/system/backups"):
            self.listed += 1
            files = [] if self.listed == 1 else [{"type": "backup", "filename": "bazarr_backup_v1.zip",
                                                  "size": "1.2 KB", "date": "Nov 30 2026"}]
            res._content = requests.compat.json.dumps({"data": files}).encode()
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


def test_a_download_that_fails_still_names_the_copy(tmp_path):
    from apps.bazarr import BazarrError
    app = BazarrApp("http://bazarr.example", "fake-api-key")
    fake = FakeBazarr([])
    fake.get = lambda url, **kwargs: (FakeBazarr.get(fake, url, **kwargs) if url.endswith("/backups")
                                      else (_ for _ in ()).throw(BazarrError("bazarr: download failed")))
    with patch.object(app, "session", fake), pytest.raises(BazarrError):
        app.backup(str(tmp_path), poll_interval=0)
    assert app.made_copy == {"name": "bazarr_backup_v1.zip"} and fake.deleted == []


def test_a_download_that_never_reads_back_fails_and_keeps_the_server_copy(tmp_path):
    from apps.bazarr import BazarrError
    downloads = [zip_bytes(corrupt=True)] * 3
    # The deadline, the listing wait, the time left and the download wait
    # start; then it has passed.
    clock = iter([0, 0, 0, 0])
    fake_time = SimpleNamespace(monotonic=lambda: next(clock, 1000), sleep=lambda seconds: None)
    with patch("apps.bazarr.time", fake_time), patch("apps.base.time", fake_time):
        with pytest.raises(BazarrError, match="never finished writing"):
            run_backup(tmp_path, downloads)
    assert len(downloads) == 2  # one download, then the deadline had passed


def test_a_link_bazarr_left_at_the_archives_name_is_never_written_through(restore, tmp_path):
    """GHSA-r2gf-f7v8-j7g2."""
    from apps.bazarr import BazarrError
    outside = tmp_path / "auth.json"
    outside.write_text("Backuparr's login")
    (restore.target_dir / "bazarr_backup_vbazarr_20261028_210819.zip").symlink_to(outside)
    with pytest.raises(BazarrError, match="is a link - Backuparr won't write through it$"):
        restore(patch_result=reply(200))
    assert outside.read_text() == "Backuparr's login"


def test_the_archive_is_placed_readable_to_bazarr(restore):
    restore(patch_result=reply(200))
    placed = restore.target_dir / "bazarr_backup_vbazarr_20261028_210819.zip"
    assert placed.read_bytes() == b"zip" and placed.stat().st_mode & 0o777 == 0o644


def test_a_backup_bazarr_hasnt_listed_in_time_is_noted_as_late(tmp_path, monkeypatch):
    from apps.bazarr import BazarrError
    app = BazarrApp("http://bazarr.example", "fake-api-key")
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
