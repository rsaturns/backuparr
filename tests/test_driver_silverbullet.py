"""apps/silverbullet.py (#383): a SilverBullet 3.0.1 data folder as it lays
it out, its spaces.json, and /.instance and /.ping as 3.0.1 answers them."""
import io
import json
import os
import re
import stat
import subprocess
import zipfile

import pytest
import requests

from apps import mounted
from apps.silverbullet import MANIFEST, SPACES, SilverbulletApp, SilverbulletError, check_backup
from backups import restore_actions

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
    for sub in ("spaces/root/search", "spaces/work/.git/objects/ab", "search", ".chrome-data/profile",
                "git-keys", "lua-cache"):
        (root / sub).mkdir(parents=True)
    (root / "spaces/root/index.md").write_text("# Root\n")
    (root / "spaces/root/search/note.md").write_text("# A note in a search/ folder\n")
    (root / "spaces/work/start.md").write_text("# Work\n")
    (root / "spaces/work/start.md.tmp").write_text("a nested tmp file\n")
    (root / "spaces/work/.git/objects/ab/cdef").write_bytes(b"git object")
    (root / "spaces/work/.git/objects/ab/cdef").chmod(0o444)
    (root / SPACES).write_text(json.dumps({
        "root": {"name": "Root", "binding": {"prefix": ""}, "access": "read"},
        "work": {"name": "Work", "binding": {"prefix": "/work"}, "access": "write"},
    }))
    (root / SPACES).chmod(0o600)
    (root / "spaces.json.tmp").write_text("transient")
    (root / "users.json").write_text(json.dumps({"alice": {"password": "hash"}}))
    (root / "server.json").write_text("{}")
    (root / "authentication.json").write_text("{}")
    (root / ".silverbullet.browser-sessions.json").write_text("{}")
    (root / "git-keys/id_ed25519").write_text("PRIVATE KEY\n")
    (root / "lua-cache/compiled.lua").write_text("return 1\n")
    (root / "update-check.json").write_text("{}")
    (root / "update-check.json.tmp").write_text("transient")
    (root / "search/index.db").write_bytes(b"index")
    (root / ".chrome-data/profile/Preferences").write_text("{}")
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


def stop(server):
    """A proxy in front of a stopped SilverBullet."""
    server.routes["/.instance"] = (502, "Bad Gateway")


def contents(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def make_backup(path, members=None):
    """A minimal SilverBullet backup zip; members overrides or removes the
    defaults (a None value removes a name)."""
    entries = {
        MANIFEST: json.dumps({"silverbullet_version": "3.0.1"}).encode(),
        SPACES: b'{"root": {"name": "Root", "binding": {"prefix": ""}}}',
        "users.json": b"{}",
    }
    for name, data in (members or {}).items():
        if data is None:
            entries.pop(name, None)
        else:
            entries[name] = data
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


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


# --- backup -----------------------------------------------------------------

def test_a_backup_holds_the_whole_data_folder_less_only_the_exclusions(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    assert path == str(tmp_path / "work" / "silverbullet.zip")
    found = contents(path)
    assert sorted(found) == sorted([
        MANIFEST, SPACES, "authentication.json", ".silverbullet.browser-sessions.json",
        "git-keys/id_ed25519", "lua-cache/compiled.lua", "server.json", "users.json",
        "spaces/root/index.md", "spaces/root/search/note.md", "spaces/work/start.md",
        "spaces/work/start.md.tmp", "spaces/work/.git/objects/ab/cdef"])
    for gone in ("search/index.db", ".chrome-data/profile/Preferences", "update-check.json",
                 "update-check.json.tmp", "spaces.json.tmp"):
        assert gone not in found
    assert found["spaces/root/search/note.md"] == b"# A note in a search/ folder\n"
    assert found["spaces/work/start.md.tmp"] == b"a nested tmp file\n"
    assert found["spaces/work/.git/objects/ab/cdef"] == b"git object"
    assert json.loads(found[MANIFEST]) == {"silverbullet_version": "3.0.1"}
    assert os.listdir(tmp_path / "work") == ["silverbullet.zip"]
    with zipfile.ZipFile(path) as archive:
        assert stat.S_IMODE(archive.getinfo(SPACES).external_attr >> 16) == 0o600


@pytest.mark.parametrize("folder, says", [
    ("/mnt/external/notes", 'space "Notes"\'s folder /mnt/external/notes is outside the data folder'),
    ("../outside", 'space "Notes"\'s folder ../outside isn\'t a safe path inside'),
    ("spaces/nowhere", 'space "Notes"\'s folder spaces/nowhere is missing from')])
def test_backup_refuses_an_offending_space_naming_it(app, server, data, tmp_path, folder, says):
    write_spaces(data, {"notes": {"name": "Notes", "folder": folder, "binding": {"prefix": "/notes"}}})
    with pytest.raises(SilverbulletError, match=re.escape(says)) as exc:
        app.backup(str(tmp_path / "work"))
    assert exc.value.refusal is True
    assert not (tmp_path / "work" / "silverbullet.zip").exists()
    assert app._made_version is None


@pytest.mark.parametrize("stamp, version", [
    (STAMP, "3.0.1"),
    ("3.2.0-0-gabcdef12-2026-12-01T00-00-00Z", "3.2.0")])
def test_the_record_gets_the_version_the_backup_was_made_from(app, server, data, tmp_path, stamp, version):
    answer_versions(server, stamp)
    app.backup(str(tmp_path / "work"))
    assert app._made_version == version
    answer_versions(server, "4.9.0-0-gdeadbeef-2030-01-01T00-00-00Z")
    assert app.app_version() == version
    assert json.loads(contents(tmp_path / "work" / "silverbullet.zip")[MANIFEST]) == {
        "silverbullet_version": version}
    assert [r.url for r in server.sent] == [f"{URL}/.instance"]


# --- the archive check ------------------------------------------------------

def test_a_sound_backup_passes_the_check(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    assert check_backup(path) == {"silverbullet_version": "3.0.1"}


@pytest.mark.parametrize("members, says", [
    ({SPACES: None}, "spaces.json is missing from it"),
    ({MANIFEST: None}, "backuparr-silverbullet.json is missing from it"),
    ({MANIFEST: b"{"}, "backuparr-silverbullet.json in it isn't valid JSON"),
    ({MANIFEST: b"{}"}, "backuparr-silverbullet.json in it doesn't say SilverBullet's version"),
    ({MANIFEST: b'{"silverbullet_version": 3}'}, "doesn't say SilverBullet's version"),
    ({"../x": b"x"}, "../x in it isn't a file Backuparr backs up"),
    ({"/etc/passwd": b"x"}, "/etc/passwd in it isn't a file Backuparr backs up"),
    ({"search/index.db": b"x"}, "search/index.db in it isn't a file Backuparr backs up"),
    ({"spaces.json.tmp": b"x"}, "spaces.json.tmp in it isn't a file Backuparr backs up"),
    ({"spaces/work/a\\b.md": b"x"}, "spaces/work/a\\b.md in it isn't a file Backuparr backs up")])
def test_the_archive_check_says_whats_wrong(tmp_path, members, says):
    path = make_backup(tmp_path / "b.zip", members)
    with pytest.raises(SilverbulletError, match=re.escape(says)):
        check_backup(path)


def test_the_archive_check_refuses_what_isnt_a_sound_zip(tmp_path):
    not_zip = tmp_path / "x.zip"
    not_zip.write_bytes(b"not a zip")
    with pytest.raises(SilverbulletError, match=r"^silverbullet: it can't be opened \(BadZipFile\)$"):
        check_backup(not_zip)
    whole = make_backup(tmp_path / "whole.zip")
    cut = tmp_path / "cut.zip"
    cut.write_bytes(whole.read_bytes()[:-30])
    with pytest.raises(SilverbulletError, match=r"^silverbullet: it can't be opened \(BadZipFile\)$"):
        check_backup(cut)
    twice = make_backup(tmp_path / "twice.zip")
    with pytest.warns(UserWarning, match="Duplicate name"), zipfile.ZipFile(twice, "a") as archive:
        archive.writestr("users.json", "other")
    with pytest.raises(SilverbulletError, match=r"users\.json in it isn't a file Backuparr backs up"):
        check_backup(twice)


# --- restore ----------------------------------------------------------------

def target_folder(tmp_path, name="target"):
    target = tmp_path / name
    target.mkdir()
    return target


def test_check_restore_target_checks_the_running_server_and_its_folder(app, server):
    app.check_restore_target()
    assert [r.url for r in server.sent] == [f"{URL}/.instance", f"{URL}/.ping", f"{URL}/work/.ping"]
    server.routes["/work/.ping"] = (200, "OK", {"X-Space-Path": "/data/spaces/other"})
    with pytest.raises(SilverbulletError, match=r'space "Work"'):
        app.check_restore_target()


def test_a_running_silverbullet_refuses_a_restore_before_anything_is_written(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    target = target_folder(tmp_path)
    before = sorted(str(p.relative_to(data)) for p in data.rglob("*"))
    with pytest.raises(SilverbulletError, match="^silverbullet: stop SilverBullet before restoring - it's still "
                                                "answering at its URL$") as exc:
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert exc.value.refusal is True
    assert list(target.iterdir()) == [] and sorted(str(p.relative_to(data)) for p in data.rglob("*")) == before


def test_a_restore_that_cant_tell_silverbullet_is_stopped_is_refused(app, server, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    target = target_folder(tmp_path)
    server.routes["/.instance"] = requests.ReadTimeout("slow")
    with pytest.raises(SilverbulletError, match=r"^silverbullet: SilverBullet gave no clear answer in 3 tries, so "
                                                r"Backuparr can't tell it's stopped: stop it, then restore again$") as exc:
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert exc.value.refusal is True
    assert list(target.iterdir()) == []


def test_a_live_link_on_a_members_path_refuses_a_restore(app, server, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    (target / "spaces/root").mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("outside SilverBullet's folder")
    (target / "spaces/root/index.md").symlink_to(outside)
    with pytest.raises(SilverbulletError, match=r"spaces/root/index\.md in .* is a link - Backuparr won't write "
                                                "through it$"):
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert outside.read_text() == "outside SilverBullet's folder"
    assert sorted(p.name for p in target.rglob("*") if p.is_file() or p.is_symlink()) == ["index.md"]


def test_a_folder_in_the_way_of_a_member_refuses_a_restore(app, server, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    (target / "spaces/root/index.md").mkdir(parents=True)
    with pytest.raises(SilverbulletError, match=r"spaces/root/index\.md in .* isn't a file - Backuparr won't write "
                                                "over it$"):
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert (target / "spaces/root/index.md").is_dir()
    assert not (target / "spaces/work").exists() and not (target / "users.json").exists()


def test_a_read_only_file_in_the_way_refuses_a_restore(app, server, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes every file")
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    (target / "spaces/root").mkdir(parents=True)
    existing = target / "spaces/root/index.md"
    existing.write_text("not writable")
    existing.chmod(0o444)
    try:
        with pytest.raises(SilverbulletError, match=r"spaces/root/index\.md is read-only - make it writable, then "
                                                    "restore again$"):
            SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
        assert existing.read_text() == "not writable"
    finally:
        existing.chmod(0o644)


def test_a_read_only_mount_refuses_a_restore(app, server, tmp_path, monkeypatch):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    monkeypatch.setattr(mounted.os, "access", lambda path, mode: not mode & os.W_OK)
    with pytest.raises(SilverbulletError, match=r"Backuparr can't write .* - mount the data folder read-write to "
                                                "restore, and run SilverBullet as Backuparr's user$"):
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("folder, says", [
    ("/mnt/external/notes", 'space "Notes"\'s folder /mnt/external/notes is outside the data folder'),
    ("../escape", 'space "Notes"\'s folder ../escape isn\'t a safe path inside')])
def test_a_restore_refuses_a_space_outside_the_target_before_writing(server, tmp_path, folder, says):
    stop(server)
    spaces = {"notes": {"name": "Notes", "folder": folder, "binding": {"prefix": "/notes"}}}
    path = make_backup(tmp_path / "b.zip", {SPACES: json.dumps(spaces).encode()})
    target = target_folder(tmp_path)
    with pytest.raises(SilverbulletError, match=re.escape(says)) as exc:
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert exc.value.refusal is True
    assert list(target.iterdir()) == []


def test_a_file_that_isnt_a_sound_backup_refuses_a_restore(server, tmp_path):
    target = target_folder(tmp_path)
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(SilverbulletError, match=r"^silverbullet: this backup can't be restored: it can't be opened "
                                                r"\(BadZipFile\)$"):
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(bad)
    missing = make_backup(tmp_path / "missing.zip", {SPACES: None})
    with pytest.raises(SilverbulletError, match=r"^silverbullet: this backup can't be restored: spaces\.json is "
                                                r"missing from it$"):
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(missing)
    assert list(target.iterdir()) == []


def test_a_backup_goes_back_where_it_came_from(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    restored = SilverbulletApp(URL, data_dir=str(target))
    found = contents(path)
    want = {name: body for name, body in found.items() if name != MANIFEST}
    assert restored.restore_from_file(path) == {"files_restored": len(want)}
    got = {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert got == want
    assert (target / SPACES).read_text() == (data / SPACES).read_text()


def test_a_restore_replaces_each_spaces_git_wholesale(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    work, root_dir = target / "spaces/work", target / "spaces/root"
    for folder in (work / ".git/objects/zz", root_dir / ".git"):
        folder.mkdir(parents=True)
    (work / ".git/old-marker").write_text("from a commit the backup doesn't have\n")
    (work / ".git/objects/zz/old").write_text("old object")
    (work / "live-only.md").write_text("not in the backup\n")
    (root_dir / ".git/HEAD").write_text("ref: refs/heads/main\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert not (work / ".git/old-marker").exists()
    assert not (work / ".git/objects/zz").exists()
    assert not (root_dir / ".git").exists()
    obj = work / ".git/objects/ab/cdef"
    assert obj.read_bytes() == b"git object"
    assert stat.S_IMODE(obj.stat().st_mode) & 0o200
    assert (work / "live-only.md").read_text() == "not in the backup\n"


def source_without_git(tmp_path):
    """A small SilverBullet data folder whose notes have no .git."""
    source = tmp_path / "source"
    (source / "spaces/work").mkdir(parents=True)
    (source / SPACES).write_text(json.dumps({"work": {"name": "Work", "binding": {"prefix": "/work"}}}))
    (source / "users.json").write_text("{}")
    (source / "spaces/work/start.md").write_text("# Work\n")
    return source


def test_a_restore_removes_a_git_holding_a_linked_directory(app, server, tmp_path):
    source = source_without_git(tmp_path)
    path = SilverbulletApp(URL, data_dir=str(source)).backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "key.bin").write_bytes(b"foreign git data")
    work = target / "spaces/work"
    (work / ".git/objects/ab").mkdir(parents=True)
    (work / ".git/old-file").write_text("old")
    (work / ".git/objects/ab/old").write_bytes(b"old object")
    (work / ".git/linked").symlink_to(outside)
    (work / "note.md").write_text("live note\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert not os.path.lexists(work / ".git")
    assert (outside / "key.bin").read_bytes() == b"foreign git data"
    assert (work / "note.md").read_text() == "live note\n"


def test_a_restore_removes_a_git_file(app, server, tmp_path):
    source = source_without_git(tmp_path)
    path = SilverbulletApp(URL, data_dir=str(source)).backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere" / "repo.git"
    outside.mkdir(parents=True)
    (outside / "HEAD").write_text("ref: refs/heads/main\n")
    work = target / "spaces/work"
    work.mkdir(parents=True)
    (work / ".git").write_text(f"gitdir: {outside}\n")
    (work / "note.md").write_text("live note\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert not os.path.lexists(work / ".git")
    assert (outside / "HEAD").read_text() == "ref: refs/heads/main\n"
    assert (work / "note.md").read_text() == "live note\n"


def test_a_restore_removes_a_linked_git_without_touching_its_target(app, server, tmp_path):
    source = source_without_git(tmp_path)
    path = SilverbulletApp(URL, data_dir=str(source)).backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "config").write_text("foreign gitdir\n")
    work = target / "spaces/work"
    work.mkdir(parents=True)
    (work / ".git").symlink_to(outside)
    (work / "note.md").write_text("live note\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert not os.path.lexists(work / ".git")
    assert (outside / "config").read_text() == "foreign gitdir\n"
    assert (work / "note.md").read_text() == "live note\n"


def test_a_restore_replaces_a_git_holding_a_linked_directory(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "store.db").write_text("foreign\n")
    work = target / "spaces/work"
    (work / ".git/objects/zz").mkdir(parents=True)
    (work / ".git/foreign").symlink_to(outside)
    (work / ".git/objects/zz/old").write_text("old object")
    (work / "note.md").write_text("live note\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert not os.path.lexists(work / ".git/foreign")
    assert not (work / ".git/objects/zz").exists()
    obj = work / ".git/objects/ab/cdef"
    assert obj.read_bytes() == b"git object"
    assert stat.S_IMODE(obj.stat().st_mode) & 0o200
    assert (outside / "store.db").read_text() == "foreign\n"
    assert (work / "note.md").read_text() == "live note\n"
    assert not (target / "spaces/root/.git").exists()


def test_a_restore_replaces_a_linked_git_root_with_the_archives_git(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere"
    (outside / "objects/ab/cdef").mkdir(parents=True)
    (outside / "objects/ab/cdef/keep.txt").write_text("foreign\n")
    work = target / "spaces/work"
    work.mkdir(parents=True)
    (work / ".git").symlink_to(outside)
    (work / "note.md").write_text("live note\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert (work / ".git").is_dir() and not (work / ".git").is_symlink()
    obj = work / ".git/objects/ab/cdef"
    assert obj.is_file() and obj.read_bytes() == b"git object"
    assert stat.S_IMODE(obj.stat().st_mode) & 0o200
    assert sorted(str(p.relative_to(outside)) for p in outside.rglob("*")) == [
        "objects", "objects/ab", "objects/ab/cdef", "objects/ab/cdef/keep.txt"]
    assert (work / "note.md").read_text() == "live note\n"


def test_a_linked_objects_inside_a_live_git_still_refuses_a_restore(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "foreign.bin").write_text("foreign\n")
    work = target / "spaces/work"
    (work / ".git").mkdir(parents=True)
    (work / ".git/objects").symlink_to(outside)
    (work / "note.md").write_text("live note\n")
    sent = len(server.sent)
    says = (r"spaces/work/\.git/objects in .* is a link - Backuparr won't write through it$")
    with pytest.raises(SilverbulletError, match=says):
        SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert len(server.sent) == sent
    assert sorted(p.name for p in outside.iterdir()) == ["foreign.bin"]
    assert not (target / "users.json").exists() and not (work / "start.md").exists()
    assert (work / "note.md").read_text() == "live note\n"


def test_a_restore_replaces_a_git_file_with_the_archives_git(app, server, data, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    outside = tmp_path / "elsewhere" / "repo.git"
    outside.mkdir(parents=True)
    (outside / "HEAD").write_text("ref: refs/heads/main\n")
    work = target / "spaces/work"
    work.mkdir(parents=True)
    (work / ".git").write_text(f"gitdir: {outside}\n")
    (work / "note.md").write_text("live note\n")
    SilverbulletApp(URL, data_dir=str(target)).restore_from_file(path)
    assert (work / ".git").is_dir() and not (work / ".git").is_symlink()
    obj = work / ".git/objects/ab/cdef"
    assert obj.read_bytes() == b"git object"
    assert stat.S_IMODE(obj.stat().st_mode) & 0o200
    assert sorted(p.name for p in outside.iterdir()) == ["HEAD"]
    assert (outside / "HEAD").read_text() == "ref: refs/heads/main\n"
    assert (work / "note.md").read_text() == "live note\n"


def test_a_backup_goes_back_where_it_came_from_through_restore_actions(app, server, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    stop(server)
    target = target_folder(tmp_path)
    found = contents(path)
    result = restore_actions.restore_app("silverbullet", {"url": URL, "data_dir": str(target)}, str(tmp_path), path)
    assert result["kind"] == "silverbullet" and result["attention"] is False
    assert result["files_restored"] == len(found) - 1
    assert restore_actions.restore_message("silverbullet", result) == (
        "silverbullet restore complete, start SilverBullet again to load it")
    want = {name: body for name, body in found.items() if name != MANIFEST}
    got = {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert got == want


def git(args, cwd, env, data=None, check=True):
    return subprocess.run(
        ["git", "-c", "user.name=Backuparr Tests", "-c", "user.email=backuparr@example.com", *args],
        cwd=cwd, env=env, input=data, capture_output=True, text=True, check=check)


def test_a_mid_commit_backup_passes_git_fsck_after_restore(server, tmp_path):
    """A backup taken between git's object write and its commit: the staged
    index, its loose blob and a stray temporary object in .git/objects."""
    source = tmp_path / "source"
    repo = source / "spaces/notes"
    repo.mkdir(parents=True)
    (source / SPACES).write_text(json.dumps({"notes": {"name": "Notes", "binding": {"prefix": "/notes"}}}))
    (source / "users.json").write_text("{}")
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
    git(["init", "-q"], repo, env)
    (repo / "page.md").write_text("# first\n")
    git(["add", "page.md"], repo, env)
    git(["commit", "-q", "-m", "first"], repo, env)
    blob = git(["hash-object", "-w", "--stdin"], repo, env, data="# staged second change\n").stdout.strip()
    git(["update-index", "--add", "--cacheinfo", "100644", blob, "second.md"], repo, env)
    (repo / ".git/objects/tmp_obj_4f2a1c").write_text("mid-write leftover")
    assert git(["diff", "--cached", "--name-only"], repo, env).stdout.strip() == "second.md"
    path = SilverbulletApp(URL, data_dir=str(source)).backup(str(tmp_path / "work"))
    stop(server)
    restored = target_folder(tmp_path, "restored")
    SilverbulletApp(URL, data_dir=str(restored)).restore_from_file(path)
    restored_repo = restored / "spaces/notes"
    assert (restored_repo / ".git/objects/tmp_obj_4f2a1c").exists()
    fsck = subprocess.run(["git", "fsck"], cwd=restored_repo, env=env, capture_output=True, text=True)
    assert fsck.returncode == 0, fsck.stdout + fsck.stderr
    assert git(["diff", "--cached", "--name-only"], restored_repo, env).stdout.strip() == "second.md"
