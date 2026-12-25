"""Stirling-PDF (#285): the driver against a fake Stirling-PDF API that keeps
its backups folder and imports the way v3.6.1 does (DatabaseController,
DatabaseService and ProprietaryUIDataController at be83ff25cf37), as seen
in the lab: backups named by the server's minute and saved over a file of
the same name, its oldest dropped past 5 others, an import kept as
backup_user_<minute>.sql, and an import check that fails on long values
and on ";" or "--" inside one (Stirling-PDF #8244)."""
import io
import json
import logging
import os
import re

import pytest
import requests
from stirlingpdf_dump import make_dump, script

from apps import stirlingpdf
from apps.servarr import SameHostSession
from apps.stirlingpdf import StirlingPdfApp, StirlingPdfError, check_backup, restorable_copy
from backups import archive_check, backup, restore_actions, restore_version
from core.config_store import always_encrypted, app_meta, docs_page, restore_supported

KEY = "sk_9c41b624b6601810660348204387b00309d1d87d"
OTHER = "a-one-off-key-made-on-the-new-install"
OWN = "backup_202612130000.sql"  # Stirling-PDF's own midnight backup


def literals(text):
    """Every string literal's value in a line or script, in order, with
    concatenations (||) joined and U&, X and JSON literals decoded: what H2
    reads. Typed literals (TIMESTAMP '..') are kept as their text."""
    values, i = [], 0
    token = re.compile(r"\"(?:[^\"]|\"\")*\"|(U&|X|JSON )?'((?:[^']|'')*)'")
    while True:
        match = token.search(text, i)
        if not match:
            return values
        i = match.end()
        if match.group(0).startswith('"'):
            continue  # an identifier
        kind = "X:" if match.group(1) == "X" else ""
        value = kind + _decode(match.group(1), match.group(2))
        while True:  # the next piece of the same value
            nxt = re.match(r" \|\| (U&|X)?'((?:[^']|'')*)'", text[i:])
            if not nxt:
                break
            value += _decode(nxt.group(1), nxt.group(2))
            i += nxt.end()
        values.append(value)


def _decode(prefix, body):
    body = body.replace("''", "'")
    if prefix == "U&":
        return re.sub(r"\\\\|\\\+([0-9A-Fa-f]{6})|\\([0-9A-Fa-f]{4})",
                      lambda m: "\\" if m.group(0) == "\\\\" else chr(int(m.group(1) or m.group(2), 16)), body)
    if prefix == "X":
        return body.lower()
    return body


class FakeStirling:
    def __init__(self):
        self.sent = []
        self.version = "3.6.1"
        self.login = True
        self.keys = {KEY: True, "user-key": False, OTHER: True}  # key: admin
        self.h2 = True
        self.files = {OWN: (script().encode(), "2026-12-13T00:00:00.1", None)}
        self.clock = ["202612130300", "202612130301", "202612130302", "202612130303"]
        self.backup_makes = True  # a backup writes a file
        self.backup_extra = []  # more files a backup makes (another backup in the same run)
        self.backup_status = 200
        self.backup_error = None
        self.download_short = False
        self.import_status = None  # forces an answer
        self.import_error = None  # raised once the import has run (its answer broke off)
        self.imports = []  # each upload's text
        self.keys_after_import = None  # the restored database's keys
        self.import_minute = "202612130310"
        self.stamp = 0

    def _when(self):
        self.stamp += 1
        return f"2026-12-13T03:00:{self.stamp:02d}.123456"

    def _list(self):
        return {"backupFiles": [{"fileName": name, "filePath": f"configs/backup/db/{name}", "modificationDate": date,
                                 "fileSize": len(data)} for name, (data, date, _x) in sorted(self.files.items())],
                "databaseVersion": "2.4.240" if self.h2 else "Unknown", "versionUnknown": not self.h2}

    def _prune(self, made):
        others = sorted(name for name in self.files if not name.startswith("backup_user_") and name != made)
        if len(others) > 5:
            del self.files[others[0]]

    def handle(self, request):
        path = requests.utils.unquote(request.path_url.split("?")[0])
        key = request.headers.get("X-API-KEY")
        if path == "/api/v1/config/app-config":
            if not self.login:
                return 200, {"appVersion": self.version, "enableLogin": False, "isAdmin": False}
            if key not in self.keys:
                return 401, {"error": "Invalid API Key"}
            return 200, {"appVersion": self.version, "enableLogin": True, "isAdmin": self.keys[key]}
        if not self.login or key not in self.keys:
            return (403, {"detail": "Access denied"}) if not self.login else (401, {"error": "Invalid API Key"})
        if not self.keys[key]:
            return 403, {"detail": "Access denied"}
        if path == "/api/v1/proprietary/ui-data/database":
            return 200, self._list()
        if not self.h2:
            return 404, {"detail": "Not Found"}
        if path == "/api/v1/database/createDatabaseBackup":
            if self.backup_error:
                raise self.backup_error("cut off")
            minute = self.clock.pop(0)
            if self.backup_makes:
                name = f"backup_{minute}.sql"
                self.files[name] = (script().encode(), self._when(), None)
                self._prune(name)
            for extra in self.backup_extra:
                self.files[extra] = (script().encode(), self._when(), None)
            if self.backup_status != 200:
                return self.backup_status, {"detail": "error"}
            return 200, {"message": "backupCreated", "description": "Database backup created successfully"}
        match = re.fullmatch(r"/api/v1/database/(download|delete)/(.+)", path)
        if match:
            name = match.group(2)
            if name not in self.files:
                return 500, {"error": "failedToDeleteFile" if match.group(1) == "delete" else "downloadFailed"}
            if match.group(1) == "delete":
                del self.files[name]
                return 200, {"message": "File deleted successfully"}
            data = self.files[name][0]
            return 200, (data[:-10] if self.download_short else data), len(data)
        if path == "/api/v1/database/import-database" and request.method == "POST":
            text = _multipart(request).decode("utf-8")
            self.imports.append(text)
            if self.import_status:
                return self.import_status
            # Its check (#8244): a long literal overflows, and "--" or ";"
            # inside one breaks it.
            if any(len(m.group(0)) > 1500 or "--" in m.group(0) or ";" in m.group(0)
                   for m in re.finditer(r"'(?:[^']|'')*'", text)):
                return 500, {"title": "Internal Server Error", "detail": "An unexpected error occurred."}
            if self.keys_after_import is not None:
                self.keys = self.keys_after_import
            name = f"backup_user_{self.import_minute}.sql"
            if self.import_error:
                self.files.setdefault(name, (text.encode(), self._when(), None))
                raise self.import_error("Connection broken: IncompleteRead")
            if name in self.files:
                return 500, {"error": "failedImportFile",
                             "message": f"Failed to import database: configs/backup/db/{name}"}
            self.files[name] = (text.encode(), self._when(), None)
            return 200, {"message": "importIntoDatabaseSuccessed", "description": "Database imported successfully"}
        return 404, {"detail": "Not Found"}


def _multipart(request):
    body = request.body if isinstance(request.body, bytes) else request.body.read()
    boundary = re.search(r"boundary=([^;]+)", request.headers["Content-Type"]).group(1).encode()
    part = body.split(b"--" + boundary)[1]
    headers, _, data = part.partition(b"\r\n\r\n")
    assert b'name="fileInput"' in headers
    return data[:-2]


@pytest.fixture
def server(monkeypatch):
    fake = FakeStirling()

    def send(_adapter, request, **kwargs):
        fake.sent.append((request, kwargs))
        answer = fake.handle(request)
        status, body = answer[0], answer[1]
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        res.raw = io.BytesIO(data)
        res.headers["Content-Type"] = "application/octet-stream" if isinstance(body, bytes) else "application/json"
        res.headers["Content-Length"] = str(answer[2] if len(answer) > 2 else len(data))
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return fake


def app(key=KEY, **extra):
    return StirlingPdfApp("http://stirling-pdf:8080", key, **extra)


def calls(fake, method, path):
    return [req for req, _kw in fake.sent if req.method == method and req.path_url.split("?")[0] == path]


# Test connection --------------------------------------------------------

def test_test_connection_reads_the_version_and_checks_the_key_changing_nothing(server):
    assert app().test_connection() == "stirlingpdf 3.6.1 reachable, the API key is an admin's, 1 backup in Stirling-PDF"
    assert all(req.method == "GET" for req, _kw in server.sent)
    assert all(req.headers["X-API-KEY"] == KEY for req, _kw in server.sent)
    assert not calls(server, "GET", "/api/v1/database/createDatabaseBackup")


def test_the_key_only_goes_to_the_cards_own_host():
    assert isinstance(app().session, SameHostSession)


@pytest.mark.parametrize("key, text", [("wrong", "the API key was refused - check it"),
                                       ("user-key", "the API key's user isn't an admin")])
def test_test_connection_says_when_the_key_isnt_valid_or_an_admins(server, key, text):
    with pytest.raises(StirlingPdfError, match=re.escape(text)):
        app(key).test_connection()


@pytest.mark.parametrize("version, text", [
    ("2.0.0", "Stirling-PDF 2.0.0 is too old - update it to 2.4.0 or newer"),
    ("2.3.1", "Stirling-PDF 2.3.1 is too old - update it to 2.4.0 or newer"),
    ("3.6.1-SNAPSHOT", "Stirling-PDF 3.6.1-SNAPSHOT is a development build"),
])
def test_old_versions_and_development_builds_are_refused(server, version, text):
    server.version = version
    with pytest.raises(StirlingPdfError, match=re.escape(text)) as caught:
        app().test_connection()
    assert caught.value.refusal is True


def test_the_oldest_supported_version_works(server):
    server.version = "2.4.0"
    assert app().test_connection().startswith("stirlingpdf 2.4.0 reachable")


def test_login_off_is_refused_in_one_sentence(server):
    server.login = False
    with pytest.raises(StirlingPdfError, match=r"login is off in Stirling-PDF, and only an admin can back it up - "
                                               r"turn login on \(see the docs\)$") as caught:
        app().test_connection()
    assert caught.value.refusal is True


def test_postgresql_is_refused(server):
    server.h2 = False
    with pytest.raises(StirlingPdfError, match="uses its own PostgreSQL database, and only its built-in database"):
        app().test_connection()


def test_no_stirling_pdf_at_the_url(server, monkeypatch):
    monkeypatch.setattr(FakeStirling, "handle", lambda self, request: (404, b"<html>not found</html>"))
    with pytest.raises(StirlingPdfError, match=r"no Stirling-PDF at this URL - check it \(e.g. "
                                               r"http://stirling-pdf:8080\)"):
        app().test_connection()


# Backup -----------------------------------------------------------------

def test_backup_downloads_the_new_script_unchanged_and_notes_the_copy(server, tmp_path):
    driver = app()
    path = driver.backup(str(tmp_path))
    name = "backup_202612130300.sql"
    with open(path, "rb") as f:
        assert f.read() == server.files[name][0]
    assert os.path.basename(path) == "stirling-pdf.sql" and backup.archive_suffix(path) == ".sql"
    assert driver.made_copy == {"name": name, "date": server.files[name][1], "size": len(server.files[name][0])}
    assert driver.app_version() == "3.6.1"
    assert check_backup(path) == "2.4.240"
    assert archive_check._SINGLE_FILE["stirlingpdf"] is check_backup


def test_a_backup_saved_over_one_of_its_own_isnt_deleted(server, tmp_path, caplog):
    """Stirling-PDF names a backup by the minute: one made in the same minute
    as its own replaces it, and that file stays (#285)."""
    server.clock[0] = "202612130000"
    driver = app()
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.stirlingpdf"):
        driver.backup(str(tmp_path))
    assert getattr(driver, "made_copy", None) is None
    assert f"saved this backup over {OWN}, a backup of the same minute, so Backuparr leaves it there" in caplog.text


def test_no_new_backup_fails_the_run(server, tmp_path):
    server.backup_makes = False
    with pytest.raises(StirlingPdfError, match=r"^stirlingpdf: Stirling-PDF didn't make a backup: see its log\.$"):
        app().backup(str(tmp_path))


def test_two_new_backups_fail_the_run(server, tmp_path):
    server.backup_extra = ["backup_202612130259.sql"]
    with pytest.raises(StirlingPdfError, match="made more than one backup during this run"):
        app().backup(str(tmp_path))


@pytest.mark.parametrize("error", [requests.ReadTimeout, requests.ConnectionError])
def test_a_backup_cut_off_may_still_finish(server, tmp_path, error):
    server.backup_error = error
    driver = app()
    with pytest.raises(StirlingPdfError, match="so it may still be making the backup: check Stirling-PDF's Database "
                                               r"page \(Settings > Server > Database\) for a leftover file"):
        driver.backup(str(tmp_path))
    assert driver.late_copy == {"before": [OWN]}


@pytest.mark.parametrize("status", [504, 524])
def test_a_proxy_giving_up_may_still_finish(server, tmp_path, status):
    server.backup_status = status
    with pytest.raises(StirlingPdfError, match=rf"gave up waiting \(HTTP {status}\), so it may still be making the backup"):
        app().backup(str(tmp_path))


def test_a_download_cut_short_fails(server, tmp_path):
    server.download_short = True
    with pytest.raises(StirlingPdfError, match="was cut short - back up again"):
        app().backup(str(tmp_path))


def test_the_copy_is_deleted_only_while_its_listed_as_it_was(server, tmp_path):
    driver = app()
    driver.backup(str(tmp_path))
    copy = driver.made_copy
    assert driver.copy_present(copy) and driver.copies_now()[-1] == copy
    data, _date, extra = server.files[copy["name"]]
    server.files[copy["name"]] = (data + b"-- later\n", "2026-12-13T03:00:59.000001", extra)
    with pytest.raises(StirlingPdfError, match="has since saved its own backup as backup_202612130300.sql"):
        driver.delete_copy(copy)
    assert copy["name"] in server.files
    server.files[copy["name"]] = (data, copy["date"], extra)
    driver.delete_copy(copy)
    assert copy["name"] not in server.files


def test_imports_arent_copies_backuparr_could_have_made(server):
    server.files["backup_user_202612120000.sql"] = (b"x", "2026-12-12T00:00:00.1", None)
    assert [entry["name"] for entry in app().copies_now()] == [OWN]


def test_stirling_pdf_drops_its_oldest_past_five_others(server, tmp_path):
    for day in range(7, 12):
        server.files[f"backup_202612{day:02d}0000.sql"] = (b"x", f"2026-12-{day:02d}T00:00:00.1", None)
    app().backup(str(tmp_path))
    assert "backup_202612070000.sql" not in server.files and len(server.files) == 6


# The archive check ------------------------------------------------------

def test_a_backup_from_2_4_0_passes(tmp_path):
    assert check_backup(make_dump(tmp_path / "b.sql", h2="2.3.232", signing_key=0)) == "2.3.232"


@pytest.mark.parametrize("text, error", [
    ("", "it's empty"),
    ("CREATE TABLE x(a INT);\n", "no H2 script header"),
    (script(users=()), "no users table with a user in it"),
    (script(tail=False), "it ends partway through a statement: it was cut short"),
    (script().replace("'Internal'", "'Internal"), "can't be read: it's damaged"),
])
def test_a_backup_that_isnt_whole_is_refused(tmp_path, text, error):
    path = tmp_path / "b.sql"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(StirlingPdfError, match=re.escape(error)):
        check_backup(str(path))


def test_a_backup_that_isnt_text_is_refused(tmp_path):
    path = tmp_path / "b.sql"
    path.write_bytes(b"-- H2 2.4.240; \n\xff\xfe binary\n")
    with pytest.raises(StirlingPdfError, match="not UTF-8 text"):
        check_backup(str(path))


# The copy uploaded for a restore (#8244) --------------------------------

ROW = 'INSERT INTO "PUBLIC"."NOTES"("ID", "WHEN", "TEXT", "BLOB", "META") VALUES(1, TIMESTAMP \'2026-12-13 03:00:00\', {})'


def rewrite(tmp_path, rows):
    path = make_dump(tmp_path / "b.sql", rows=rows)
    copy, count = restorable_copy(path, str(tmp_path))
    with open(path, encoding="utf-8") as f:
        before = f.read()
    with open(copy, encoding="utf-8") as f:
        after = f.read()
    return before, after, count


def test_long_values_are_written_in_short_pieces_that_read_back_the_same(tmp_path):
    before, after, count = rewrite(tmp_path, [])
    assert count == 2  # the signing key and its verifying key
    assert literals(after) == literals(before)
    assert max(len(m.group(0)) for m in re.finditer(r"'(?:[^']|'')*'", after)) <= 256 + 2
    assert " || " in after and after.count("\n") == before.count("\n")


def test_what_the_check_misreads_is_written_as_escapes(tmp_path):
    values = ["Sales; EMEA -- north", "a /* b */ c", "back\\slash; it''s"]
    rows = [ROW.format(f"'{text}', NULL, NULL") + ";" for text in values]
    before, after, _count = rewrite(tmp_path, rows)
    assert literals(after) == literals(before)
    for line in after.splitlines()[-4:-1]:
        body = "".join(re.findall(r"'((?:[^']|'')*)'", line.split("VALUES", 1)[1]))
        assert not any(token in body for token in (";", "--", "/*", "*/"))
    assert "U&'Sales\\003b EMEA \\002d\\002d north'" in after
    assert "U&'back\\\\slash\\003b it''s'" in after


def test_a_unicode_value_is_split_between_escapes(tmp_path):
    text = "caf\\00e9 \\2014 x" * 40 + "\\+01F600 it''s"
    before, after, count = rewrite(tmp_path, [ROW.format(f"U&'{text}', NULL, NULL") + ";"])
    assert count == 3 and literals(after) == literals(before)
    for piece in re.findall(r"U&'((?:[^']|'')*)'", after.splitlines()[-2]):
        assert len(piece) <= 256 and not re.search(r"\\[0-9A-Fa-f]{0,3}$|\\\+[0-9A-Fa-f]{0,5}$", piece)


def test_binary_and_json_values_are_split_too(tmp_path):
    rows = [ROW.format("'short', X'" + "0a1b" * 300 + "', JSON '{\"note\": \"x; y -- z\"}'") + ";"]
    before, after, count = rewrite(tmp_path, rows)
    assert count == 4 and literals(after) == literals(before)
    assert "X'" + "0a1b" * 64 + "' || X'" in after
    assert "(U&'{\"note\": \"x\\003b y \\002d\\002d z\"}') FORMAT JSON" in after


def test_short_plain_and_typed_values_are_left_alone(tmp_path):
    rows = [ROW.format("'plain', NULL, NULL") + ";", '-- a comment; with \'quotes -- \' in it']
    path = make_dump(tmp_path / "b.sql", signing_key=0, rows=rows)
    assert restorable_copy(path, str(tmp_path)) == (path, 0)
    assert os.listdir(tmp_path) == ["b.sql"]


def test_a_quote_in_an_identifier_doesnt_start_a_value(tmp_path):
    rows = ['INSERT INTO "PUBLIC"."IT\'S"("V") VALUES(\'' + "x;" * 200 + "');"]
    before, after, count = rewrite(tmp_path, rows)
    assert count == 3 and '"PUBLIC"."IT\'S"' in after and literals(after) == literals(before)


# Restore ----------------------------------------------------------------

def restore(server, tmp_path, card_key=KEY, key=KEY, **dump):
    path = make_dump(tmp_path / "stirling-pdf.sql", **dump)
    return app(key).restore_from_file(path, card_key=card_key)


def test_a_restore_makes_a_backup_first_uploads_a_copy_the_check_reads_and_cleans_up(server, tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="backuparr.apps.stirlingpdf"):
        result = restore(server, tmp_path)
    safety = "backup_202612130300.sql"
    assert result == {"safety": safety, "imported": "backup_user_202612130310.sql", "key_ok": True, "cleaned": True,
                      "left": None}
    assert len(server.imports) == 1
    with open(tmp_path / "stirling-pdf.sql", encoding="utf-8") as f:
        assert literals(server.imports[0]) == literals(f.read())
    # The safety backup comes before the import, and stays: only the import's
    # copy, which Stirling-PDF never drops, is deleted (#285's review).
    order = [req.path_url for req, _kw in server.sent if "createDatabaseBackup" in req.path_url
             or "import-database" in req.path_url]
    assert order == ["/api/v1/database/createDatabaseBackup", "/api/v1/database/import-database"]
    assert set(server.files) == {OWN, safety}
    assert not calls(server, "GET", f"/api/v1/database/delete/{safety}")
    assert "2 values in the backup are written in pieces for Stirling-PDF's import check" in caplog.text
    assert "restart Stirling-PDF so it loads the restored database" in caplog.text
    assert restore_actions.restore_message("stirlingpdf", {"kind": "stirlingpdf", **result}) == \
        "stirlingpdf restore complete: restart Stirling-PDF so it loads the restored database"


def test_the_backup_is_checked_before_anything_changes(server, tmp_path):
    with pytest.raises(StirlingPdfError, match="cut short"):
        restore(server, tmp_path, tail=False)
    assert not calls(server, "GET", "/api/v1/database/createDatabaseBackup") and not server.imports


@pytest.mark.parametrize("change, error", [("version", "too old"), ("login", "login is off"), ("h2", "PostgreSQL")])
def test_a_restore_is_refused_before_anything_changes(server, tmp_path, change, error):
    setattr(server, change, {"version": "2.3.1", "login": False, "h2": False}[change])
    with pytest.raises(StirlingPdfError, match=error):
        restore(server, tmp_path)
    assert not server.imports and set(server.files) == {OWN}


def test_no_safety_backup_restores_nothing(server, tmp_path):
    server.backup_makes = False
    with pytest.raises(StirlingPdfError, match=r"didn't make a backup: see its log\. Nothing was restored\.$"):
        restore(server, tmp_path)
    assert not server.imports


def test_when_the_card_key_doesnt_work_after_the_restore_the_files_are_named(server, tmp_path, caplog):
    server.keys_after_import = {"restored-key": True}
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.stirlingpdf"):
        result = restore(server, tmp_path)
    left = "this import's backup_user_ file"
    assert result == {"safety": "backup_202612130300.sql", "imported": None, "key_ok": False, "cleaned": False,
                      "left": left}
    assert "the API key in Settings doesn't work after the restore" in caplog.text and left in caplog.text
    message = restore_actions.restore_message("stirlingpdf", {"kind": "stirlingpdf", **result})
    assert message.startswith("stirlingpdf restore complete: the API key in Settings doesn't work")
    assert f"delete {left} on Stirling-PDF's Database page" in message and message.endswith("restored database")


def test_a_saved_key_that_cant_be_sent_never_fails_a_restore_that_worked(server, headers_encoded, tmp_path):
    result = restore(server, tmp_path, card_key="pasted-with-an-ellipsis\u2026")
    assert result["key_ok"] is False and len(server.imports) == 1


def test_a_restore_to_another_url_deletes_nothing(server, tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.stirlingpdf"):
        result = restore(server, tmp_path, card_key=None, key=OTHER)
    assert result["key_ok"] is None and result["imported"] == "backup_user_202612130310.sql"
    assert result["left"] == "backup_user_202612130310.sql"
    assert "backup_user_202612130310.sql" in server.files and "backup_202612130300.sql" in server.files
    assert not calls(server, "GET", "/api/v1/database/delete/backup_user_202612130310.sql")


def test_a_second_import_in_the_same_minute_still_restored(server, tmp_path, caplog):
    """Stirling-PDF runs the import, then can't keep its copy under a name
    another import this minute already has (#285)."""
    server.files["backup_user_202612130310.sql"] = (b"x", "2026-12-13T03:10:01.1", None)
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.stirlingpdf"):
        result = restore(server, tmp_path)
    assert result == {"safety": "backup_202612130300.sql", "imported": None, "key_ok": True, "cleaned": True,
                      "left": None}
    assert "couldn't keep its own copy of this import" in caplog.text
    assert "backup_202612130300.sql" in server.files


def test_a_safety_backup_saved_over_one_of_its_own_stays(server, tmp_path):
    server.clock[0] = "202612130000"
    result = restore(server, tmp_path)
    assert result["safety"] == OWN and result["cleaned"] and OWN in server.files


@pytest.mark.parametrize("answer, error", [
    ((500, {"error": "failedImportFile", "message": "Failed to import database: SQL script contains unrecognized or "
                                                    "disallowed SQL statements. File may be corrupted or tampered with."}),
     r"Stirling-PDF refused the backup \(SQL script contains unrecognized .* - its log says which line, so nothing "
     r"was restored$"),
    ((413, {"error": "too large"}), r"refused the backup as too large: raise its SPRING_SERVLET_MULTIPART_MAX_FILE_SIZE"
                                     r" .*, so nothing was restored$"),
])
def test_a_refused_import_restores_nothing_and_the_safety_backup_stays(server, tmp_path, answer, error):
    server.import_status = answer
    with pytest.raises(StirlingPdfError, match=error):
        restore(server, tmp_path)
    assert set(server.files) == {OWN, "backup_202612130300.sql"}
    assert not [req for req, _kw in server.sent if "/database/delete/" in req.path_url]


@pytest.mark.parametrize("answer, error", [
    ((500, {"title": "Internal Server Error"}), r"Stirling-PDF's import failed \(HTTP 500\) - its log says why"),
    ((504, {}), r"gave up waiting \(HTTP 504\), so it may still be importing the backup: check its log"),
])
def test_an_import_that_may_have_run_names_the_way_back(server, tmp_path, answer, error):
    """Backuparr's own backup first (Stirling-PDF's import can't read most of
    its own 3.x backups, #8244), then the safety backup, still as it was made."""
    server.import_status = answer
    with pytest.raises(StirlingPdfError, match=error + r"\. If its data isn't as it was, restore Backuparr's newest "
                                                       r"backup from before this restore, or import "
                                                       r"backup_202612130300.sql, the backup Stirling-PDF made first, on "
                                                       r"Stirling-PDF's Database page"):
        restore(server, tmp_path)
    assert "backup_202612130300.sql" in server.files


def test_a_safety_backup_saved_over_since_isnt_named_as_the_way_back(server, tmp_path):
    """Stirling-PDF's own backup of a user change after the import, in the
    same minute, replaces the safety backup with the restored data: it's not
    a way back any more (#285's review)."""
    server.import_status = (504, {})
    real = server.handle

    def user_change_after(request):
        answer = real(request)
        if "import-database" in request.path_url:
            server.files["backup_202612130300.sql"] = (b"restored data", "2026-12-13T03:00:59.000001", None)
        return answer
    server.handle = user_change_after
    with pytest.raises(StirlingPdfError) as caught:
        restore(server, tmp_path)
    assert str(caught.value).endswith("If its data isn't as it was, restore Backuparr's newest backup from before this "
                                      "restore: Stirling-PDF has since saved over backup_202612130300.sql, the backup it "
                                      "made first")


def test_when_the_way_back_cant_be_checked_it_says_so(server, tmp_path, caplog):
    """After the import the key may no longer work (the restored keys): the
    safety backup is named with a caveat."""
    server.keys_after_import = {"restored-key": True}
    with caplog.at_level(logging.INFO, logger="backuparr.apps.stirlingpdf"):
        restore(server, tmp_path)
    assert ("if one did, restore Backuparr's newest backup from before this restore, or import backup_202612130300.sql, "
            "the backup Stirling-PDF made first, unless Stirling-PDF has saved over it since") in caplog.text


@pytest.mark.parametrize("error", [requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError])
def test_an_answer_that_broke_off_after_the_import_may_have_restored(server, tmp_path, error):
    """Stirling-PDF answers only once the import has run: an answer that
    broke off while it was read doesn't mean nothing was restored (#285's
    review)."""
    server.import_error = error
    with pytest.raises(StirlingPdfError, match=r"the connection to Stirling-PDF dropped, so it may still be importing "
                                               r"the backup: check its log\. If its data isn't as it was, restore "
                                               r"Backuparr's newest backup from before this restore, or import "
                                               r"backup_202612130300.sql"):
        restore(server, tmp_path)
    assert not [req for req, _kw in server.sent if "/database/delete/" in req.path_url]


def test_a_safety_backup_stirling_pdf_saves_its_own_over_is_never_deleted(server, tmp_path):
    """The safety backup is named by the minute: Stirling-PDF's own backup of
    a user change in that minute replaces it, and it's never deleted (#285's
    review)."""
    real = server.handle

    def user_change_then(request):
        if "import-database" in request.path_url:
            server.files["backup_202612130300.sql"] = (b"its own", "2026-12-13T03:00:59.000001", None)
        return real(request)
    server.handle = user_change_then
    result = restore(server, tmp_path)
    assert result["cleaned"] and server.files["backup_202612130300.sql"][0] == b"its own"


def test_the_upload_holds_none_of_the_values_stirling_pdf_cant_read(server, tmp_path):
    """The fake's check fails like Stirling-PDF's on the backup as it is
    (#8244); the copy Backuparr uploads passes it."""
    result = restore(server, tmp_path, teams=("Default", "Sales; EMEA -- north"))
    assert result["cleaned"] and "Sales\\003b EMEA \\002d\\002d north" in server.imports[0]


# Registration -----------------------------------------------------------

def test_it_is_registered_as_always_encrypted_productivity_with_its_own_restore():
    meta = app_meta("stirlingpdf")
    assert meta["label"] == "Stirling-PDF" and meta["category"] == "productivity"
    assert always_encrypted("stirlingpdf") and meta["pins_certificate"] and meta["multi_instance"]
    assert restore_supported("stirlingpdf") and "stirlingpdf" in restore_actions.RESTORES
    assert backup.DRIVERS["stirlingpdf"] is StirlingPdfApp
    assert docs_page("stirlingpdf") == "stirling-pdf"
    assert meta["restore_warning"]["lead"] == "Replaces Stirling-PDF's whole database"
    assert "users, teams, API keys, shares, signing requests and settings" in meta["restore_warning"]["text"]
    # Only backups recorded when made, with their checksum (#285's review): a
    # plain script left at a destination could otherwise add an admin.
    assert restore_version.recorded_only("stirlingpdf") and restore_version.recorded_only("stirlingpdf-office")
    assert stirlingpdf.MIN_VERSION == (2, 4, 0)


@pytest.mark.version_check
def test_a_backup_without_its_record_isnt_restored(monkeypatch):
    """A plain script named like a backup and left at a destination has no
    record: it's refused before anything is asked of Stirling-PDF (#285's
    review)."""
    from backups import manifest
    monkeypatch.setattr(manifest, "get", lambda app, file: None)
    monkeypatch.setattr(restore_version, "installed_version", lambda *a: pytest.fail("Stirling-PDF was asked"))
    with pytest.raises(restore_version.BackupRefused, match="wasn't recorded when Backuparr made it, so it isn't restored"):
        restore_version.check("stirlingpdf", "stirlingpdf_20261215_220000.sql", {"url": "http://stirling-pdf:8080"})
