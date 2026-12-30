"""apps/silverbullet.py (#383): a SilverBullet 3.0.1 data folder as it lays
it out, its spaces.json, and /.instance and /.ping as 3.0.1 answers them."""
import io
import json
import os
import re
import stat
import zipfile

import pytest
import requests

from apps.silverbullet import MANIFEST, SPACES, SilverbulletApp, SilverbulletError, check_backup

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
