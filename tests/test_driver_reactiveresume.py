"""Reactive Resume (#270): one account's export over the API, saved as the
app's own Export everything zip."""
import base64
import json
import logging
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
import requests
from reactiveresume_export import LETTER_ID, PDF, RESUME_ID, UPLOAD_KEY, USER_ID, backuparr_zip, export

from apps import reactiveresume
from apps.reactiveresume import ReactiveResumeApp, ReactiveResumeError

KEY = "rr_SyMabcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZab"
URL = "http://reactive-resume:3000"
HEALTH = {"service": "reactive-resume", "version": "6.1.2", "revision": "eaef632040c2", "status": "healthy",
          "database": {"status": "healthy"}, "storage": {"type": "local", "status": "healthy"}}
PROFILE = {"id": USER_ID, "name": "Alex", "username": "alex", "email": "alex@example.test"}


def key_entry(start=KEY[:6], api=("read",), expires=None):
    return {"id": "k1", "name": "backuparr", "start": start, "prefix": "rr_", "enabled": True,
            "expiresAt": expires, "permissions": {"api": list(api)}}


class Reply:
    def __init__(self, status=200, data=None, body=None, headers=None):
        self.status_code = status
        self.ok = status < 400
        self._data = data
        self.body = body if body is not None else (json.dumps(data).encode() if data is not None else b"")
        self.headers = headers or {}

    def json(self):
        return json.loads(self.body)

    def iter_content(self, chunk_size):
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Session:
    """Answers by path; records each request's path and headers."""

    def __init__(self, routes):
        self.routes = routes
        self.sent = []

    def get(self, url, headers=None, timeout=None, params=None, stream=False):
        path = url.removeprefix(URL)
        self.sent.append({"path": path, "headers": headers or {}, "params": params, "timeout": timeout})
        reply = self.routes[path]
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture(autouse=True)
def forget_expiry():
    reactiveresume._EXPIRY.clear()
    yield
    reactiveresume._EXPIRY.clear()


def app_with(health=HEALTH, profile=PROFILE, keys=None, data=None, export_reply=None):
    app = ReactiveResumeApp(URL + "/", KEY)
    # A list of replies answers each request in turn.
    routes = {"/api/health": health if isinstance(health, (Reply, list))
              else Reply(200 if health.get("status") == "healthy" else 503, health),
              "/api/openapi/auth/profile": profile if isinstance(profile, Reply) else Reply(200, profile),
              "/api/openapi/auth/api-keys": keys if isinstance(keys, Reply)
              else Reply(200, {"apiKeys": keys if keys is not None else [key_entry()], "total": 1}),
              "/api/openapi/auth/account/export": export_reply or Reply(200, data if data is not None else export())}
    app.session = Session(routes)
    return app


def names(path):
    with zipfile.ZipFile(path) as zf:
        return zf.namelist()


def member(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name)


# ----------------------------------------------------------- Test connection --
def test_test_connection_names_the_version_and_account():
    app = app_with()
    assert app.test_connection() == "reactiveresume 6.1.2 reachable, account Alex"


def test_the_key_goes_only_to_the_api_never_to_the_health_check():
    app = app_with()
    app.test_connection()
    for request in app.session.sent:
        if request["path"] == "/api/health":
            assert "x-api-key" not in request["headers"]
        else:
            assert request["headers"] == {"x-api-key": KEY}


def test_the_session_refuses_redirects_to_another_host():
    from apps.servarr import SameHostSession
    assert isinstance(ReactiveResumeApp(URL, KEY).session, SameHostSession)


def test_test_connection_shows_when_the_key_expires():
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat().replace("+00:00", "Z")
    app = app_with(keys=[key_entry(expires=expires)])
    day = datetime.fromisoformat(expires).astimezone().strftime("%Y-%m-%d")
    assert app.test_connection() == f"reactiveresume 6.1.2 reachable, account Alex; the key expires on {day}"


def test_test_connection_notes_a_key_with_more_access_than_needed():
    app = app_with(keys=[key_entry(api=("read", "write", "delete"))])
    assert app.test_connection().endswith("; the key works, but has more access than Backuparr needs: see the docs "
                                          "for the key to make")


def test_a_key_made_before_reactive_resume_6_has_full_access():
    # 5.x made keys with no permissions, which 6.x reads as read, write and delete.
    key = {**key_entry(), "permissions": None}
    assert app_with(keys=[key]).test_connection().endswith("; the key works, but has more access than Backuparr "
                                                           "needs: see the docs for the key to make")


@pytest.mark.parametrize("keys", [
    [key_entry(api=("read",)), key_entry(api=("read", "write", "delete"))],  # same start, different access
    [key_entry(start="rr_XYZ", api=("read", "write", "delete"))],  # another key
    [],
])
def test_keys_it_cant_tell_apart_say_nothing(keys):
    assert app_with(keys=keys).test_connection() == "reactiveresume 6.1.2 reachable, account Alex"


def test_a_key_list_it_cant_read_says_nothing():
    assert app_with(keys=Reply(500, {})).test_connection() == "reactiveresume 6.1.2 reachable, account Alex"
    assert app_with(keys=Reply(200, body=b"<html>")).test_connection() == "reactiveresume 6.1.2 reachable, account Alex"


@pytest.mark.parametrize("health, message", [
    (Reply(200, {"status": "ok", "info": {}}), "no Reactive Resume 6.1.0 or newer at this URL"),
    (Reply(200, body=b"<html>Sonarr</html>"), "no Reactive Resume at this URL"),
    (Reply(404, body=b"not found"), "no Reactive Resume at this URL"),
    (Reply(200, {**HEALTH, "version": "6.0.9"}), "Reactive Resume 6.0.9 is too old - update it to 6.1.0 or newer"),
    (Reply(200, {**HEALTH, "version": None}), "doesn't say its version"),
])
def test_test_connection_refuses_what_it_cant_back_up(health, message):
    with pytest.raises(ReactiveResumeError, match=message):
        app_with(health=health).test_connection()


def test_test_connection_says_which_part_isnt_working():
    health = {**HEALTH, "status": "unhealthy", "storage": {"type": "s3", "status": "unhealthy"}}
    with pytest.raises(ReactiveResumeError, match="says its storage isn't working - check its log"):
        app_with(health=health).test_connection()


@pytest.mark.parametrize("status, message", [
    (401, "the API key was refused - it expired, was deleted or was mistyped: make a new Read only key"),
    (403, "the API key was refused access"),
    (429, "limiting Backuparr's requests"),
    (404, "no Reactive Resume API at this URL"),
    (500, "answered HTTP 500 - check its log"),
])
def test_test_connection_explains_a_refusal(status, message):
    with pytest.raises(ReactiveResumeError, match=message) as err:
        app_with(profile=Reply(status, {"message": "Sign-in required. Send a valid API key"})).test_connection()
    assert KEY not in str(err.value) and URL not in str(err.value)


def test_an_expired_key_seen_before_is_named_with_its_date():
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    app = app_with(keys=[key_entry(expires=past)])
    app.test_connection()
    app.session.routes["/api/openapi/auth/profile"] = Reply(401, {})
    day = datetime.fromisoformat(past).astimezone().strftime("%Y-%m-%d")
    with pytest.raises(ReactiveResumeError, match=f"the API key expired on {day} - make a new Read only key"):
        app.test_connection()


def test_a_remembered_expiry_belongs_to_its_key_and_url():
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    app_with(keys=[key_entry(expires=past)]).test_connection()
    other = app_with(profile=Reply(401, {}))
    other.api_key = KEY[:-1] + "Z"
    with pytest.raises(ReactiveResumeError, match="it expired, was deleted or was mistyped"):
        other.test_connection()


def test_a_key_that_no_longer_expires_forgets_its_date():
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    app_with(keys=[key_entry(expires=past)]).test_connection()
    app_with(keys=[key_entry(expires=None)]).test_connection()
    with pytest.raises(ReactiveResumeError, match="it expired, was deleted or was mistyped"):
        app_with(profile=Reply(401, {})).test_connection()


# ------------------------------------------------------------------- backup --
def test_backup_writes_export_everythings_layout(tmp_path):
    app = app_with()
    path = app.backup(str(tmp_path))
    listed = names(path)
    assert listed == [
        "account.json", "applications.json", "application-stages.json", "career.json", "document-versions.json",
        "feedback.json", "ai-content-reports.json",
        f"resumes/software-engineer-{RESUME_ID}.json",
        "resumes/groesse-ue-resume-01a26d97-fb8e-7244-a0e7-1f17d667176f.json",
        f"letters/lumen-letter-{LETTER_ID}.json",
        f"versions/resumes/{RESUME_ID}/01a26d97-fba4-72b8-b5ad-849387bb504a.json",
        f"versions/letters/{LETTER_ID}/01a26d97-fbc7-752a-8f44-1b8d9d3c4a1a.json",
        UPLOAD_KEY, "upload-manifest.json", reactiveresume.MANIFEST]
    assert member(path, UPLOAD_KEY) == PDF
    account = json.loads(member(path, "account.json"))
    assert account == {"exportedAt": "2026-12-13T04:10:13.998Z", "user": export()["user"]}
    letter = json.loads(member(path, listed[9]))
    assert letter["format"] == "reactive-resume-cover-letter" and letter["version"] == 1
    assert letter["content"] == "<p>Dear team,</p>"
    # Written as JSON.stringify(value, null, 2) writes it.
    assert member(path, "applications.json").decode() == json.dumps(export()["applications"], indent=2,
                                                                    ensure_ascii=False) + "\n"
    manifest = json.loads(member(path, "upload-manifest.json"))
    assert manifest["included"] == [{"key": UPLOAD_KEY, "path": UPLOAD_KEY, "bytes": len(PDF)}]
    assert manifest["skipped"] == export()["uploads"]["skipped"]
    assert manifest["limits"] == {"fileBytes": 8388608, "uploadBytes": 16777216, "files": 500,
                                  "archiveBytes": 67108864, "archiveEntries": 50000}
    assert json.loads(member(path, reactiveresume.MANIFEST))["reactiveresume_version"] == "6.1.2"
    assert app.app_version() == "6.1.2"
    request = [r for r in app.session.sent if r["path"].endswith("/export")][0]
    assert request["params"] == {"includeUploads": "true"}
    assert request["timeout"] == (30, reactiveresume.EXPORT_TIMEOUT)
    reactiveresume.check_backup(path)


def test_optional_parts_follow_javascripts_truthiness(tmp_path):
    data = export(applicationPipeline={}, applicationProfile={"answers": []}, feedback=None)
    listed = names(backuparr_zip(tmp_path / "a.zip", data=data))
    assert "application-stages.json" in listed and "application-profile.json" in listed
    assert "feedback.json" not in listed
    listed = names(backuparr_zip(tmp_path / "b.zip", data=export(applicationPipeline=None, documentVersions=None)))
    assert "application-stages.json" not in listed and "document-versions.json" not in listed


def test_odd_names_and_ids_stay_inside_their_folder(tmp_path):
    data = export(resumes=[{"id": "../../etc/x.y", "name": "../.."}, {"id": "id2", "name": "日本語"},
                           {"id": "id3", "name": "  "}])
    listed = names(backuparr_zip(tmp_path / "a.zip", data=data))
    assert [n for n in listed if n.startswith("resumes/")] == [
        "resumes/document-%2E%2E%2F%2E%2E%2Fetc%2Fx%2Ey.json", "resumes/document-id2.json", "resumes/-id3.json"]


def test_a_field_it_doesnt_know_is_kept_in_its_own_file(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="backuparr.apps.reactiveresume")
    path = backuparr_zip(tmp_path / "a.zip", data=export(jobContacts=[{"name": "Sam"}]))
    assert json.loads(member(path, "job-contacts.json")) == [{"name": "Sam"}]
    assert "the export also has jobContacts, saved as job-contacts.json" in caplog.text


def test_a_field_it_cant_name_a_file_for_fails(tmp_path):
    with pytest.raises(ReactiveResumeError, match="can't name a file for"):
        backuparr_zip(tmp_path / "a.zip", data=export(**{"../x": 1}))


def test_uploads_left_out_are_a_warning_and_other_references_a_note(tmp_path, caplog):
    uploads = {"files": [], "skipped": [{"key": "a", "reason": "file-limit"}, {"key": "b", "reason": "file-limit"},
                                        {"key": "https://x/y.png", "reason": "external-reference"},
                                        {"key": "c", "reason": "something-new"},
                                        {"key": "d", "reason": "unavailable"},
                                        {"key": "e", "reason": "not-live-attachment"},
                                        {"key": "f", "reason": "outside-account"}]}
    app = app_with(data=export(uploads=uploads))
    with caplog.at_level(logging.INFO, logger="backuparr.apps.reactiveresume"):
        app.backup(str(tmp_path))
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["reactiveresume: 4 uploaded files aren't in this backup (2 over 8 MiB; 1 for another reason; "
                        "1 missing or unreadable in Reactive Resume's storage): upload-manifest.json in it lists them"]
    assert ("reactiveresume: 3 files the records point to aren't in this backup (1 on another website; 1 from deleted "
            "Career conversations; 1 outside the account): upload-manifest.json in it lists them") in [
        r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert "https://x" not in caplog.text


def test_only_references_left_out_is_no_warning(tmp_path, caplog):
    uploads = {"files": [], "skipped": [{"key": "/photos/sample-picture.jpg", "reason": "external-reference"}]}
    app = app_with(data=export(uploads=uploads))
    with caplog.at_level(logging.INFO, logger="backuparr.apps.reactiveresume"):
        app.backup(str(tmp_path))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert ("reactiveresume: 1 file the records point to isn't in this backup (1 on another website): "
            "upload-manifest.json in it lists them") in caplog.text


def test_no_warning_when_nothing_was_skipped(tmp_path, caplog):
    app = app_with(data=export(uploads={"files": [], "skipped": []}))
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.reactiveresume"):
        app.backup(str(tmp_path))
    assert caplog.text == ""


@pytest.mark.parametrize("days, warned", [(6, True), (7, True), (8, False)])
def test_backup_warns_in_the_keys_last_seven_days(tmp_path, caplog, days, warned):
    expires = datetime.now(timezone.utc) + timedelta(days=days, minutes=-1 if days == 7 else 0)
    app = app_with(keys=[key_entry(expires=expires.isoformat())], data=export(uploads={"files": [], "skipped": []}))
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.reactiveresume"):
        app.backup(str(tmp_path))
    day = expires.astimezone().strftime("%Y-%m-%d")
    assert (f"the API key expires on {day} - make a new Read only key in Reactive Resume (Settings > Developer > "
            "API keys) and save it in Backuparr's Settings before then" in caplog.text) is warned


def test_a_backup_remembers_the_expiry_for_a_later_401(tmp_path, monkeypatch):
    expires = datetime.now(timezone.utc) + timedelta(days=30)
    app_with(keys=[key_entry(expires=expires.isoformat())]).backup(str(tmp_path))
    # 31 days later the key has expired: Reactive Resume answers 401 and no
    # longer lists it.
    monkeypatch.setattr(reactiveresume, "_now", lambda: expires + timedelta(days=1))
    later = app_with(export_reply=Reply(401, {}), keys=Reply(401, {}))
    day = expires.astimezone().strftime("%Y-%m-%d")
    with pytest.raises(ReactiveResumeError, match=f"the API key expired on {day} - make a new Read only key"):
        later.backup(str(tmp_path))


def test_a_remembered_expiry_still_ahead_isnt_named(tmp_path):
    expires = datetime.now(timezone.utc) + timedelta(days=30)
    app_with(keys=[key_entry(expires=expires.isoformat())]).backup(str(tmp_path))
    later = app_with(export_reply=Reply(401, {}), keys=Reply(401, {}))
    with pytest.raises(ReactiveResumeError, match="it expired, was deleted or was mistyped"):
        later.backup(str(tmp_path))


def test_an_export_without_uploads_asks_for_an_update(tmp_path):
    with pytest.raises(ReactiveResumeError, match="has no uploaded files - update Reactive Resume to 6.1.0"):
        app_with(data=export(uploads=None)).backup(str(tmp_path))


@pytest.mark.parametrize("changes, message", [
    ({"user": None}, "no account in it"),
    ({"resumes": [{"id": 1, "name": "x"}]}, "no list of resumes"),
    ({"coverLetters": "x"}, "no list of cover letters"),
    ({"documentVersions": {"resumes": [{"id": "v"}], "letters": []}}, "version histories"),
    ({"uploads": {"files": [{"key": 1}], "skipped": []}}, "uploaded files Backuparr can't read"),
])
def test_an_export_of_another_shape_fails(tmp_path, changes, message):
    with pytest.raises(ReactiveResumeError, match=message):
        backuparr_zip(tmp_path / "a.zip", data=export(**changes))


@pytest.mark.parametrize("key", [
    f"uploads/{USER_ID}/../x", "uploads/someone-else/pictures/a.png", f"uploads/{USER_ID}/.hidden",
    "account.json", f"/uploads/{USER_ID}/a", f"uploads/{USER_ID}//a",
])
def test_an_upload_outside_the_account_fails(tmp_path, key):
    uploads = {"files": [{"key": key, "base64": base64.b64encode(b"x").decode()}], "skipped": []}
    with pytest.raises(ReactiveResumeError, match="outside the account"):
        backuparr_zip(tmp_path / "a.zip", data=export(uploads=uploads))


def test_the_same_upload_twice_fails(tmp_path):
    item = {"key": UPLOAD_KEY, "base64": base64.b64encode(b"x").decode()}
    with pytest.raises(ReactiveResumeError, match="outside the account"):
        backuparr_zip(tmp_path / "a.zip", data=export(uploads={"files": [item, item], "skipped": []}))


def test_unreadable_base64_fails(tmp_path):
    uploads = {"files": [{"key": UPLOAD_KEY, "base64": "not base64!"}], "skipped": []}
    with pytest.raises(ReactiveResumeError, match="isn't readable"):
        backuparr_zip(tmp_path / "a.zip", data=export(uploads=uploads))


def _files(count, size):
    return [{"key": f"uploads/{USER_ID}/f{i}.bin", "base64": base64.b64encode(b"x" * size).decode()}
            for i in range(count)]


@pytest.mark.parametrize("limit, value", [("ARCHIVE_BYTES", 1024), ("ARCHIVE_ENTRIES", 5)])
def test_over_export_everythings_limits_fails(tmp_path, monkeypatch, limit, value):
    monkeypatch.setattr(reactiveresume, limit, value)
    with pytest.raises(ReactiveResumeError, match="larger than Reactive Resume's own Export everything allows"):
        backuparr_zip(tmp_path / "a.zip", data=export(uploads={"files": [], "skipped": []}))


@pytest.mark.parametrize("limit, value, uploads", [
    ("FILE_BYTES", 10, _files(1, 11)),
    ("UPLOAD_BYTES", 20, _files(3, 10)),
    ("MAX_FILES", 2, _files(3, 1)),
])
def test_uploads_past_the_limits_it_knows_ask_for_an_update(tmp_path, monkeypatch, limit, value, uploads):
    # Reactive Resume never sends them: a newer one with higher limits would.
    monkeypatch.setattr(reactiveresume, limit, value)
    if limit == "FILE_BYTES":
        monkeypatch.setattr(reactiveresume, "_MAX_BASE64", 100)
    with pytest.raises(ReactiveResumeError, match=r"uploaded files past the limits this Backuparr knows \(8 MiB a "
                                                  r"file, 16 MiB and 500 files in all\) - update Backuparr"):
        backuparr_zip(tmp_path / "a.zip", data=export(uploads={"files": uploads, "skipped": []}))


def test_exactly_at_the_limits_is_backed_up(tmp_path, monkeypatch):
    monkeypatch.setattr(reactiveresume, "MAX_FILES", 3)
    monkeypatch.setattr(reactiveresume, "UPLOAD_BYTES", 30)
    path = backuparr_zip(tmp_path / "a.zip", data=export(uploads={"files": _files(3, 10), "skipped": []}))
    assert len([n for n in names(path) if n.startswith("uploads/")]) == 3


def test_base64_longer_than_a_file_can_be_fails_before_its_decoded(tmp_path):
    uploads = {"files": [{"key": UPLOAD_KEY, "base64": "A" * (reactiveresume._MAX_BASE64 + 4)}], "skipped": []}
    with pytest.raises(ReactiveResumeError, match="past the limits this Backuparr knows"):
        backuparr_zip(tmp_path / "a.zip", data=export(uploads=uploads))


def test_an_export_larger_than_any_zip_within_the_limits_isnt_read_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(reactiveresume, "MAX_RESPONSE", 1000)
    body = json.dumps(export()).encode()
    reply = Reply(200, body=body)
    reply.iter_content = lambda chunk_size: (body[i:i + 600] for i in range(0, len(body), 600))
    with pytest.raises(ReactiveResumeError, match="Export everything allows"):
        app_with(export_reply=reply).backup(str(tmp_path))
    with pytest.raises(ReactiveResumeError, match="Export everything allows"):
        app_with(export_reply=Reply(200, body=b"{}", headers={"Content-Length": "1001"})).backup(str(tmp_path))


def test_the_response_cap_fits_the_largest_export_within_the_limits():
    # Records fill the archive (indented, so at least their size in the
    # response) and the uploads' base64 is 4/3 of their bytes.
    largest = reactiveresume.ARCHIVE_BYTES - reactiveresume.UPLOAD_BYTES + -(-reactiveresume.UPLOAD_BYTES // 3) * 4
    assert largest < reactiveresume.MAX_RESPONSE <= largest + 4 * 1024 * 1024


@pytest.mark.parametrize("body", [b"{\"user\": NaN}", b"<html>", b"{\"a\": Infinity}"])
def test_an_export_that_isnt_json_fails(tmp_path, body):
    with pytest.raises(ReactiveResumeError, match="isn't valid JSON"):
        app_with(export_reply=Reply(200, body=body)).backup(str(tmp_path))


def test_an_export_that_takes_too_long_fails_plainly(tmp_path):
    app = app_with(export_reply=requests.exceptions.ReadTimeout("read timed out (url with key)"))
    with pytest.raises(ReactiveResumeError, match="didn't finish the export within 30 minutes"):
        app.backup(str(tmp_path))


def test_a_lone_surrogate_is_written_as_an_escape(tmp_path):
    data = export(applications=[{"id": "a", "notes": "bad \ud800 text"}])
    path = backuparr_zip(tmp_path / "a.zip", data=data)
    assert json.loads(member(path, "applications.json")) == [{"id": "a", "notes": "bad \ud800 text"}]


# -------------------------------------------------------------------- check --
def test_check_passes_a_sound_backup(tmp_path):
    reactiveresume.check_backup(backuparr_zip(tmp_path / "a.zip"))


def _rewrite(src, dst, drop=(), replace=None, add=None):
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for info in zin.infolist():
            if info.filename in drop:
                continue
            data = (replace or {}).get(info.filename, zin.read(info))
            zout.writestr(info.filename, data)
        for name, data in (add or {}).items():
            zout.writestr(name, data)
    return str(dst)


@pytest.mark.parametrize("change, message", [
    ({"drop": [reactiveresume.MANIFEST]}, f"{reactiveresume.MANIFEST} is missing"),
    ({"replace": {reactiveresume.MANIFEST: b"{}"}}, "names no version"),
    ({"drop": ["account.json"]}, "account.json is missing"),
    ({"replace": {"account.json": b"{\"user\": {}}"}}, "names no account"),
    ({"replace": {f"letters/lumen-letter-{LETTER_ID}.json": b"not json"}}, "isn't valid JSON"),
    ({"replace": {f"letters/lumen-letter-{LETTER_ID}.json": b"[]"}}, "isn't a document"),
    ({"drop": [UPLOAD_KEY]}, "missing from it"),
    ({"replace": {UPLOAD_KEY: b"short"}}, "isn't the size upload-manifest.json says"),
    ({"drop": ["upload-manifest.json"]}, "upload-manifest.json is missing"),
    ({"add": {"../evil": b"x"}}, "has a file named"),
])
def test_check_refuses_a_damaged_backup(tmp_path, change, message):
    path = _rewrite(backuparr_zip(tmp_path / "a.zip"), tmp_path / "b.zip", **change)
    with pytest.raises(ReactiveResumeError, match=message):
        reactiveresume.check_backup(path)


def test_check_refuses_a_file_named_twice(tmp_path):
    path = backuparr_zip(tmp_path / "a.zip")
    with zipfile.ZipFile(path, "a") as zf, pytest.warns(UserWarning, match="Duplicate name"):
        zf.writestr("account.json", b'{"user": {"id": "someone-else"}}')
    with pytest.raises(ReactiveResumeError, match="a file named twice"):
        reactiveresume.check_backup(path)


def test_check_refuses_what_isnt_a_zip(tmp_path):
    (tmp_path / "a.zip").write_bytes(b"PK\x03\x04 cut short")
    with pytest.raises(ReactiveResumeError, match="isn't a whole zip"):
        reactiveresume.check_backup(str(tmp_path / "a.zip"))


# ------------------------------------------------- outages, names it keeps --
DB_DOWN = Reply(503, {**HEALTH, "status": "unhealthy", "database": {"status": "unhealthy"}})
STORAGE_DOWN = Reply(503, {**HEALTH, "status": "unhealthy", "storage": {"type": "s3", "status": "unhealthy"}})
HEALTHY = Reply(200, HEALTH)


def test_a_refused_key_while_the_database_is_down_names_the_database(tmp_path):
    # Reactive Resume answers 401 when it can't look the key up.
    app = app_with(health=[HEALTHY, DB_DOWN], profile=Reply(401, {}))
    with pytest.raises(ReactiveResumeError, match="says its database isn't working, so it can't check the API key"):
        app.test_connection()
    app = app_with(health=[HEALTHY, DB_DOWN], keys=Reply(401, {}), export_reply=Reply(401, {}))
    with pytest.raises(ReactiveResumeError, match="says its database isn't working") as err:
        app.backup(str(tmp_path))
    assert "make a new" not in str(err.value)


def test_a_refused_key_with_the_database_up_is_the_keys_fault():
    app = app_with(health=[HEALTHY, STORAGE_DOWN], profile=Reply(401, {}))
    with pytest.raises(ReactiveResumeError, match="it expired, was deleted or was mistyped"):
        app.test_connection()


def _unreadable_uploads():
    return export(uploads={"files": [], "skipped": [{"key": UPLOAD_KEY, "reason": "unavailable"},
                                                    {"key": "/photos/a.jpg", "reason": "external-reference"}]})


def test_files_unreadable_while_storage_is_down_fail_the_run(tmp_path):
    app = app_with(health=[HEALTHY, STORAGE_DOWN], data=_unreadable_uploads())
    with pytest.raises(ReactiveResumeError, match="says its storage isn't working, so 1 uploaded file couldn't be "
                                                  "read and this backup isn't kept - check its log"):
        app.backup(str(tmp_path))
    assert app._version is None


def test_a_file_missing_with_storage_working_is_a_warning(tmp_path, caplog):
    app = app_with(health=[HEALTHY, HEALTHY], data=_unreadable_uploads())
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.reactiveresume"):
        app.backup(str(tmp_path))
    assert "1 uploaded file isn't in this backup (1 missing or unreadable in Reactive Resume's storage)" in caplog.text


def test_health_is_asked_again_only_when_files_were_unreadable(tmp_path):
    app = app_with(data=export(uploads={"files": [], "skipped": [{"key": "/a.jpg", "reason": "external-reference"}]}))
    app.backup(str(tmp_path))
    assert [r["path"] for r in app.session.sent].count("/api/health") == 1


@pytest.mark.parametrize("field, file", [
    ("account", "extra/account.json"), ("uploadManifest", "extra/upload-manifest.json"),
    ("applicationStages", "extra/application-stages.json"),
    ("backuparrReactiveresume", "extra/backuparr-reactiveresume.json"),
    ("backuparrPostgresql", "extra/backuparr-postgresql.json"), ("jobContacts", "job-contacts.json"),
])
def test_a_field_named_like_a_file_backuparr_writes_goes_in_extra(tmp_path, field, file):
    path = backuparr_zip(tmp_path / "a.zip", data=export(**{field: [{"x": 1}]}))
    listed = names(path)
    assert len(listed) == len(set(listed))
    assert json.loads(member(path, file)) == [{"x": 1}]
    assert json.loads(member(path, reactiveresume.MANIFEST))["reactiveresume_version"] == "6.1.2"
    reactiveresume.check_backup(path)
    from backups import archive_check
    assert not archive_check.holds_postgresql(path)
