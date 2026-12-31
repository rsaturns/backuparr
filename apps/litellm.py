"""Backup/restore driver for LiteLLM's proxy server (#385).

LiteLLM keeps its models, virtual keys, users, teams, budgets, spend and
request logs in a PostgreSQL database, always, and has no backup of its own.
So a run dumps the database with the card's database login (apps/postgres.py)
beside litellm.zip, Backuparr's own zip of LiteLLM's version and, when they're
on the card, its salt key and config.yaml: the same shape as every PostgreSQL
backup. Read from LiteLLM's source at v1.116.0 (ebddb944097f) and v1.84.0
(e1fc955464bf), and checked on both.

THE API, only to read: GET /health/readiness, public, says it's LiteLLM and
whether it has a database, so the key is only sent to a LiteLLM that has one.
GET /health/readiness/details, there since 1.84.0, gives the version, and
takes a virtual key whose only allowed route is that one. The key goes in
x-litellm-api-key, which leaves Authorization free for a reverse proxy's own
login. No redirect is followed.

THE RIGHT DATABASE: LiteLLM stores a virtual key as its SHA-256, so the
database must hold the card's (LiteLLM_VerificationToken). The master key is
never in it, so it's refused too. An exact copy of the database can't be told
apart.

THE SALT KEY: LiteLLM encrypts the credentials it stores with
LITELLM_SALT_KEY, or its master key without one. It's in LiteLLM's environment
only, and a restored database is of little use without it, so the card takes
it. It's checked by opening stored values, which are thrown away (_opens()).
_STORED lists where every secret is stored encrypted. The newest row decides:
LiteLLM wrote it with the key it has now, while an older key can still open
rows from before it was changed. One that opens only in part decides nothing:
LiteLLM keeps a row's other values as they are when one is edited.

A restore replaces the database while LiteLLM is stopped, all or nothing
(postgres.restore_database()). The salt key and config.yaml aren't put back:
LiteLLM reads them from its own environment and folder.
"""
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import stat
import zipfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.kbkdf import KBKDFHMAC, CounterLocation, Mode
from nacl.exceptions import CryptoError
from nacl.secret import SecretBox

from apps import cert_pin, postgres
from apps.base import AppError, where
from apps.servarr import SameHostSession, stopped

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (1, 84, 0)
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})[0-9A-Za-z.+-]{0,40}")
VERSION_ROUTE = "/health/readiness/details"

OWN_BACKUP = "litellm.zip"
MANIFEST = "backuparr-litellm.json"
SALT_KEY_FILE = "salt-key.txt"
CONFIG_FILE = "config.yaml"
_CONFIG_SUFFIXES = (".yaml", ".yml")
_MAX_CONFIG = 10 * 1024 * 1024

# LiteLLM's own tables, there in 1.84.0 and 1.116.0.
_TABLES = {"LiteLLM_VerificationToken", "LiteLLM_ProxyModelTable", "LiteLLM_CredentialsTable", "LiteLLM_UserTable"}
# The schemas LiteLLM's tables are in: public, unless its DATABASE_SCHEMA or
# its URL's ?schema= names another.
_SCHEMAS = """SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND c.relname = 'LiteLLM_VerificationToken' ORDER BY 1"""
# AWS's and Azure's logins with a token ask for it as a password in plain text.
_CLOUD_LOGIN = (re.compile(r"server requested a cleartext password"),
                "PostgreSQL asked for the password in plain text, as cloud logins with a token do (AWS IAM or Azure): "
                "LiteLLM needs a database login with a SCRAM password")

# Where the salt key's check looks, by table: when each row was written and its
# JSON, in the columns whose secrets both 1.84.0 and 1.116.0 always encrypt
# (1.116.0's own list, with others: proxy/db/master_key_migration.py).
_STORED = {
    "LiteLLM_ProxyModelTable": 'SELECT updated_at, litellm_params::text FROM ONLY public."LiteLLM_ProxyModelTable"',
    "LiteLLM_CredentialsTable": 'SELECT updated_at, credential_values::text FROM ONLY public."LiteLLM_CredentialsTable"',
    "LiteLLM_MCPServerTable": 'SELECT updated_at, credentials::text FROM ONLY public."LiteLLM_MCPServerTable"',
    # Settings saved in its web UI, without a time: they decide only alone.
    "LiteLLM_Config": "SELECT NULL::timestamp, param_value::text FROM ONLY public.\"LiteLLM_Config\" "
                      "WHERE param_name = 'environment_variables'"}
_MAX_ROWS = 1000
# How LiteLLM stores them (common_utils/encrypt_decrypt_utils.py): AES-256-GCM
# behind this mark, or XSalsa20-Poly1305 in base64 without one: a 24-byte
# nonce and a 16-byte tag at least, so 56 characters.
_GCM = "v2:gcm:"
_NONCE = 12
_BOX = re.compile(r"[A-Za-z0-9+/_-]{54,}={0,2}")
_FIPS_LABEL = b"litellm-at-rest:aes-256-gcm:"

# How often a restore asks again whether LiteLLM is stopped.
_STATUS_TRIES = 3
_STATUS_TIMEOUT_S = 5


class LiteLLMError(AppError):
    pass


class DatabaseLoginRequiredError(LiteLLMError):
    """The card has no database login."""
    needs_database = True


def _refusal(message):
    """An error for a LiteLLM a backup or restore can't use: it answered."""
    error = LiteLLMError(message)
    error.refusal = True
    return error


def _json(res):
    try:
        body = res.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


# The salt key ----------------------------------------------------------------

def _encrypted(value):
    """Whether a stored value looks like one LiteLLM encrypted."""
    return isinstance(value, str) and (value.startswith(_GCM) or (
        len(value) % 4 == 0 and _BOX.fullmatch(value) is not None))


def _fips_key(salt_key):
    """The key LiteLLM's FIPS build derives from the salt key (SP 800-108
    KBKDF in counter mode with HMAC-SHA256)."""
    return KBKDFHMAC(algorithm=hashes.SHA256(), mode=Mode.CounterMode, length=32, rlen=4, llen=4,
                     location=CounterLocation.BeforeFixed, label=_FIPS_LABEL, context=b"",
                     fixed=None).derive(salt_key.encode())


def _opens(value, salt_key):
    """Whether salt_key decrypts a stored value (_encrypted()). What's in it
    is thrown away."""
    marked = value.startswith(_GCM)
    try:
        data = base64.b64decode(value.removeprefix(_GCM).replace("-", "+").replace("_", "/"), validate=True)
    except (binascii.Error, ValueError):
        return False
    key = hashlib.sha256(salt_key.encode()).digest()
    if not marked:
        try:
            SecretBox(key).decrypt(data)
            return True
        except (CryptoError, ValueError):
            return False
    for each in (key, _fips_key(salt_key)):
        try:
            AESGCM(each).decrypt(data[:_NONCE], data[_NONCE:], None)
            return True
        except (InvalidTag, ValueError):
            continue
    return False


def _stored_values(text):
    """The encrypted values in one row's JSON, an object of names and values,
    which LiteLLM can also store as a JSON string holding that object."""
    try:
        found = json.loads(text)
        if isinstance(found, str):
            found = json.loads(found)
    except (TypeError, ValueError):
        return []
    return [value for value in found.values() if _encrypted(value)] if isinstance(found, dict) else []


class LiteLLMApp(postgres.AppDatabase):
    name = "litellm"
    label = "LiteLLM"
    # PostgreSQL (#301): what postgres.AppDatabase needs.
    db_error = LiteLLMError
    db_login_required = DatabaseLoginRequiredError
    db_not_theirs = "this database isn't LiteLLM's: enter the one in its DATABASE_URL."

    def __init__(self, url, api_key, salt_key=None, config_file=None, trusted_cert=None, timeout=30, db_host=None,
                 db_port=None, db_name=None, db_username=None, db_password=None, db_tls=False, db_trusted_cert=None):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.salt_key = salt_key or None
        self.config_file = (config_file or "").strip() or None
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "litellm", trusted_cert)
        self._db = (db_host, db_port, db_name, db_username, db_password, bool(db_tls), db_trusted_cert)
        self._made_version = None

    # The API ----------------------------------------------------------------

    def _get(self, path, key=False):
        res = self.session.get(f"{self.url}{path}", headers={"x-litellm-api-key": self.api_key} if key else None,
                               timeout=self.timeout, allow_redirects=False)
        if res.is_redirect:
            raise LiteLLMError("litellm: this URL redirects to another address - enter LiteLLM's own (e.g. "
                               "http://litellm:4000), with https:// if that's where it leads")
        return res

    def _check_ready(self):
        """Refuses anything but a LiteLLM with a database it can reach, from
        its public answer: the key isn't sent."""
        res = self._get("/health/readiness")
        body = _json(res)
        if res.status_code == 503 and ("db" in body or str(body.get("detail")).startswith("Service Unhealthy")):
            raise LiteLLMError("litellm: LiteLLM can't reach its database: check that PostgreSQL is running, and "
                               "LiteLLM's log")
        if res.status_code in (401, 403) or res.status_code >= 500:
            res.raise_for_status()
        if not res.ok or "status" not in body or "db" not in body:
            error = LiteLLMError("litellm: no LiteLLM at this URL - check it (e.g. http://litellm:4000)")
            # A proxy's 404 for a stopped LiteLLM isn't LiteLLM's answer
            # (restore_version.installed_version()).
            error.status = res.status_code
            raise error
        # Before 1.84.0 this answer had the version.
        self._check_version(body.get("litellm_version"))
        if body["db"] == "Not connected":
            raise _refusal("litellm: this LiteLLM has no database, so there's nothing to back up")

    @staticmethod
    def _check_version(version):
        """Refuses a version older than MIN_VERSION. None says nothing."""
        match = _VERSION.fullmatch(version) if isinstance(version, str) else None
        if match and tuple(int(part) for part in match.groups()) < MIN_VERSION:
            raise _refusal(f"litellm: LiteLLM {version} is too old - update it to 1.84.0 or newer")

    @staticmethod
    def _key_refused(res):
        """Why LiteLLM refused the virtual key. It answers 401 for a key
        without the route, as for a wrong one, and 1.84.0 answers 400 for an
        expired one."""
        error = _json(res).get("error")
        error = error if isinstance(error, dict) else {}
        if error.get("type") == "expired_key":
            return LiteLLMError("litellm: this virtual key has expired - make a new one")
        if res.status_code == 403 or "Only proxy admin" in str(error.get("message")):
            return LiteLLMError(f"litellm: this virtual key can't read LiteLLM's version - make one with the allowed "
                                f"route {VERSION_ROUTE}")
        if res.status_code == 401:
            return LiteLLMError("litellm: LiteLLM refused the virtual key - check it, or make a new one")
        return None

    def _version(self):
        """LiteLLM's version, which also proves the key."""
        self._check_ready()
        res = self._get(VERSION_ROUTE, key=True)
        if res.status_code == 404:
            raise _refusal("litellm: this LiteLLM is too old - update it to 1.84.0 or newer")
        refused = self._key_refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        version = _json(res).get("litellm_version")
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise LiteLLMError("litellm: LiteLLM didn't say its version - check the URL")
        self._check_version(version)
        return version

    def app_version(self):
        """The version this run's backup was made with, else the one now."""
        return self._made_version or self._version()

    @staticmethod
    def database_type():
        """LiteLLM keeps its data nowhere else (#301)."""
        return "postgresql"

    # The database (#301): what postgres.AppDatabase needs --------------------

    def _uses_postgresql(self, status):
        return True

    @staticmethod
    def _tables_problem(tables):
        """Why these tables aren't LiteLLM's, or None."""
        return None if _TABLES <= tables else LiteLLMApp.db_not_theirs

    def _limited(self, settings, major, key):
        """Whether virtual key key may only read the version, or None when
        the database doesn't hold it."""
        rows = postgres.query(self.name, settings, f"""
            SELECT allowed_routes = ARRAY[{postgres.literal(VERSION_ROUTE)}]::text[]
            FROM ONLY public."LiteLLM_VerificationToken"
            WHERE token = {postgres.literal(hashlib.sha256(key.encode()).hexdigest())}""", major=major)
        return rows[0][0] == "t" if rows else None

    def _prove_its_own(self, settings, major):
        """The database holds the card's virtual key, so it's this LiteLLM's."""
        if self._limited(settings, major, self.api_key) is None:
            raise LiteLLMError("litellm: this database doesn't hold this virtual key: check the database's host and "
                               "name, and that the key isn't LiteLLM's master key.")

    def _check_database(self, settings):
        """postgres.AppDatabase's checks, after LiteLLM's own setups Backuparr
        can't back up. Returns the server's major version."""
        schemas = [row[0] for row in postgres.query(self.name, settings, _SCHEMAS, major=postgres.NEWEST,
                                                    messages=(_CLOUD_LOGIN,))]
        if schemas and "public" not in schemas:
            raise LiteLLMError(f"litellm: LiteLLM's tables are in the schema {schemas[0]}, and Backuparr reads only "
                               "public: remove DATABASE_SCHEMA, or schema= from its DATABASE_URL.")
        return super()._check_database(settings)

    def _salt_key_opens(self, settings, major):
        """For each row with encrypted values, the newest first: whether the
        card's salt key opens each of them."""
        present = postgres.table_names(self.name, settings, major)
        selects = [select for table, select in _STORED.items() if table in present]
        rows = postgres.query(self.name, settings, f"SELECT stored.value FROM ({' UNION ALL '.join(selects)}) "
                              f"AS stored(at, value) ORDER BY at DESC NULLS LAST LIMIT {_MAX_ROWS}",
                              major=major) if selects else []
        return [[_opens(value, self.salt_key) for value in values]
                for values in (_stored_values(row[0]) for row in rows) if values]

    def _check_salt_key(self, settings, major):
        """Test connection's and each backup's check of the card's salt key.
        Returns what Test connection says of it."""
        if not self.salt_key:
            return "; keep its salt key somewhere safe, as the backups don't hold it"
        rows = self._salt_key_opens(settings, major)
        if not rows:
            logger.warning("litellm: the salt key couldn't be checked, as LiteLLM has no stored credentials to check it "
                           "with")
            return "; the salt key couldn't be checked, as LiteLLM has no stored credentials to check it with"
        opened, stored = sum(map(sum, rows)), sum(map(len, rows))
        if not opened:
            raise LiteLLMError("litellm: this isn't the key LiteLLM's credentials are encrypted with: check the salt "
                               "key.")
        if not any(rows[0]):
            raise LiteLLMError("litellm: this salt key is an older one, as LiteLLM's newest credentials are encrypted "
                               "with another: enter the one LiteLLM has now.")
        if not all(rows[0]):
            logger.warning("litellm: the salt key opens only part of LiteLLM's newest stored credentials, so it may be "
                           "one LiteLLM had before: check it's the one LiteLLM has now")
            return "; the salt key opens only part of LiteLLM's newest credentials: check it's the one LiteLLM has now"
        if opened < stored:
            # Stored with a key LiteLLM had before: with this one, it can't read them.
            logger.warning("litellm: the salt key opens %d of LiteLLM's %d stored values: the others were encrypted "
                           "with another key, so LiteLLM can't read them either", opened, stored)
            return f"; the salt key opens only {opened} of LiteLLM's {stored} stored values"
        return ", the salt key is right"

    # config.yaml ------------------------------------------------------------

    def _read_config(self):
        """The card's config file, or None without one. Only a .yaml or .yml
        file, once links are followed (Kubernetes mounts one), so this can't
        read another file of Backuparr's container, its own keys say."""
        path = self.config_file
        if not path:
            return None
        if not path.startswith("/"):
            raise LiteLLMError("litellm: enter the config file's full path in this container, such as "
                               "/mnt/litellm/config.yaml")
        if not all(name.lower().endswith(_CONFIG_SUFFIXES) for name in (path, os.path.realpath(path))):
            raise LiteLLMError("litellm: the config file must be a .yaml or .yml file")
        try:
            mode = os.stat(path).st_mode
            if stat.S_ISDIR(mode):
                raise IsADirectoryError
            if not stat.S_ISREG(mode):  # a pipe, say, which would never answer
                raise LiteLLMError(f"litellm: the config file {path} isn't a file")
            with open(path, "rb") as f:
                content = f.read(_MAX_CONFIG + 1)
        except FileNotFoundError:
            raise LiteLLMError(f"litellm: the config file {path} doesn't exist in this container - mount it there") \
                from None
        except IsADirectoryError:
            raise LiteLLMError(f"litellm: the config file {path} is a folder - Docker makes one when the file it "
                               "should mount doesn't exist: check the mount") from None
        except OSError as exc:
            raise LiteLLMError(f"litellm: can't read the config file {path} ({exc.strerror or type(exc).__name__}) - "
                               "give Backuparr's PUID:PGID read access to it") from None
        if not content.strip():
            raise LiteLLMError(f"litellm: the config file {path} is empty")
        if len(content) > _MAX_CONFIG:
            raise LiteLLMError(f"litellm: the config file {path} is over {_MAX_CONFIG // 1024 ** 2} MB, so it isn't "
                               "LiteLLM's")
        return content

    # Test connection and backups ---------------------------------------------

    def test_connection(self):
        version = self._version()
        settings = self._postgres_for(None)
        major = self._check_database(settings)
        message = f"litellm {version} reachable, its PostgreSQL {major} database readable"
        if self._read_config() is not None:
            message += ", its config file too"
        message += self._check_salt_key(settings, major)
        if not self._limited(settings, major, self.api_key):
            message += f"; this virtual key can do more than it needs: allow it only {VERSION_ROUTE}"
        return message

    def _own_backup(self, dest_dir, version):
        """litellm.zip: LiteLLM's version and what the card adds to the
        database."""
        config = self._read_config()
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, OWN_BACKUP)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(MANIFEST, json.dumps({"litellm_version": version}, indent=2))
            if self.salt_key:
                zf.writestr(SALT_KEY_FILE, self.salt_key + "\n")
            if config is not None:
                zf.writestr(CONFIG_FILE, config)
        held = [what for what, there in (("the salt key", self.salt_key), ("the config file", config)) if there]
        logger.info("litellm: backing up the database%s (LiteLLM %s)...",
                    f", {' and '.join(held)}" if held else "", version)
        if not self.salt_key:
            logger.info("litellm: this backup doesn't hold the salt key, which a restored LiteLLM needs to read its "
                        "stored credentials: keep it somewhere safe")
        return path

    def backup(self, dest_dir):
        self._made_version = None
        version = self._version()

        def check(settings):
            major = self._check_database(settings)
            self._check_salt_key(settings, major)
            return major

        folder = postgres.backup_with_database(self.name, self.label, self._postgres_for(None), dest_dir, check,
                                               lambda: self._own_backup(dest_dir, version))
        self._made_version = version
        return folder

    # Restores ---------------------------------------------------------------

    def check_restore_target(self):
        """The Restore tab's check, while LiteLLM still runs: the database a
        restore will replace is this LiteLLM's, as for a backup. Its salt key
        isn't checked, as a new install's can still be changed."""
        self._check_database(self._postgres_for(None))

    def _stopped(self):
        """Whether LiteLLM is stopped: True, False, or None when it can't be
        told (servarr.stopped())."""
        return stopped(self.session, f"{self.url}/health/liveliness", _STATUS_TRIES, _STATUS_TIMEOUT_S)

    def _require_stopped(self):
        found = self._stopped()
        if found is None:
            raise LiteLLMError(f"litellm: LiteLLM gave no clear answer in {_STATUS_TRIES} tries, so Backuparr can't "
                               "tell it's stopped: stop it, then restore again.")
        if not found:
            raise LiteLLMError(f"litellm: stop LiteLLM before restoring - it's still answering at {where(self.url)}")

    def _fits(self, settings, card_key):
        """What doesn't fit the restored database: (whether the card's virtual
        key isn't in it, whether its salt key doesn't open the credentials).
        The restore is done, so this never fails it."""
        try:
            major = postgres.server_major(self.name, settings)
            key_missing = bool(card_key) and self._limited(settings, major, card_key) is None
            rows = self._salt_key_opens(settings, major) if self.salt_key else []
            return key_missing, bool(rows) and not any(rows[0])
        except Exception as exc:  # noqa: BLE001 - whatever it is, the restore worked
            logger.warning("litellm: the database is restored, but Backuparr couldn't check the keys in Settings "
                           "against it (%s): start LiteLLM, then run Test connection", type(exc).__name__)
            return False, False

    def restore_with_database(self, archive, work_dir, database, elsewhere=False, card_key=None):
        """Replaces LiteLLM's database with the backup's while LiteLLM is
        stopped, all or nothing. database: Settings with LiteLLM's own login.
        card_key: the card's virtual key, None when the restore goes to
        another URL. Returns {"database": True, "settings": "restored", ...,
        "key_changed": the card's virtual key isn't in the backup,
        "salt_changed": the card's salt key doesn't open its credentials}."""
        self._require_stopped()
        postgres.restore_database(self.name, self.label, archive, work_dir, database, LiteLLMError,
                                  still_running=lambda: self._stopped() is not True)
        logger.info("litellm: restored the database - start LiteLLM to load it")
        key_changed, salt_changed = self._fits(database, card_key)
        return {"database": True, "settings": "restored", "restart_unanswered": False, "key_changed": key_changed,
                "salt_changed": salt_changed}
