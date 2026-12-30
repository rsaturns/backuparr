"""apps/silverbullet.py (#383): a SilverBullet 3.0.1 data folder as it lays
it out, its spaces.json, and /.instance and /.ping as 3.0.1 answers them."""
import io
import json
import os
import re

import pytest
import requests

from apps.silverbullet import SPACES, SilverbulletApp, SilverbulletError

URL = "http://silverbullet:3000"
STAMP = "3.0.1-0-g1a4e3ad6-2026-11-26T10-51-36Z"
INSTANCE = "0f5c2b7a-6a0e-4f7c-9a6d-2f8b1c3d4e5f"
# SilverBullet's mount of the data folder, unlike Backuparr's own tmp_path
# one: X-Space-Path reports SilverBullet's path, not Backuparr's.
REMOTE = "/data"


@pytest.fixture
def data(tmp_path):
    """A SilverBullet data folder: a root-bound space and a prefix-bound one,
    both in spaces/<id>, plus the rest of the folder's files."""
    root = tmp_path / "silverbullet"
    for sub in ("spaces/root", "spaces/work", "search", ".chrome-data"):
        (root / sub).mkdir(parents=True)
    (root / "spaces/root/index.md").write_text("# Root\n")
    (root / "spaces/work/start.md").write_text("# Work\n")
    (root / SPACES).write_text(json.dumps({
        "root": {"name": "Root", "binding": {"prefix": ""}, "access": "read"},
        "work": {"name": "Work", "binding": {"prefix": "/work"}, "access": "write"},
    }))
    (root / SPACES).chmod(0o600)
    (root / "users.json").write_text(json.dumps({"alice": {"password": "hash"}}))
    (root / "server.json").write_text("{}")
    (root / "update-check.json").write_text("{}")
    (root / "search/index.db").write_bytes(b"index")
    return root


@pytest.fixture
def server(data, monkeypatch):
    """Answers each path from `routes` (status, body, or (status, body,
    headers)), or raises an exception; records the requests."""
    state = type("Server", (), {})()
    state.sent = []

    def ok(path):
        return (200, "OK", {"Cache-Control": "no-cache", "X-Server-Version": STAMP, "X-Space-Path": f"{REMOTE}/{path}"})

    state.routes = {
        "/.instance": (200, json.dumps({"instance": INSTANCE, "version": STAMP}),
                       {"Content-Type": "application/json"}),
        "/.ping": ok("spaces/root"),
        "/work/.ping": ok("spaces/work"),
    }

    def send(_adapter, request, **kwargs):
        state.sent.append(request.copy())
        answer = state.routes.get(request.path_url.split("?")[0], (404, "404 page not found"))
        if isinstance(answer, Exception):
            raise answer
        status, body, *rest = answer
        headers = rest[0] if rest else {}
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res._content = body.encode() if isinstance(body, str) else body
        res.headers["Content-Type"] = headers.get("Content-Type", "text/html; charset=utf-8")
        for name, value in headers.items():
            res.headers[name] = value
        res.raw = io.BytesIO(res._content)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


@pytest.fixture
def app(data):
    return SilverbulletApp(f"{URL}/", data_dir=str(data))


def write_spaces(data, spaces):
    (data / SPACES).write_text(json.dumps(spaces))


def answer_versions(server, version):
    server.routes["/.instance"] = (200, json.dumps({"instance": INSTANCE, "version": version}),
                                   {"Content-Type": "application/json"})


# --- SilverBullet's version -------------------------------------------------

@pytest.mark.parametrize("shown, version", [
    ("3.0.1-0-g1a4e3ad6-2026-11-26T10-51-36Z", "3.0.1"),
    ("3.0.0-0-g0a1b2c3d-2026-11-24T08-00-00Z", "3.0.0"),
    ("4.2.0-0-gdeadbeef-2030-01-01T00-00-00Z", "4.2.0")])
def test_only_the_release_version_is_kept(app, server, shown, version):
    answer_versions(server, shown)
    assert app.app_version() == version
    assert [r.url for r in server.sent] == [f"{URL}/.instance"]
    assert "Authorization" not in server.sent[0].headers


@pytest.mark.parametrize("shown", [
    "3.0.1-1-g1a4e3ad6-2026-11-26T10-51-36Z",  # off-tag build: N >= 1
    "3.0.1-1a4e3ad6-2026-11-26T10-51-36Z",     # no -g: built without git
    "3.0.1-unknown-2026-11-26T10-51-36Z",
    "3.0.1",                                    # there is none on the wire
    "dev"])
def test_a_build_that_isnt_a_release_is_refused(app, server, shown):
    answer_versions(server, shown)
    says = f"^silverbullet: SilverBullet {re.escape(' '.join(shown.split()))} isn't a release, so its backups " \
           "couldn't be matched to a version - install a release$"
    with pytest.raises(SilverbulletError, match=says) as exc:
        app.app_version()
    assert exc.value.refusal is True


@pytest.mark.parametrize("body", [
    {"instance": INSTANCE, "version": "0.0.0"},  # no version.json
    {"instance": INSTANCE, "version": ""},
    {"instance": INSTANCE}])
def test_a_version_that_isnt_given_is_refused(app, server, body):
    server.routes["/.instance"] = (200, json.dumps(body), {"Content-Type": "application/json"})
    with pytest.raises(SilverbulletError, match="^silverbullet: this SilverBullet doesn't give its version - update "
                                                "it to 3.0.0 or newer$") as exc:
        app.app_version()
    assert exc.value.refusal is True


@pytest.mark.parametrize("shown, says", [
    ("2.9.0-0-gabcdef01-2026-10-01T00-00-00Z", "SilverBullet 2.9.0 is too old - update it to 3.0.0 or newer"),
    ("1.0.0-0-gabcdef01-2025-01-01T00-00-00Z", "SilverBullet 1.0.0 is too old - update it to 3.0.0 or newer")])
def test_a_version_before_the_minimum_is_told_to_update(app, server, shown, says):
    answer_versions(server, shown)
    with pytest.raises(SilverbulletError, match=says) as exc:
        app.app_version()
    assert exc.value.refusal is True


@pytest.mark.parametrize("answer", [
    (404, "404 page not found"),
    (200, "<html><body>a space's page</body></html>"),
    (200, "not json"),
    (200, "[]")])
def test_something_else_at_the_url_is_reported(app, server, answer):
    server.routes["/.instance"] = answer
    with pytest.raises(SilverbulletError, match="^silverbullet: the URL doesn't look like SilverBullet's - check it$"):
        app.app_version()


# --- Test connection --------------------------------------------------------

def test_connection_checks_the_version_the_folder_and_every_space(app, server):
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"
    assert [r.url for r in server.sent] == [f"{URL}/.instance", f"{URL}/.ping", f"{URL}/work/.ping"]
    assert all("Authorization" not in r.headers for r in server.sent)


def test_the_data_folder_must_be_set_and_hold_spaces_json(server, data):
    with pytest.raises(SilverbulletError, match="set the data folder - SilverBullet's /data folder"):
        SilverbulletApp(URL).test_connection()
    with pytest.raises(SilverbulletError, match="doesn't exist in this container"):
        SilverbulletApp(URL, data_dir=str(data / "missing")).test_connection()
    with pytest.raises(SilverbulletError, match="has no spaces.json yet - start SilverBullet once to set it up") as exc:
        SilverbulletApp(URL, data_dir=str(data / "search")).test_connection()
    assert exc.value.refusal is True


def test_a_linked_spaces_json_is_refused(app, server, data, tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text((data / SPACES).read_text())
    os.remove(data / SPACES)
    (data / SPACES).symlink_to(real)
    with pytest.raises(SilverbulletError, match=r"spaces\.json in .* is a link, which Backuparr doesn't follow") as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_spaces_json_that_isnt_valid_is_reported(app, server, data):
    (data / SPACES).write_text("{not json")
    with pytest.raises(SilverbulletError, match=r"spaces\.json in .* isn't valid JSON"):
        app.test_connection()


@pytest.mark.parametrize("folder, says", [
    ("/mnt/external/notes", r'space "Notes"\'s folder /mnt/external/notes is outside the data folder'),
    ("../outside", r'space "Notes"\'s folder \.\./outside isn\'t a safe path inside'),
    ("spaces/nowhere", r'space "Notes"\'s folder spaces/nowhere is missing from')])
def test_a_space_folder_outside_or_missing_refuses_naming_the_space(app, server, data, folder, says):
    write_spaces(data, {"notes": {"name": "Notes", "folder": folder, "binding": {"prefix": "/notes"}}})
    with pytest.raises(SilverbulletError, match=says) as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_space_folder_reached_through_a_link_outside_is_refused(app, server, data, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text("not SilverBullet's")
    (data / "spaces/linked").symlink_to(outside)
    write_spaces(data, {"linked": {"name": "Linked", "binding": {"prefix": "/linked"}}})
    with pytest.raises(SilverbulletError, match=r'space "Linked"\'s folder spaces/linked is a link that leads '
                                                r'outside the data folder') as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_link_inside_the_data_folder_is_accepted(app, server, data):
    """Only a link that leads out is refused."""
    (data / "spaces/linked").symlink_to(data / "spaces/root")
    write_spaces(data, {"linked": {"name": "Linked", "binding": {"prefix": "/linked"}}})
    server.routes["/linked/.ping"] = (200, "OK", {"X-Space-Path": f"{REMOTE}/spaces/linked"})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"


def test_an_empty_space_folder_is_refused(app, server, data):
    (data / "spaces/empty").mkdir()
    write_spaces(data, {"empty": {"name": "Empty", "binding": {"prefix": "/empty"}}})
    with pytest.raises(SilverbulletError, match=r'space "Empty"\'s folder spaces/empty is empty') as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_space_without_a_name_is_named_by_its_id(app, server, data):
    write_spaces(data, {"notes-id": {"folder": "../outside", "binding": {"prefix": "/notes"}}})
    with pytest.raises(SilverbulletError, match=r'space "notes-id"\'s folder \.\./outside'):
        app.test_connection()


def test_a_host_bound_space_id_that_escapes_the_data_folder_is_refused(app, server, data, tmp_path):
    """The id becomes spaces/<id>: a traversal in it must not reach a real
    folder outside, even with no ping to follow (a host-bound space)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text("outside SilverBullet's data folder")
    write_spaces(data, {"../../outside": {"binding": {"host": "notes.example.com"}}})
    says = "space \"../../outside\"'s id can't be a folder name"
    with pytest.raises(SilverbulletError, match=re.escape(says)) as exc:
        app.test_connection()
    assert exc.value.refusal is True


@pytest.mark.parametrize("space_id", ["/outside", "a/../../b"])
def test_a_space_id_with_unsafe_parts_is_refused(app, server, data, space_id):
    write_spaces(data, {space_id: {"binding": {"host": "notes.example.com"}}})
    says = f"space \"{space_id}\"'s id can't be a folder name"
    with pytest.raises(SilverbulletError, match=re.escape(says)) as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_relative_folder_inside_the_data_folder_passes(app, server, data):
    (data / "notes").mkdir()
    (data / "notes/page.md").write_text("# Page\n")
    write_spaces(data, {
        "root": {"name": "Root", "binding": {"prefix": ""}, "access": "read"},
        "work": {"name": "Work", "folder": "notes", "binding": {"prefix": "/work"}, "access": "write"},
    })
    server.routes["/work/.ping"] = (200, "OK", {"X-Space-Path": f"{REMOTE}/notes"})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"


def test_host_bound_spaces_have_no_ping(app, server, data):
    (data / "spaces/blog").mkdir()
    (data / "spaces/blog/post.md").write_text("# Post\n")
    spaces = json.loads((data / SPACES).read_text())
    spaces["blog"] = {"name": "Blog", "binding": {"host": "notes.example.com", "prefix": "/blog"}}
    write_spaces(data, spaces)
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"
    assert all(r.path_url != "/blog/.ping" for r in server.sent)


# --- the right folder --------------------------------------------------------

def test_a_ping_that_names_another_folder_refuses_naming_the_space(app, server):
    server.routes["/work/.ping"] = (200, "OK", {"X-Space-Path": "/data/spaces/other"})
    says = (r'SilverBullet reports /data/spaces/other for space "Work" at /work/\.ping, which isn\'t where '
            "spaces.json puts it \\(spaces/work\\)")
    with pytest.raises(SilverbulletError, match=says) as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_ping_without_the_folder_header_says_released_builds_report_it(app, server):
    server.routes["/work/.ping"] = (200, "OK", {"Cache-Control": "no-cache", "X-Server-Version": STAMP})
    says = (r'space "Work" at /work/\.ping \(no X-Space-Path header\) - released 3\.0\.x reports it')
    with pytest.raises(SilverbulletError, match=says) as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_prefix_with_no_space_refuses_naming_the_space(app, server):
    server.routes["/work/.ping"] = (404, "404 page not found")
    with pytest.raises(SilverbulletError, match=r'has no space at /work/\.ping \(HTTP 404\) for space "Work"') as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_the_root_space_pings_the_root_path(app, server):
    server.routes["/.ping"] = (404, "404 page not found")
    with pytest.raises(SilverbulletError, match=r'has no space at /\.ping \(HTTP 404\) for space "Root"') as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_ping_error_refuses_naming_the_space(app, server):
    server.routes["/work/.ping"] = (502, "Bad Gateway")
    with pytest.raises(SilverbulletError, match=r'answered HTTP 502 for space "Work" at /work/\.ping') as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_a_ping_may_report_the_folder_by_its_local_path(app, server, data):
    server.routes["/work/.ping"] = (200, "OK", {"X-Space-Path": str(data / "spaces/work")})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"


def test_a_ping_may_report_the_spaces_client_identity_path(app, server, data):
    spaces = json.loads((data / SPACES).read_text())
    spaces["work"]["clientIdentityPath"] = "/data/older-path"
    write_spaces(data, spaces)
    server.routes["/work/.ping"] = (200, "OK", {"X-Space-Path": "/data/older-path"})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"


def test_a_data_root_space_ping_matches_its_client_identity_path(app, server, data):
    write_spaces(data, {"all": {"name": "All", "folder": ".", "binding": {"prefix": "/all"},
                               "clientIdentityPath": "/data"}})
    server.routes["/all/.ping"] = (200, "OK", {"X-Space-Path": "/data"})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"


def test_a_data_root_space_ping_matches_its_local_path(app, server, data):
    write_spaces(data, {"all": {"name": "All", "folder": ".", "binding": {"prefix": "/all"}}})
    server.routes["/all/.ping"] = (200, "OK", {"X-Space-Path": str(data)})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"


def test_a_data_root_space_ping_must_match_its_identity_or_path(app, server, data):
    write_spaces(data, {"all": {"name": "All", "folder": ".", "binding": {"prefix": "/all"},
                               "clientIdentityPath": "/data"}})
    server.routes["/all/.ping"] = (200, "OK", {"X-Space-Path": "/somewhere/else"})
    with pytest.raises(SilverbulletError, match=r'reports /somewhere/else for space "All" at /all/\.ping') as exc:
        app.test_connection()
    assert exc.value.refusal is True


def test_header_names_are_case_insensitive(app, server):
    server.routes["/work/.ping"] = (200, "OK", {"x-space-path": f"{REMOTE}/spaces/work"})
    assert app.test_connection() == "silverbullet 3.0.1 reachable, data folder OK"
