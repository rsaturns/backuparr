"""apps.base: what every app driver shares."""
from types import SimpleNamespace

from apps import base


def test_poll_until_returns_the_first_result_and_reports_progress(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=lambda: now[0],
                                                      sleep=lambda s: now.__setitem__(0, now[0] + s)))
    answers, reports = iter([None] * 12 + ["done"]), []
    assert base.poll_until(lambda: next(answers), 60, 2, reports.append) == "done"
    assert reports == [10, 20]
    assert base.poll_until(lambda: None, 5, 2) is None and now[0] == 30


def test_note_copy_keeps_the_details_the_app_gave_and_logs_the_name(caplog):
    driver = SimpleNamespace()
    with caplog.at_level("INFO", logger="backuparr"):
        base.note_copy(driver, "radarr", "radarr_backup.zip", id=8, size=None, time="2026-12-01T03:00:00Z")
    assert driver.made_copy == {"name": "radarr_backup.zip", "id": 8, "time": "2026-12-01T03:00:00Z"}
    assert "radarr: the app saved this backup as radarr_backup.zip" in caplog.text


def test_listed_needs_every_saved_detail_to_match():
    copy = {"name": "a.zip", "id": 8, "size": 100}
    assert base.listed(copy, [{"name": "b.zip"}, {"name": "a.zip", "id": 8, "size": 100, "time": "t"}])
    assert not base.listed(copy, [{"name": "a.zip", "id": 8, "size": 101}, "a.zip", None])
    assert base.listed({"name": "a.zip"}, [{"name": "a.zip", "size": 5}])  # a name alone matches by name


def test_reached_app_tells_a_request_the_app_got_from_one_it_never_did():
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError
    refused = requests.ConnectionError(MaxRetryError(None, "/", reason=NewConnectionError(None, "refused")))
    dropped = requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))
    assert base.reached_app(requests.ReadTimeout()) and base.reached_app(dropped)
    # The app answered, and its answer broke off or couldn't be decoded (#285's review).
    assert base.reached_app(requests.exceptions.ChunkedEncodingError(ProtocolError("Connection broken: IncompleteRead")))
    assert base.reached_app(requests.exceptions.ContentDecodingError("bad gzip"))
    for never in (requests.ConnectTimeout(), refused, requests.exceptions.SSLError(), base.AppError("x: y"), ValueError()):
        assert not base.reached_app(never)
