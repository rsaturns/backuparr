"""Backup/restore driver for Stirling-PDF (#285).

Stirling-PDF 2.4.0 or newer, with login on and its built-in H2 database,
makes, lists, downloads, deletes and imports its own database backups over
its API, for admins only, with an API key sent as X-API-KEY (DatabaseController,
DatabaseService and ProprietaryUIDataController at v3.6.1, be83ff25cf37).
Before 2.4.0 a default install has no backup API: its settings.yml names
PostgreSQL, so the H2-only routes aren't loaded (#5528 fixed that).

BACKUP: GET /api/v1/proprietary/ui-data/database lists each backup_*.sql
with its time and size; GET /api/v1/database/createDatabaseBackup makes one
and answers success whatever happened (a failure shows only in its log).
Its name is backup_<yyyyMMddHHmm>.sql, in the server's own minute, and it
replaces a file of the same name: Stirling-PDF also makes one at midnight
and after nearly every change to a user (password, API key, team, two-step
login). So the run lists, makes, lists again, and needs exactly one new or
changed file: one listed before is Stirling-PDF's own backup of the same
minute, which Backuparr's replaced, and is never deleted. The file is
downloaded from GET /api/v1/database/download/<name>; Backuparr's archive is
that SQL script unchanged. Stirling-PDF deletes its oldest backup when it
has more than 5 others (backup_user_* never count); Backuparr's copy is
deleted once its own backup is confirmed good (#304, backups.app_copies),
and only while Stirling-PDF still lists it as it was.

RESTORE: POST /api/v1/database/import-database (multipart fileInput) checks
the script and runs it on the live database; a statement that fails then is
only logged, and the call still answers success. Its check overflows the
stack on any text value longer than about 1,500 characters (Stirling-PDF
#8244): from 3.0.0 every backup holds one, its JWT signing key. It also
misreads ";", "--", "/*" and "*/" inside a value as SQL. So Backuparr uploads
a copy where those values are written in short pieces and escapes that H2
reads back as the same value (restorable_copy()); the backup itself stays as
Stirling-PDF made it. Before the import, Stirling-PDF makes a backup of its
data as it is now, which Backuparr never deletes: a statement that fails
during the import shows only in Stirling-PDF's log, and Stirling-PDF can
save its own backup over that name in the same minute. It's named like
Stirling-PDF's own, so it leaves with them, the oldest dropped past 5
others. The import is kept as backup_user_<yyyyMMddHHmm>.sql, which
Stirling-PDF never drops: a second import in the same minute still runs,
then answers HTTP 500 as that name is taken. Stirling-PDF keeps its users
cached until it restarts. After a restore that worked, the card's key is
checked at the card's own URL: while it works, the import's copy is
deleted; otherwise the log names it.
"""
import logging
import os
import re
import shutil
import tempfile
from urllib.parse import quote

import requests

from apps import cert_pin
from apps.base import AppError, listed, note_copy, note_late, reached_app
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession, UnsendableError

logger = logging.getLogger(f"backuparr.{__name__}")

# 2.4.0: the first whose backup API is there on a default install (#5528).
MIN_VERSION = (2, 4, 0)
_RELEASE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
# Stirling-PDF's own backups, and the copies its import keeps.
_BACKUP_NAME = re.compile(r"backup_\d{12}\.sql")
_IMPORT_NAME = re.compile(r"backup_user_\d{12}\.sql")
# The start of H2's SCRIPT output: "-- H2 2.4.240; ".
_HEADER = re.compile(r"-- H2 (\d+\.\d+\.\d+); *")
_USERS_TABLE = re.compile(r'CREATE (?:CACHED |MEMORY )?TABLE "PUBLIC"\."USERS"\(')
_USERS_ROW = 'INSERT INTO "PUBLIC"."USERS"('
# Each wait (#285): Stirling-PDF answers once its backup or import is done.
_BACKUP_TIMEOUT_S = 30 * 60
_IMPORT_TIMEOUT_S = 30 * 60
_DOWNLOAD_TIMEOUT_S = 30 * 60
# A proxy's answers when it gave up waiting for Stirling-PDF, which may go on.
_CUT_OFF = (502, 503, 504)
# Its import's answer when the script was refused before it ran.
_REFUSED = re.compile(r"SQL script contains|Backup verification failed|Failed to validate SQL script")
_KEY_WHERE = "an admin's API key, from Settings > Preferences > API Keys"
_DATABASE_PAGE = "Stirling-PDF's Database page (Settings > Server > Database)"
_MIB = 1024 * 1024

# restorable_copy(): no piece of a value is longer than this, well under
# what Stirling-PDF's check can read (#8244).
_PIECE = 256
# What Stirling-PDF's check misreads inside a value, and the escape each
# character is written as in a U& literal (";" splits statements, "--" and
# "/*" "*/" are taken for comments).
_MISREAD = (";", "--", "/*", "*/")
_ESCAPES = {";": "\\003b", "-": "\\002d", "*": "\\002a"}
# The text before a literal's quote that says what it is, in H2's script.
_PLAIN = re.compile(r"[(,] *$")
_UNICODE = re.compile(r"(?:^|[\s(,])U&$")
_BINARY = re.compile(r"(?:^|[\s(,])X$")
_JSON = re.compile(r"(?:^|[\s(,])JSON $")
# One unit of a U& literal's body: an escaped quote, an escaped backslash,
# a \+XXXXXX or \XXXX escape, or a character.
_UNICODE_UNIT = re.compile(r"''|\\\\|\\\+[0-9A-Fa-f]{6}|\\[0-9A-Fa-f]{4}|.", re.DOTALL)
_PLAIN_UNIT = re.compile(r"''|.", re.DOTALL)


class StirlingPdfError(AppError):
    pass


def _refusal(message):
    """An error for an install a backup or restore can't use: it answered."""
    error = StirlingPdfError(message)
    error.refusal = True
    return error


def _cut_off(exc=None, status=None):
    """What cut a request off while Stirling-PDF may still act on it, or
    None when it never reached Stirling-PDF."""
    if status in _CUT_OFF:
        return f"a proxy in front of Stirling-PDF gave up waiting (HTTP {status})"
    if isinstance(exc, requests.ReadTimeout):
        return "Stirling-PDF didn't answer within 30 minutes"
    if exc is not None and reached_app(exc):
        return "the connection to Stirling-PDF dropped"
    return None


def _then(exc, sentence):
    """An error's text with one more sentence."""
    return f"{str(exc).rstrip('.')}. {sentence}"


def _version_tuple(text):
    match = _RELEASE.fullmatch(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def _named(names):
    """"a" or "a and b"."""
    return " and ".join(names)


# The script, for the archive check and the restore --------------------------

class _NotScript(ValueError):
    """A line Backuparr can't read as H2's script."""


def _close(line, start, quote_char):
    """The index of the quote that closes the one at start (a doubled
    quote inside is part of the text)."""
    i = start + 1
    while True:
        i = line.find(quote_char, i)
        if i < 0:
            raise _NotScript("a quote isn't closed")
        if line.startswith(quote_char * 2, i):
            i += 2
            continue
        return i


def _units(body, unicode):
    return (_UNICODE_UNIT if unicode else _PLAIN_UNIT).findall(body)


def _pieces(units):
    """units grouped into pieces of at most _PIECE characters."""
    pieces, current = [], ""
    for unit in units:
        if current and len(current) + len(unit) > _PIECE:
            pieces.append(current)
            current = ""
        current += unit
    if current:
        pieces.append(current)
    return pieces or [""]


def _escaped(body):
    """A U& literal's body with what Stirling-PDF's check misreads written
    as escapes, which H2 reads back as the same characters."""
    misread = {char for token in _MISREAD if token in body for char in token if char in _ESCAPES}
    return "".join(_ESCAPES[char] if char in misread else char for char in body)


def _text(body, unicode):
    """A plain or U& literal's body as one or more literals joined with ||,
    each short and free of what Stirling-PDF's check misreads."""
    if any(token in body for token in _MISREAD):
        if not unicode:
            body = body.replace("\\", "\\\\")  # a plain backslash, as a U& literal writes it
            unicode = True
        body = _escaped(body)
    prefix = "U&" if unicode else ""
    return " || ".join(f"{prefix}'{piece}'" for piece in _pieces(_units(body, unicode)))


def _needs_rewrite(body):
    return len(body) > _PIECE or any(token in body for token in _MISREAD)


def _rewrite_line(line):
    """One line of the script with each long or misread value rewritten, and
    how many were. Raises _NotScript when a quote isn't closed."""
    if "'" not in line or line.lstrip().startswith("--"):
        return line, 0
    out, last, i, count = [], 0, 0, 0
    while i < len(line):
        char = line[i]
        if char == '"':
            i = _close(line, i, '"') + 1
            continue
        if char != "'":
            i += 1
            continue
        end = _close(line, i, "'")
        body, head = line[i + 1:end], line[:i]
        if _UNICODE.search(head) and _needs_rewrite(body):
            out.append(line[last:i - 2])
            out.append(_text(body, unicode=True))
        elif _BINARY.search(head) and len(body) > _PIECE:
            out.append(line[last:i - 1])
            out.append(" || ".join(f"X'{body[n:n + _PIECE]}'" for n in range(0, len(body), _PIECE)))
        elif _JSON.search(head) and _needs_rewrite(body):
            out.append(line[last:i - 5])
            out.append(f"({_text(body, unicode=False)}) FORMAT JSON")
        elif _PLAIN.search(head) and _needs_rewrite(body):
            out.append(line[last:i])
            out.append(_text(body, unicode=False))
        else:
            i = end + 1
            continue
        count += 1
        last = i = end + 1
    out.append(line[last:])
    return "".join(out), count


def _lines(path):
    """The script's lines, as text. Raises StirlingPdfError when it isn't
    UTF-8."""
    with open(path, encoding="utf-8", newline="") as src:
        try:
            yield from src
        except UnicodeDecodeError:
            raise StirlingPdfError("stirlingpdf: it isn't a Stirling-PDF database backup (not UTF-8 text)") from None


def check_backup(path):
    """The archive check (archive_check's _SINGLE_FILE), for a backup and
    again before a restore: the file is H2's script (its header line), holds
    Stirling-PDF's users table with at least one user, every quote in it is
    closed (so restorable_copy() can read it), and it ends with a whole
    statement. Returns H2's version from the header."""
    version, table, rows, last = None, False, 0, ""
    for number, line in enumerate(_lines(path), start=1):
        if number == 1:
            match = _HEADER.fullmatch(line.rstrip("\r\n"))
            if not match:
                raise StirlingPdfError("stirlingpdf: it isn't a Stirling-PDF database backup (no H2 script header)")
            version = match.group(1)
            continue
        if not table and _USERS_TABLE.match(line):
            table = True
        elif line.startswith(_USERS_ROW):
            rows += 1
        try:
            _rewrite_line(line)
        except _NotScript:
            raise StirlingPdfError(f"stirlingpdf: line {number} in it can't be read: it's damaged") from None
        if line.strip():
            last = line
    if version is None:
        raise StirlingPdfError("stirlingpdf: it's empty")
    if not table or not rows:
        raise StirlingPdfError("stirlingpdf: it has no users table with a user in it: it isn't a whole Stirling-PDF "
                               "database backup")
    if not last.rstrip().endswith(";"):
        raise StirlingPdfError("stirlingpdf: it ends partway through a statement: it was cut short")
    return version


def restorable_copy(path, work):
    """The script to upload, and how many values were rewritten: path
    itself, or a copy in work where each text value longer than _PIECE
    characters, or holding ";", "--", "/*" or "*/", is written as short
    pieces joined with || (with those characters as U& escapes), binary ones
    as X'..' pieces and JSON ones as (..) FORMAT JSON. H2 reads each back as
    the same value; Stirling-PDF's import check can't read them otherwise
    (#8244)."""
    copy = os.path.join(work, "restore.sql")
    count = 0
    with open(copy, "w", encoding="utf-8", newline="") as dst:
        for line in _lines(path):
            try:
                line, rewritten = _rewrite_line(line)
            except _NotScript:
                raise StirlingPdfError("stirlingpdf: the backup is damaged (a quote isn't closed)") from None
            count += rewritten
            dst.write(line)
    if not count:
        os.remove(copy)
        return path, 0
    return copy, count


class StirlingPdfApp:
    def __init__(self, url, api_key, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "stirlingpdf", trusted_cert)
        self._made_version = None

    # ----------------------------------------------------------------- API --
    def _request(self, method, path, key=None, **kwargs):
        headers = kwargs.pop("headers", {})
        headers["X-API-KEY"] = key or self.api_key
        kwargs.setdefault("timeout", self.timeout)
        return self.session.request(method, f"{self.url}{path}", headers=headers, **kwargs)

    @staticmethod
    def _refused(res):
        """The error for a refused key, or None."""
        if res.status_code == 401:
            return StirlingPdfError(f"stirlingpdf: the API key was refused - check it ({_KEY_WHERE})")
        if res.status_code == 403:
            return _refusal("stirlingpdf: the API key's user isn't an admin - use the key of a dedicated admin "
                            "account")
        return None

    def _call(self, method, path, **kwargs):
        res = self._request(method, path, **kwargs)
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        return res

    def _json(self, method, path, **kwargs):
        try:
            body = self._call(method, path, **kwargs).json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise StirlingPdfError(f"stirlingpdf: Stirling-PDF's answer to {path} wasn't what Backuparr expects")
        return body

    def _check(self):
        """Stirling-PDF's version ("3.6.1"), once it's checked that this is
        Stirling-PDF 2.4.0 or newer with login on, and the key is an
        admin's (app-config, which any signed-in user may read)."""
        res = self._request("GET", "/api/v1/config/app-config")
        refused = self._refused(res)
        if refused:
            raise refused
        try:
            config = res.json() if res.ok else None
        except ValueError:
            config = None
        version = config.get("appVersion") if isinstance(config, dict) else None
        if not isinstance(version, str) or not version.strip():
            raise StirlingPdfError("stirlingpdf: no Stirling-PDF at this URL - check it (e.g. http://stirling-pdf:8080)")
        version = version.strip()
        found = _version_tuple(version)
        if found is None:
            raise _refusal(f"stirlingpdf: Stirling-PDF {version[:40]} is a development build, which Backuparr doesn't "
                           "back up: use a release, 2.4.0 or newer")
        if found < MIN_VERSION:
            raise _refusal(f"stirlingpdf: Stirling-PDF {version} is too old - update it to 2.4.0 or newer")
        if config.get("enableLogin") is not True:
            raise _refusal("stirlingpdf: login is off in Stirling-PDF, and only an admin can back it up - turn login "
                           "on (see the docs)")
        if config.get("isAdmin") is not True:
            raise _refusal("stirlingpdf: the API key's user isn't an admin - use the key of a dedicated admin account")
        return version

    def app_version(self):
        """The version read when this run made its backup, else Stirling-PDF's
        own."""
        return self._made_version or self._check()

    def _entries(self, key=None):
        """Each backup Stirling-PDF lists, in note_copy()'s form: {"name",
        "date", "size"}. Refuses an install on another database than its
        built-in one, which has no backups."""
        body = self._json("GET", "/api/v1/proprietary/ui-data/database", key=key)
        if body.get("versionUnknown") is True:
            raise _refusal("stirlingpdf: Stirling-PDF uses its own PostgreSQL database, and only its built-in database "
                           "can be backed up")
        files = body.get("backupFiles")
        if not isinstance(files, list):
            raise StirlingPdfError("stirlingpdf: Stirling-PDF's list of backups didn't come back as expected")
        return [{"name": entry["fileName"], "date": str(entry.get("modificationDate")), "size": entry.get("fileSize")}
                for entry in files if isinstance(entry, dict) and isinstance(entry.get("fileName"), str)
                and (_BACKUP_NAME.fullmatch(entry["fileName"]) or _IMPORT_NAME.fullmatch(entry["fileName"]))]

    def _key_works(self, key):
        try:
            return self._request("GET", "/api/v1/proprietary/ui-data/database", key=key).status_code == 200
        except (UnsendableError, requests.RequestException):
            return False

    def _delete(self, name, key=None):
        """Deletes a file from Stirling-PDF's backups. True once it's gone."""
        try:
            self._call("GET", f"/api/v1/database/delete/{quote(name, safe='')}", key=key)
            logger.info("stirlingpdf: deleted %s from Stirling-PDF's backups", name)
            return True
        except (StirlingPdfError, requests.RequestException) as exc:
            reason = str(exc).removeprefix("stirlingpdf: ") if isinstance(exc, StirlingPdfError) else type(exc).__name__
            logger.warning("stirlingpdf: couldn't delete %s from Stirling-PDF's backups (%s) - delete it on %s", name,
                           reason, _DATABASE_PAGE)
            return False

    # -------------------------------------------------------- app copies --
    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self._entries())

    def copies_now(self):
        return [entry for entry in self._entries() if _BACKUP_NAME.fullmatch(entry["name"])]

    def delete_copy(self, copy):
        # Stirling-PDF saves its own backup over one of the same minute: if it
        # has since, the file is its own now (#285).
        if not listed(copy, self._entries()):
            raise StirlingPdfError(f"stirlingpdf: Stirling-PDF has since saved its own backup as {copy['name']}, so "
                                   "it's left there")
        self._call("GET", f"/api/v1/database/delete/{quote(copy['name'], safe='')}")

    # ------------------------------------------------------------- test --
    def check_restore_target(self):
        """The Restore tab's check (restore_version), while Stirling-PDF
        runs: login on, the key an admin's, its built-in database."""
        self._check()
        self._entries()

    def test_connection(self):
        version = self._check()
        count = sum(1 for entry in self._entries() if _BACKUP_NAME.fullmatch(entry["name"]))
        return (f"stirlingpdf {version} reachable, the API key is an admin's, {count} backup"
                f"{'' if count == 1 else 's'} in Stirling-PDF")

    # ----------------------------------------------------------- backup --
    def _make_backup(self, before, what="its backup", late=True):
        """Has Stirling-PDF make a backup, and returns it as listed and
        whether it was saved over a file of the same name (one Stirling-PDF
        made itself in the same minute), which is never Backuparr's to
        delete. late: note a backup it may still finish (backup runs only)."""
        logger.info("stirlingpdf: asking Stirling-PDF to make %s...", what)

        def cut_off(cause):
            if late:
                note_late(self, "stirlingpdf", before=before)
            return StirlingPdfError(f"stirlingpdf: {cause}, so it may still be making the backup: check "
                                    f"{_DATABASE_PAGE} for a leftover file")
        try:
            res = self._request("GET", "/api/v1/database/createDatabaseBackup",
                                timeout=(self.timeout, _BACKUP_TIMEOUT_S))
        except requests.RequestException as exc:
            cause = _cut_off(exc)
            if cause:
                raise cut_off(cause) from None
            raise
        if res.status_code in _CUT_OFF:
            raise cut_off(_cut_off(status=res.status_code))
        refused = self._refused(res)
        if refused:
            raise refused
        if not res.ok:
            raise StirlingPdfError(f"stirlingpdf: Stirling-PDF couldn't make a backup (HTTP {res.status_code}): see "
                                   "its log")
        after = [entry for entry in self._entries() if _BACKUP_NAME.fullmatch(entry["name"])]
        new = [entry for entry in after if entry["name"] not in before]
        replaced = [entry for entry in after if entry["name"] in before
                    and (entry["date"], entry["size"]) != (before[entry["name"]]["date"], before[entry["name"]]["size"])]
        if len(new) + len(replaced) > 1:
            raise StirlingPdfError("stirlingpdf: Stirling-PDF made more than one backup during this run: run it again")
        if not new and not replaced:
            raise StirlingPdfError("stirlingpdf: Stirling-PDF didn't make a backup: see its log.")
        if replaced:
            logger.warning("stirlingpdf: Stirling-PDF saved this backup over %s, a backup of the same minute, so "
                           "Backuparr leaves it there", replaced[0]["name"])
            return replaced[0], True
        return new[0], False

    def _download(self, name, path):
        try:
            with self._request("GET", f"/api/v1/database/download/{quote(name, safe='')}", stream=True,
                               headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                               timeout=(self.timeout, _DOWNLOAD_TIMEOUT_S)) as res:
                refused = self._refused(res)
                if refused:
                    raise refused
                if res.status_code != 200:
                    raise StirlingPdfError(f"stirlingpdf: Stirling-PDF refused the download of {name} "
                                           f"(HTTP {res.status_code})")
                encoded = res.headers.get("Content-Encoding", "identity").lower() != "identity"
                expected = None if encoded else res.headers.get("Content-Length")
                with open(path, "wb") as f:
                    for chunk in res.iter_content(chunk_size=_MIB):
                        f.write(chunk)
        except requests.RequestException as exc:
            raise StirlingPdfError(f"stirlingpdf: the download of {name} failed ({type(exc).__name__})") from None
        if expected and expected.isdigit() and os.path.getsize(path) != int(expected):
            raise StirlingPdfError(f"stirlingpdf: the download of {name} was cut short - back up again")

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        version = self._check()
        before = {entry["name"]: entry for entry in self._entries() if _BACKUP_NAME.fullmatch(entry["name"])}
        entry, replaced = self._make_backup(before)
        if not replaced:
            note_copy(self, "stirlingpdf", entry["name"], date=entry["date"], size=entry["size"])
        path = os.path.join(dest_dir, "stirling-pdf.sql")
        self._download(entry["name"], path)
        logger.info("stirlingpdf: downloaded %s (%d bytes)", entry["name"], os.path.getsize(path))
        self._made_version = version
        return path

    # ---------------------------------------------------------- restore --
    def _way_back(self, safety):
        """What to restore if the import went wrong. Backuparr's own backup
        first: it sends a copy Stirling-PDF's import can read, and Stirling-PDF's
        own import of the safety backup can't read most 3.x backups (#8244).
        The safety backup only while it's still listed as it was made: one
        Stirling-PDF saved over in the same minute may hold the restored data
        (#285's review)."""
        newest = "Backuparr's newest backup from before this restore"
        try:
            intact = listed(safety, self._entries())
        except (StirlingPdfError, requests.RequestException):
            intact = None
        if intact is False:
            return f"restore {newest}: Stirling-PDF has since saved over {safety['name']}, the backup it made first"
        unless = "" if intact else ", unless Stirling-PDF has saved over it since"
        return (f"restore {newest}, or import {safety['name']}, the backup Stirling-PDF made first{unless}, on "
                f"{_DATABASE_PAGE} (see the docs)")

    def _import(self, path, safety):
        """Has Stirling-PDF import the script. Returns whether it kept its
        own copy of it (no: another import already has this minute's name).
        Raises StirlingPdfError, saying whether anything changed. safety: the
        backup Stirling-PDF made first, as listed, which stays either way."""
        def unchanged(reason):
            return StirlingPdfError(f"stirlingpdf: {reason}, so nothing was restored")

        def unsure(reason):
            return StirlingPdfError(f"stirlingpdf: {reason}. If its data isn't as it was, {self._way_back(safety)}")
        body = MultipartFile(path, "fileInput", "backuparr-restore.sql", "application/sql")
        try:
            res = self._request("POST", "/api/v1/database/import-database", data=body,
                                headers={"Content-Type": body.content_type}, timeout=(self.timeout, _IMPORT_TIMEOUT_S))
        except requests.RequestException as exc:
            cause = _cut_off(exc)
            if cause:
                raise unsure(f"{cause}, so it may still be importing the backup: check its log") from None
            raise unchanged(f"couldn't send the backup to Stirling-PDF ({type(exc).__name__})") from None
        finally:
            body.close()
        if res.status_code in _CUT_OFF:
            raise unsure(f"{_cut_off(status=res.status_code)}, so it may still be importing the backup: check its log")
        refused = self._refused(res)
        if refused:
            raise unchanged(str(refused).removeprefix("stirlingpdf: "))
        if res.status_code == 413:
            raise unchanged("Stirling-PDF refused the backup as too large: raise its SPRING_SERVLET_MULTIPART_"
                            "MAX_FILE_SIZE (2000MB unless it's set), and a reverse proxy's limit too")
        if res.ok:
            return True
        try:
            answer = res.json()
        except ValueError:
            answer = None
        message = answer.get("message") if isinstance(answer, dict) else None
        message = message if isinstance(message, str) else ""
        if res.status_code == 500 and _IMPORT_NAME.search(message):
            # The import ran, then its copy's name was taken (#285).
            return False
        if _REFUSED.search(message):
            reason = message.removeprefix("Failed to import database: ").strip()[:200]
            raise unchanged(f"Stirling-PDF refused the backup ({reason}) - its log says which line")
        raise unsure(f"Stirling-PDF's import failed (HTTP {res.status_code}) - its log says why")

    def restore_from_file(self, local_path, card_key=None):
        """Restores Stirling-PDF's backup. card_key: the card's own key, when
        the restore goes to the card's URL. Returns {"safety": the backup
        Stirling-PDF made first, "imported": its copy of the import (None
        when it couldn't keep one, or it isn't known), "key_ok": the card's
        key works afterwards (None when it wasn't checked: another URL),
        "cleaned": the import's copy was deleted, "left": what's still to
        delete by hand, as the log names it, or None}. The safety backup is
        never deleted."""
        logger.info("stirlingpdf: checking the backup...")
        check_backup(local_path)
        self._check()
        before = {entry["name"]: entry for entry in self._entries() if _BACKUP_NAME.fullmatch(entry["name"])}
        work = tempfile.mkdtemp(prefix="stirlingpdf-", dir=os.path.dirname(local_path) or None)
        try:
            upload, rewritten = restorable_copy(local_path, work)
            if rewritten:
                logger.info("stirlingpdf: %d value%s in the backup %s written in pieces for Stirling-PDF's import "
                            "check, which can't read %s whole (its issue #8244); Stirling-PDF reads %s back the same",
                            rewritten, "" if rewritten == 1 else "s", "is" if rewritten == 1 else "are",
                            "it" if rewritten == 1 else "them", "it" if rewritten == 1 else "them")
            try:
                entry, _replaced = self._make_backup(before, what="a backup of its data as it is now", late=False)
            except StirlingPdfError as exc:
                raise StirlingPdfError(_then(exc, "Nothing was restored.")) from None
            safety = entry["name"]
            logger.info("stirlingpdf: Stirling-PDF saved its data as it is now as %s, which stays with its own backups "
                        "until it drops it as its oldest", safety)
            imports_before = {item["name"] for item in self._entries() if _IMPORT_NAME.fullmatch(item["name"])}
            logger.info("stirlingpdf: importing the backup - it replaces Stirling-PDF's whole database: users, teams, "
                        "API keys, shares, signing requests and settings...")
            kept_copy = self._import(upload, entry)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        logger.info("stirlingpdf: Stirling-PDF imported the backup. A statement that failed shows only in its log: if "
                    "one did, %s", self._way_back(entry))
        if not kept_copy:
            logger.warning("stirlingpdf: Stirling-PDF couldn't keep its own copy of this import, as another import "
                           "this minute already took the name: nothing else is affected")
        result = {"safety": safety, "imported": None, "key_ok": None, "cleaned": False, "left": None}
        if card_key:
            result["key_ok"] = self._key_works(card_key)
        # The import's copy is found with a key the restored database still
        # has: the card's, or at another URL the one given for this restore.
        lister = card_key if result["key_ok"] else (None if card_key else self.api_key)
        if kept_copy and lister:
            try:
                new = [item["name"] for item in self._entries(key=lister) if _IMPORT_NAME.fullmatch(item["name"])
                       and item["name"] not in imports_before]
                result["imported"] = new[0] if len(new) == 1 else None
            except (StirlingPdfError, requests.RequestException):
                pass
        # Backuparr's file: the import's copy, which Stirling-PDF never drops.
        # The safety backup stays (#285's review).
        known = [result["imported"]] if result["imported"] else []
        unknown_copy = kept_copy and result["imported"] is None
        files = _named(known + (["this import's backup_user_ file"] if unknown_copy else []))
        if result["key_ok"]:
            failed = [name for name in known if not self._delete(name, key=card_key)]
            failed += ["this import's backup_user_ file"] if unknown_copy else []
            result["cleaned"] = not failed
            result["left"] = _named(failed) or None
            if unknown_copy:
                logger.warning("stirlingpdf: delete this import's backup_user_ file on %s", _DATABASE_PAGE)
            return self._restart(result)
        result["left"] = files or None
        if result["key_ok"] is False:
            logger.warning("stirlingpdf: the API key in Settings doesn't work after the restore: the restored database "
                           "has the keys it was backed up with. Make a key for an admin of the restored Stirling-PDF "
                           "and enter it in Settings%s", f", then delete {files} on {_DATABASE_PAGE}" if files else "")
        elif files:
            logger.warning("stirlingpdf: delete %s on %s once you've checked the restore", files, _DATABASE_PAGE)
        return self._restart(result)

    @staticmethod
    def _restart(result):
        # Stirling-PDF keeps its users cached, and the import doesn't clear them.
        logger.warning("stirlingpdf: restart Stirling-PDF so it loads the restored database")
        return result
