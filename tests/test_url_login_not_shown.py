"""An app's URL can hold a login (http://user:password@host): no error or log
line shows it, for any app, whatever answers at the URL. Plex refuses such a
URL (test_driver_plex.py)."""
import io
import json
import logging
import time

import pytest
import requests

from apps.base import where
from apps.plex import PlexError
from backups import backup
from core.config_store import app_meta

SECRET = "S3cretInTheUrl"
ANSWERS = {
    "a web page": lambda request: (200, "<html>a proxy's page</html>", {}),
    "other JSON": lambda request: (200, json.dumps({"hello": "world"}), {}),
    "a JSON list": lambda request: (200, "[]", {}),
    "refused": lambda request: (401, "no", {}),
    "not found": lambda request: (404, "no", {}),
    "an error": lambda request: (500, "no", {}),
    "a redirect elsewhere": lambda request: (302, "", {"Location": "http://elsewhere.example/"}),
    "nothing": lambda request: requests.ConnectionError(f"connection failed for {request.url}"),
    "a timeout": lambda request: requests.ReadTimeout(f"timed out for {request.url}"),
}


def build(name, folder):
    """The app's driver at a URL with a login, its other fields filled in."""
    meta = app_meta(name)
    cfg = {"url": f"{'https' if meta.get('https_only') else 'http'}://someone:{SECRET}@app.example:8443/base",
           "api_key": "key", "username": "user", "password": "pass"}
    for field in meta["extra_fields"]:
        kind = field.get("type", "text")
        if kind == "select":
            cfg[field["name"]] = field.get("default")
        elif kind in ("text", "password") and field["name"] not in cfg and not field["name"].startswith("db_"):
            cfg[field["name"]] = str(folder) if field["name"].endswith("_dir") else "x"
    return backup.build_app(name, cfg), cfg["url"]


@pytest.fixture
def quick(monkeypatch):
    """A wait takes no time but moves the clock on, so every timeout still
    runs out, and the apps that use a WebSocket make no real connection."""
    waited, clocks = [0.0], {name: getattr(time, name) for name in ("monotonic", "time")}

    def sleep(seconds):
        waited[0] += max(seconds, 0.1)
    monkeypatch.setattr(time, "sleep", sleep)
    for name, clock in clocks.items():
        monkeypatch.setattr(time, name, lambda clock=clock: clock() + waited[0])

    def refused(*args, **kwargs):
        raise ConnectionRefusedError(111, "Connection refused")
    monkeypatch.setattr("socket.create_connection", refused)


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("name", sorted(set(backup.DRIVERS) - {"plex"}))
def test_no_message_shows_a_login_in_the_url(name, answer, quick, tmp_path, monkeypatch, caplog):
    def send(_adapter, request, **kwargs):
        made = ANSWERS[answer](request)
        if isinstance(made, Exception):
            raise made
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, made[0]
        res._content = made[1].encode()
        res.headers.update({"Content-Type": "text/html", **made[2]})
        res.raw = io.BytesIO(res._content)
        return res
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    caplog.set_level(logging.DEBUG, logger="backuparr")
    app, url = build(name, tmp_path)
    shown = []
    for act in (app.app_version, app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        try:
            shown.append(str(act()))
        except Exception as exc:  # whatever it raises, as a run or Test connection shows it
            shown.append(backup.humanize_error(exc, url, app=name))
            if isinstance(exc, backup._CLEAN_MESSAGE_ERRORS):
                shown.append(str(exc))
            backup.log_failure(logging.getLogger("backuparr"), f"{name}: failed", exc, url, app=name)
    assert SECRET not in "\n".join(shown)
    assert SECRET not in caplog.text


def test_plex_refuses_a_url_with_a_login_without_showing_it(tmp_path):
    with pytest.raises(PlexError, match="without credentials") as error:
        build("plex", tmp_path)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("name", ["emby", "lazylibrarian", "seerr", "vaultwarden"])
def test_a_restore_refused_while_the_app_runs_doesnt_show_it(name, tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    app, _url = build(name, tmp_path)
    monkeypatch.setattr(f"{type(app).__module__}.stopped", lambda *args: False, raising=False)
    monkeypatch.setattr(app.session, "get", lambda *args, **kwargs: type("Answer", (), {"ok": True})())
    monkeypatch.setattr(app, "_call", lambda *args, **kwargs: {}, raising=False)
    with pytest.raises(backup.AppError, match="still answering at app.example:8443$") as error:
        app._check_stopped()
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("url, shown", [
    ("http://radarr:7878/base", "radarr:7878"), ("https://user:pw@nas.example/x?apikey=1", "nas.example"),
    ("http://host:notaport", "host"), ("http://[::1]:80", "::1:80"), ("", "the app"), (None, "the app"),
    ("no scheme", "the app"),
    # Not URLs at all: an IPv6 address without its "]", and a full-width colon.
    ("http://[fd00::10:7878", "the app"), ("http://radarr\uff1a7878", "the app")])
def test_where_names_only_the_host_and_port(url, shown):
    assert where(url) == shown
