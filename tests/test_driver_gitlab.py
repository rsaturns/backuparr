"""GitLab (#269): the driver against a fake GitLab API and a backups folder
laid out as a real one (tests/gitlab_backup.py)."""
import io
import json
import logging
import os
import time
import zipfile

import pytest
import requests
from compression import zstd
from gitlab_backup import (CONFIG_NAME, INFO_15, TASK_TARS, archive_bytes, backup_id, backuparr_zip, config_bytes,
                           info_text, write_archive, write_config, zstd_cli)

from apps import gitlab
from apps.gitlab import MANIFEST, GitLabApp, GitLabError
from backups import archive_check, backup, manifest_backfill
from core.config_store import always_encrypted, app_meta, restore_supported

OLD = time.time() - 3600
TOKEN = "glpat-backuparr-token"


def age(path, seconds_ago):
    when = time.time() - seconds_ago
    os.utime(path, (when, when))


@pytest.fixture
def folder(tmp_path):
    """GitLab's backups folder after a cron run: an archive and, in config/,
    a configuration backup, both an hour old."""
    root = tmp_path / "backups"
    root.mkdir()
    age(write_archive(root), 3600)
    age(write_config(root / "config"), 3600)
    return root


@pytest.fixture
def server(monkeypatch):
    """Answers each "METHOD /path" from `routes` (status, body); records requests."""
    state = type("Server", (), {})()
    state.sent = []
    state.routes = {"GET /api/v4/metadata": (200, {"version": "19.6.3", "revision": "63db1938977", "kas": {},
                                                   "enterprise": False, "plan": "free"})}

    def send(_adapter, request, **kwargs):
        state.sent.append(request.copy())
        status, body = state.routes.get(f"{request.method} {request.path_url.split('?')[0]}", (404, {}))
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        res.raw = io.BytesIO(res._content)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


def make(folder, url="http://gitlab"):
    return GitLabApp(url, TOKEN, data_dir=str(folder))


# --- backup_information.yml and the tars --------------------------------------

def test_both_versions_ymls_are_read():
    assert gitlab.info_version(gitlab.parse_info(info_text())) == "19.6.3"
    assert gitlab.info_version(gitlab.parse_info(INFO_15)) == "15.2.0"
    assert gitlab.info_skipped(gitlab.parse_info(info_text())) == []
    assert gitlab.info_skipped(gitlab.parse_info(INFO_15)) == []


@pytest.mark.parametrize("line, version", [
    (":gitlab_version: 19.6.3-ee", "19.6.3-ee"),
    (":gitlab_version: '19.7.0-rc42-ee'", "19.7.0-rc42-ee"),
    (':gitlab_version: "9.3.0-pre"', "9.3.0-pre"),
    (":gitlab_version: ", None),
    (":gitlab_version: latest", None),
    (":gitlab_version: 19.6.3 && rm -rf /", None),
])
def test_the_version_is_one_gitlab_writes(line, version):
    assert gitlab.info_version(gitlab.parse_info(line)) == version


def test_skipped_names_only_parts_of_gitlabs_data():
    assert gitlab.info_skipped(gitlab.parse_info(":skipped: tar,remote,artifacts, lfs")) == ["artifacts", "lfs"]
    assert gitlab.info_skipped(gitlab.parse_info(":skipped: 'db'")) == ["db"]


def test_a_whole_archive_passes_and_its_yml_comes_back():
    values = gitlab.check_archive(io.BytesIO(archive_bytes()))
    assert values["gitlab_version"] == "19.6.3" and values["backup_id"] == backup_id()


def test_a_tar_cut_at_a_members_edge_is_told_from_a_whole_one():
    """Python's tarfile reads such a tar to its end without complaint."""
    data = archive_bytes()
    end = data.index(b"uploads.tar.gz")  # the start of that member's header
    with pytest.raises(GitLabError, match="is cut short"):
        gitlab.check_archive(io.BytesIO(data[:end]))
    assert not gitlab.ends_whole(io.BytesIO(data[:end]), end)
    assert gitlab.ends_whole(io.BytesIO(data), len(data))


def test_a_tar_cut_inside_a_member_is_damaged():
    data = archive_bytes()
    with pytest.raises(GitLabError, match="GitLab's archive is damaged"):
        gitlab.check_archive(io.BytesIO(data[:data.index(b"# v2 git bundle") + 100]))


def test_a_damaged_gz_in_it_fails():
    broken = bytearray(gzip_bytes(b"x" * 5000))
    broken[20] ^= 0xFF
    with pytest.raises(GitLabError, match="GitLab's archive is damaged"):
        gitlab.check_archive(io.BytesIO(archive_bytes(gz={"uploads.tar.gz": bytes(broken)})))


def gzip_bytes(data):
    import gzip
    return gzip.compress(data)


def test_data_after_the_tars_end_fails():
    with pytest.raises(GitLabError, match="has data after its end"):
        gitlab.check_archive(io.BytesIO(archive_bytes() + b"more"))


@pytest.mark.parametrize("kwargs, fragment", [
    ({"info": False}, "has no backup_information.yml, so it isn't a GitLab backup"),
    ({"info": ":gitlab_version: \n"}, "backup_information.yml in GitLab's archive names no GitLab version"),
    ({"database": False}, r"has no database dump \(db/database.sql.gz\)"),
])
def test_an_archive_gitlab_couldnt_restore_fails(kwargs, fragment):
    with pytest.raises(GitLabError, match=fragment):
        gitlab.check_archive(io.BytesIO(archive_bytes(**kwargs)))


def test_an_archive_without_its_database_passes_when_skip_left_it_out():
    gitlab.check_archive(io.BytesIO(archive_bytes(skipped="db", database=False)))


def test_the_configuration_backup_is_etc_gitlab_only():
    names = gitlab.check_config(io.BytesIO(config_bytes()))
    assert "etc/gitlab/gitlab-secrets.json" in names and "etc/gitlab/gitlab.rb" in names
    for stray in ("/etc/passwd", "/etc/gitlab/../shadow", "etc/gitlabx/a"):
        with pytest.raises(GitLabError, match="which isn't in /etc/gitlab"):
            gitlab.check_config(io.BytesIO(config_bytes(extra=[stray])))


# --- Backuparr's zip (archive_check) ------------------------------------------

@pytest.mark.archive_check
def test_a_sound_zip_passes_the_archive_check(tmp_path):
    archive_check.check("gitlab", backuparr_zip(tmp_path / "g.zip"))
    archive_check.check("gitlab", backuparr_zip(tmp_path / "noconfig.zip", config=False))


@pytest.mark.archive_check
@pytest.mark.parametrize("kwargs, fragment", [
    ({"extra": {"notes.txt": "x"}}, "notes.txt in it isn't a file Backuparr backs up"),
    ({"manifest": {"gitlab_version": "19.6.4"}}, "doesn't record the version GitLab's archive is from"),
    ({"manifest": {"backup": "../x_gitlab_backup.tar"}}, "doesn't name GitLab's archive"),
    ({"manifest": {"config": "gitlab.rb"}}, "names no configuration backup Backuparr makes"),
    ({"config": False, "manifest": {"config": CONFIG_NAME}}, f"{CONFIG_NAME} is missing from it"),
    ({"database": False}, "has no database dump"),
])
def test_a_zip_that_isnt_backuparrs_backup_of_gitlab_fails(tmp_path, kwargs, fragment):
    with pytest.raises(archive_check.ArchiveCheckError, match=fragment):
        archive_check.check("gitlab", backuparr_zip(tmp_path / "g.zip", **kwargs))


@pytest.mark.archive_check
def test_a_damaged_byte_in_gitlabs_archive_fails_the_check(tmp_path):
    path = backuparr_zip(tmp_path / "g.zip")
    data = bytearray(open(path, "rb").read())
    data[data.index(b"# v2 git bundle") + 3] ^= 0xFF  # stored: the zip's checksum catches it
    open(path, "wb").write(data)
    with pytest.raises(archive_check.ArchiveCheckError, match="damaged"):
        archive_check.check("gitlab", path)


# --- the API ------------------------------------------------------------------

def test_test_connection_reports_the_version_and_the_newest_backup(folder, server):
    assert make(folder).test_connection() == \
        f"gitlab 19.6.3 reachable, newest backup {backup_id()} and its configuration"
    sent = server.sent[0]
    assert sent.path_url == "/api/v4/metadata" and sent.headers["PRIVATE-TOKEN"] == TOKEN
    # Then only what the token can do, for the note on more permission than needed.
    assert [r.path_url for r in server.sent[1:]] == ["/api/v4/personal_access_tokens/self", "/api/v4/user"]


def test_enterprise_editions_version_is_kept_whole(folder, server):
    server.routes["GET /api/v4/metadata"] = (200, {"version": "19.6.3-ee", "enterprise": True})
    assert make(folder).installed_version() == "19.6.3-ee"


@pytest.mark.parametrize("status, body, fragment", [
    (401, {"message": "401 Unauthorized"}, "the access token was refused - check it, and that it hasn't expired"),
    (403, {"error": "insufficient_granular_scope", "error_description": "Access denied"}, "give it Metadata: Read"),
    (403, {"error": "insufficient_scope"}, "make one with read_user"),
    (403, {"message": "403 Forbidden - Your password expired. Please access GitLab from a web browser to update your "
           "password."}, "until its user sets a new password - sign in to GitLab as that user once"),
    (403, {"message": "403 Forbidden"}, "GitLab refused the access token - check that its user can sign in"),
    (429, {}, "GitLab is limiting Backuparr's requests"),
])
def test_a_refused_token_says_why_without_gitlabs_text(folder, server, status, body, fragment):
    server.routes["GET /api/v4/metadata"] = (status, body)
    with pytest.raises(GitLabError, match=fragment) as raised:
        make(folder).test_connection()
    assert TOKEN not in str(raised.value) and "Please access" not in str(raised.value)


def test_a_gitlab_older_than_15_2_is_told_to_update(folder, server):
    del server.routes["GET /api/v4/metadata"]
    server.routes["GET /api/v4/version"] = (200, {"version": "15.1.6", "revision": "x"})
    with pytest.raises(GitLabError, match=r"GitLab 15\.1\.6 is too old - update it to 15\.2 or newer"):
        make(folder).test_connection()


@pytest.mark.parametrize("routes", [
    {},
    {"GET /api/v4/metadata": (200, b"<html>not GitLab</html>")},
    {"GET /api/v4/metadata": (200, {"version": "not a version"})},
    {"GET /api/v4/version": (200, {"version": "15.2.0"})},  # /metadata 404 on a GitLab new enough: not GitLab
])
def test_no_gitlab_at_the_url_says_so(folder, server, routes):
    server.routes = routes
    with pytest.raises(GitLabError, match="no GitLab at this URL"):
        make(folder).test_connection()


def test_the_api_path_in_the_url_is_dropped(folder, server):
    make(folder, "http://gitlab/api/v4/").installed_version()
    assert server.sent[0].url == "http://gitlab/api/v4/metadata"


# --- the folder ---------------------------------------------------------------

def test_a_missing_folder_says_what_to_mount(tmp_path, server):
    with pytest.raises(GitLabError, match="mount GitLab's backups folder there"):
        make(tmp_path / "nope").test_connection()


def test_an_empty_folder_says_how_to_make_a_backup(tmp_path, server):
    with pytest.raises(GitLabError, match="no GitLab backup in .* yet - run gitlab-backup create"):
        make(tmp_path).test_connection()


def test_gitlabs_data_folder_mounted_in_its_place_is_named(tmp_path, server):
    (tmp_path / "backups").mkdir()
    with pytest.raises(GitLabError, match="looks like GitLab's data folder - mount its backups folder instead"):
        make(tmp_path).test_connection()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_archive_backuparr_cant_read_says_how_to_share_it(folder, server):
    archive = next(folder.glob("*_gitlab_backup.tar"))
    archive.chmod(0o600)
    os.chmod(archive, 0)
    try:
        with pytest.raises(GitLabError, match="set backup_archive_permissions to 0640 and give the backups folder "
                                              "Backuparr's group"):
            make(folder).test_connection()
    finally:
        os.chmod(archive, 0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_folder_backuparr_cant_list_says_how_to_share_it(folder, server):
    os.chmod(folder, 0o300)
    try:
        with pytest.raises(GitLabError, match="Backuparr can't read .* - set backup_archive_permissions"):
            make(folder).test_connection()
    finally:
        os.chmod(folder, 0o755)


def test_an_archive_changed_in_the_last_5_minutes_is_skipped_for_the_one_before(folder, server, caplog):
    newer = write_archive(folder, "19.6.4")
    age(newer, 60)
    caplog.set_level(logging.INFO, logger="backuparr")
    found = make(folder).newest_backup()
    assert found.name == f"{backup_id()}_gitlab_backup.tar" and gitlab.info_version(found.values) == "19.6.3"
    assert f"skipping {newer.name} - it changed in the last 5 minutes" in caplog.text


def test_an_archive_that_isnt_a_whole_tar_is_skipped_for_the_one_before(folder, server, caplog):
    data = archive_bytes("19.6.4")
    cut = folder / f"{backup_id('19.6.4')}_gitlab_backup.tar"
    cut.write_bytes(data[:len(data) // 2 // 512 * 512])
    age(cut, 600)
    name, *_ = make(folder).newest_backup()
    assert name == f"{backup_id()}_gitlab_backup.tar"
    assert f"skipping {cut.name} - it isn't a whole tar" in caplog.text


def test_only_archives_being_written_fails_until_one_is_done(tmp_path, server):
    age(write_archive(tmp_path), 30)
    with pytest.raises(GitLabError, match="no whole GitLab backup in .* - if GitLab is making one, try again"):
        make(tmp_path).newest_backup()


def test_a_link_is_never_followed(tmp_path, server):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "backups").mkdir()
    target = write_archive(tmp_path / "elsewhere", "19.6.4")
    age(target, 3600)
    (tmp_path / "backups" / target.name).symlink_to(target)
    with pytest.raises(GitLabError, match="no GitLab backup"):
        make(tmp_path / "backups").newest_backup()


def test_an_archive_without_its_yml_is_refused(tmp_path, server):
    age(write_archive(tmp_path, info=False), 3600)
    with pytest.raises(GitLabError, match="has no backup_information.yml naming a version, so it isn't a GitLab backup"):
        make(tmp_path).newest_backup()


def test_a_backup_named_with_backup_takes_its_version_from_the_yml(tmp_path, server):
    """BACKUP= drops the version from the name: the yml has it (Tim, #269)."""
    age(write_archive(tmp_path, name="nightly_gitlab_backup.tar"), 3600)
    found = make(tmp_path).newest_backup()
    assert found.name == "nightly_gitlab_backup.tar" and gitlab.info_version(found.values) == "19.6.3"


# --- backup -------------------------------------------------------------------

def run_backup(app, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    assert os.path.basename(path) == "gitlab.zip" and backup.archive_suffix(path) == ".zip"
    return path


@pytest.mark.archive_check
def test_a_backup_holds_both_tars_unchanged_and_passes_its_check(folder, server, tmp_path):
    app = make(folder)
    path = run_backup(app, tmp_path)
    archive = f"{backup_id()}_gitlab_backup.tar"
    with zipfile.ZipFile(path) as zf:
        assert sorted(zf.namelist()) == sorted([archive, CONFIG_NAME, MANIFEST])
        assert zf.read(archive) == (folder / archive).read_bytes()
        assert zf.getinfo(archive).compress_type == zipfile.ZIP_STORED
        assert zf.read(CONFIG_NAME) == (folder / "config" / CONFIG_NAME).read_bytes()
        assert json.loads(zf.read(MANIFEST)) == {"gitlab_version": "19.6.3", "backup": archive, "config": CONFIG_NAME,
                                                 "skipped": [], "repositories_left_out": []}
    archive_check.check("gitlab", path, own_file=True)
    assert manifest_backfill.read_version("gitlab", path) == "19.6.3"


def test_the_recorded_version_is_the_backups_not_the_installed_one(folder, server, tmp_path, caplog):
    server.routes["GET /api/v4/metadata"] = (200, {"version": "19.6.4"})
    app = make(folder)
    run_backup(app, tmp_path)
    assert app.app_version() == "19.6.3"
    assert f"GitLab is 19.6.4 now, and a restore of {backup_id()}_gitlab_backup.tar needs GitLab 19.6.3" in caplog.text


def test_the_installed_versions_note_shows_in_test_connection(folder, server):
    server.routes["GET /api/v4/metadata"] = (200, {"version": "19.6.3-ee"})
    assert "; GitLab is 19.6.3-ee now, and a restore of" in make(folder).test_connection()


def test_a_backup_warns_what_the_restore_would_lack(tmp_path, server, caplog):
    age(write_archive(tmp_path, skipped="'artifacts,remote'"), 3 * 86400)
    make(tmp_path).backup(str(tmp_path / "work"))
    assert "the newest backup is 3 days old: check GitLab's cron line still runs" in caplog.text
    assert "GitLab's backup left out artifacts (SKIP=)" in caplog.text
    assert "there's no configuration backup in config/, and without gitlab-secrets.json a restore loses 2FA" \
        in caplog.text


def test_a_configuration_backup_without_the_secrets_is_named(folder, server, tmp_path, caplog):
    age(write_config(folder / "config", "gitlab_config_1797099999_2026_12_12.tar", files=("gitlab.rb",)), 600)
    make(folder).backup(str(tmp_path / "work"))
    assert "config/gitlab_config_1797099999_2026_12_12.tar holds no gitlab-secrets.json" in caplog.text


def test_an_old_configuration_backup_is_named(folder, server, tmp_path, caplog):
    age(folder / "config" / CONFIG_NAME, 4 * 86400)
    make(folder).backup(str(tmp_path / "work"))
    assert "the newest configuration backup is 4 days old" in caplog.text


def test_the_newest_whole_configuration_backup_is_taken(folder, server, tmp_path):
    age(write_config(folder / "config", "gitlab_config_1797099999_2026_12_12.tar"), 30)  # being written
    with zipfile.ZipFile(run_backup(make(folder), tmp_path)) as zf:
        assert json.loads(zf.read(MANIFEST))["config"] == CONFIG_NAME


def test_a_backup_fails_when_the_token_stopped_working(folder, server, tmp_path):
    server.routes["GET /api/v4/metadata"] = (401, {"message": "401 Unauthorized"})
    with pytest.raises(GitLabError, match="the access token was refused"):
        make(folder).backup(str(tmp_path / "work"))


def test_an_archive_gitlab_deletes_before_its_copy_fails_the_run(folder, server, tmp_path, monkeypatch):
    app = make(folder)
    chosen = app.newest_backup()
    monkeypatch.setattr(app, "newest_backup", lambda: chosen)
    os.remove(folder / chosen[0])
    with pytest.raises(GitLabError, match="went away while it was being backed up"):
        app.backup(str(tmp_path / "work"))


# --- settings -----------------------------------------------------------------

def test_gitlab_is_always_encrypted_restored_by_hand_and_in_productivity():
    meta = app_meta("gitlab")
    assert always_encrypted("gitlab") and not restore_supported("gitlab")
    assert meta["category"] == "productivity" and meta["pins_certificate"] and meta["key_required"]
    assert [part["title"] for part in meta["manual_restore"]["steps"]] == ["Docker", "Linux package"]
    assert backup.DRIVERS["gitlab"] is GitLabApp


# --- fixes from the first review ----------------------------------------------

@pytest.mark.parametrize("compress", ["none", "zstd"])
def test_gitlabs_other_compressions_pass_the_check(compress):
    """COMPRESS_CMD=tee or zstd keeps the .gz names (lab, 19.6.3: tee)."""
    assert gitlab.info_version(gitlab.check_archive(io.BytesIO(archive_bytes(compress=compress)))) == "19.6.3"


@pytest.mark.archive_check
def test_an_uncompressed_backup_goes_through_backuparrs_zip(tmp_path):
    archive_check.check("gitlab", backuparr_zip(tmp_path / "g.zip", compress="none"))


@pytest.mark.parametrize("damage", ["cut", "byte"])
def test_a_damaged_zstd_part_fails(damage):
    good = zstd_cli(bytes(range(256)) * 400)
    broken = good[:len(good) // 2] if damage == "cut" else good[:20] + bytes([good[20] ^ 0xFF]) + good[21:]
    with pytest.raises(GitLabError, match="GitLab's archive is damaged"):
        gitlab.check_archive(io.BytesIO(archive_bytes(compress="zstd", gz={"lfs.tar.gz": broken})))


def test_a_member_named_values_is_only_a_member():
    data = archive_bytes()
    out = io.BytesIO()
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(data)) as src, tarfile.open(fileobj=out, mode="w",
                                                                    format=tarfile.GNU_FORMAT) as dst:
        for member in src:
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        extra = tarfile.TarInfo("values")
        extra.size = 1
        dst.addfile(extra, io.BytesIO(b"x"))
    assert gitlab.check_archive(io.BytesIO(out.getvalue()))["gitlab_version"] == "19.6.3"


@pytest.mark.parametrize("repositories, note", [
    ({"server_side": "true"}, "left out all repositories (REPOSITORIES_SERVER_SIDE keeps them in Gitaly's own backup "
                              "storage)"),
    ({"paths": "root/marker"}, "left out repositories outside root/marker (REPOSITORIES_PATHS)"),
    ({"skip_paths": "group-b"}, "left out the repositories of group-b (SKIP_REPOSITORIES_PATHS)"),
    ({"storages": "default"}, "left out repositories outside the default storage (REPOSITORIES_STORAGES)"),
])
def test_a_backup_with_some_repositories_says_so(tmp_path, server, caplog, repositories, note):
    """Lab, 19.6.3: REPOSITORIES_PATHS=root/marker is recorded, :skipped: isn't."""
    age(write_archive(tmp_path, info=info_text(**repositories)), 3600)
    assert note in make(tmp_path).test_connection()
    with zipfile.ZipFile(make(tmp_path).backup(str(tmp_path / "work"))) as zf:
        assert json.loads(zf.read(MANIFEST))["repositories_left_out"] == [note.removeprefix("left out ")]
    assert f"GitLab's backup {note}" in caplog.text


def test_server_side_false_and_empty_values_are_no_limit():
    assert gitlab.info_repositories(gitlab.parse_info(info_text())) == []
    assert gitlab.info_repositories(gitlab.parse_info(INFO_15)) == []


@pytest.mark.parametrize("name", ["..\\..\\x_gitlab_backup.tar", "a\nb_gitlab_backup.tar", "my backup_gitlab_backup.tar",
                                  "-x_gitlab_backup.tar"])
def test_an_archive_name_of_other_characters_is_never_taken(tmp_path, server, name):
    age(write_archive(tmp_path, name=name), 3600)
    with pytest.raises(GitLabError, match=r"isn't a name Backuparr takes - name GitLab's backups with letters, digits "
                                          r"and \._\+- only \(BACKUP=\)") as raised:
        make(tmp_path).newest_backup()
    assert "\n" not in str(raised.value) and "run gitlab-backup create" not in str(raised.value)


def test_a_newer_archive_of_other_characters_is_named(folder, server, caplog, tmp_path):
    """Lab, 19.6.3: BACKUP=2026-12-11T02:00:00+00:00 was passed over in
    silence for the older archive."""
    age(write_archive(folder, name="2026-12-11T02:00:00+00:00_gitlab_backup.tar"), 600)
    note = ("2026-12-11T02:00:00+00:00_gitlab_backup.tar is newer, but isn't a name Backuparr takes, so it copies "
            f"{backup_id()}_gitlab_backup.tar: name GitLab's backups with letters, digits and ._+- only (BACKUP=)")
    assert note in make(folder).test_connection()
    run_backup(make(folder), tmp_path)
    assert note in caplog.text


def test_an_older_archive_of_other_characters_is_no_note(folder, server):
    age(write_archive(folder, name="old:one_gitlab_backup.tar"), 7200)
    assert "isn't a name Backuparr takes" not in make(folder).test_connection()


@pytest.mark.archive_check
def test_a_manifest_naming_an_archive_of_other_characters_fails(tmp_path):
    with pytest.raises(archive_check.ArchiveCheckError, match="doesn't name GitLab's archive"):
        archive_check.check("gitlab", backuparr_zip(tmp_path / "g.zip", manifest={"backup": "a\\b_gitlab_backup.tar"}))


def test_a_configuration_backup_member_is_named_escaped():
    with pytest.raises(GitLabError) as raised:
        gitlab.check_config(io.BytesIO(config_bytes(extra=["/etc/x\ny" + "z" * 200])))
    assert "\n" not in str(raised.value) and "..." in str(raised.value)


def test_a_bad_configuration_backup_is_skipped_for_the_one_before(folder, server, tmp_path, caplog):
    age(write_config(folder / "config", "gitlab_config_1797099999_2026_12_12.tar", extra=["/etc/passwd"]), 600)
    with zipfile.ZipFile(run_backup(make(folder), tmp_path)) as zf:
        assert json.loads(zf.read(MANIFEST))["config"] == CONFIG_NAME
    assert ("a newer configuration backup was skipped: config/gitlab_config_1797099999_2026_12_12.tar holds "
            "/etc/passwd, which isn't in /etc/gitlab") in caplog.text


def test_a_configuration_backup_gone_before_its_copy_leaves_it_out(folder, server, tmp_path, monkeypatch, caplog):
    app = make(folder)
    chosen = app.newest_config()
    monkeypatch.setattr(app, "newest_config", lambda: chosen)
    os.remove(folder / "config" / CONFIG_NAME)
    with zipfile.ZipFile(run_backup(app, tmp_path)) as zf:
        assert json.loads(zf.read(MANIFEST))["config"] is None and CONFIG_NAME not in zf.namelist()
    assert "went away while it was being backed up, so this backup has no configuration backup" in caplog.text
    assert "holds no gitlab-secrets.json" not in caplog.text


def test_test_connection_names_a_configuration_backup_without_the_secrets(folder, server):
    age(write_config(folder / "config", "gitlab_config_1797099999_2026_12_12.tar", files=("gitlab.rb",)), 600)
    assert "config/gitlab_config_1797099999_2026_12_12.tar holds no gitlab-secrets.json" in make(folder).test_connection()


@pytest.mark.parametrize("token, user, note", [
    ((200, {"scopes": ["read_user"]}), (200, {"username": "backuparr"}), False),
    ((403, {"error": "insufficient_granular_scope"}), (403, {"error": "insufficient_granular_scope"}), False),
    ((200, {"scopes": ["api"]}), (200, {"username": "backuparr"}), True),
    ((200, {"scopes": ["read_user", "read_api"]}), (200, {}), True),
    ((200, {"scopes": ["read_user"]}), (200, {"is_admin": True}), True),
])
def test_a_token_with_more_permission_than_needed_is_named(folder, server, token, user, note):
    """Lab, 19.6.3: legacy tokens read their scopes and admin flag; a
    Metadata-only token gets 403 for both."""
    server.routes["GET /api/v4/personal_access_tokens/self"] = token
    server.routes["GET /api/v4/user"] = user
    message = make(folder).test_connection()
    assert ("the token works, but has more permission than Backuparr needs: see the docs" in message) == note
    assert message.startswith("gitlab 19.6.3 reachable")


def test_backups_never_ask_what_the_token_can_do(folder, server, tmp_path):
    run_backup(make(folder), tmp_path)
    assert [r.path_url for r in server.sent] == ["/api/v4/metadata"]


# --- fixes from the second review ---------------------------------------------

def _zstd_streamed(data, window_log):
    """zstd's output through a pipe, as GitLab's COMPRESS_CMD makes it: the
    size isn't known, so the frame asks for the whole window (--long=N)."""
    compressor = zstd.ZstdCompressor(options={zstd.CompressionParameter.window_log: window_log,
                                              zstd.CompressionParameter.checksum_flag: 1})
    return compressor.compress(data) + compressor.flush()


def _all_parts(part):
    return {name: part for name in ("db/database.sql.gz", *[f"{task}.tar.gz" for task in TASK_TARS])}


def test_a_zstd_part_needing_a_window_over_128_mib_is_refused_plainly():
    """Round 3: allowing zstd's largest window let an 88 KB `--long=31`
    part hold 2 GiB while it was checked (measured). Lab: `zstd --long=30`
    through a pipe makes such a part."""
    with pytest.raises(GitLabError, match=r"db/database.sql.gz in GitLab's archive needs a zstd window over 128 MiB "
                                          r"\(zstd --long=28 or more\) - use --long=27 or less in GitLab's COMPRESS_CMD"):
        gitlab.check_archive(io.BytesIO(archive_bytes(gz=_all_parts(_zstd_streamed(bytes(range(256)) * 400, 30)))))


def test_a_zstd_part_with_the_largest_window_checked_passes():
    gitlab.check_archive(io.BytesIO(archive_bytes(gz=_all_parts(_zstd_streamed(bytes(range(256)) * 400, 27)))))


def _pzstd(data):
    """pzstd's output: a skippable frame (its index), then zstd frames."""
    return b"\x50\x2a\x4d\x18" + (4).to_bytes(4, "little") + b"\0\0\0\0" + zstd_cli(data)


def test_pzstd_parts_are_checked_as_zstd():
    parts = {"db/database.sql.gz": _pzstd(b"-- dump\n" * 400),
             **{f"{task}.tar.gz": _pzstd(bytes(10240)) for task in TASK_TARS}}
    gitlab.check_archive(io.BytesIO(archive_bytes(gz=parts)))
    parts["lfs.tar.gz"] = parts["lfs.tar.gz"][:-9]
    with pytest.raises(GitLabError, match="GitLab's archive is damaged"):
        gitlab.check_archive(io.BytesIO(archive_bytes(gz=parts)))


def test_a_part_compressed_unlike_the_others_is_damaged():
    """Reviewer's case: a gzip part with a damaged first byte reads as stored."""
    import gzip
    broken = bytearray(gzip.compress(bytes(10240)))
    broken[0] = 0x1E
    with pytest.raises(GitLabError, match=r"is damaged \(uploads.tar.gz isn't compressed like its other parts\)"):
        gitlab.check_archive(io.BytesIO(archive_bytes(gz={"uploads.tar.gz": bytes(broken)})))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_configuration_backup_backuparr_cant_read_is_left_out_with_a_note(folder, server, tmp_path, caplog):
    """Lab, 19.6.3: backup-etc without the cron line's chmod leaves a 0600
    root tar, which failed GitLab's whole backup with the wrong fix."""
    config = folder / "config" / CONFIG_NAME
    os.chmod(config, 0)
    try:
        note = (f"there's no configuration backup Backuparr can use (Backuparr can't read config/{CONFIG_NAME} - the "
                "cron line's chmod 0640 makes it readable (see the docs))")
        assert note in make(folder).test_connection()
        with zipfile.ZipFile(run_backup(make(folder), tmp_path)) as zf:
            assert json.loads(zf.read(MANIFEST))["config"] is None
        assert note in caplog.text and "backup_archive_permissions" not in caplog.text
    finally:
        os.chmod(config, 0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_configuration_folder_backuparr_cant_list_is_left_out_with_a_note(folder, server):
    os.chmod(folder / "config", 0o300)
    try:
        assert ("there's no configuration backup Backuparr can use (Backuparr can't read config/ - give it "
                "Backuparr's group, as the docs' Permissions steps show)") in make(folder).test_connection()
    finally:
        os.chmod(folder / "config", 0o755)


def test_configuration_backups_that_all_fail_say_why(folder, server):
    os.remove(folder / "config" / CONFIG_NAME)
    age(write_config(folder / "config", "gitlab_config_1797099999_2026_12_12.tar", extra=["/etc/passwd"]), 3600)
    age(write_config(folder / "config", "gitlab_config_1797088888_2026_12_11.tar", extra=["/etc/shadow"]), 7200)
    message = make(folder).test_connection()
    assert ("there's no configuration backup Backuparr can use (config/gitlab_config_1797099999_2026_12_12.tar holds "
            "/etc/passwd, which isn't in /etc/gitlab (and 1 more))") in message
    assert "add gitlab-ctl backup-etc to the cron line" not in message


def test_skip_values_are_shown_escaped():
    assert gitlab.info_skipped(gitlab.parse_info(":skipped: db\x1b[31m,lfs")) == ["db\\x1b[31m", "lfs"]


def test_only_ascii_digits_make_a_name_or_a_version():
    assert not gitlab._CONFIG_TAR.fullmatch("gitlab_config_١٧_٢٠٢٦_١٢_١١.tar")
    assert gitlab.info_version(gitlab.parse_info(":gitlab_version: ١٩.6.3")) is None


# --- fixes from the third review ----------------------------------------------

def test_an_archive_whose_end_was_filled_with_zeros_is_refused():
    """Round 3: zeroed from its first repository bundle on, at the same size
    (a file written in place and never finished), it passed as whole."""
    data = archive_bytes()
    cut = data.index(b"# v2 git bundle") // 512 * 512
    zeroed = data[:cut] + bytes(len(data) - cut)
    with pytest.raises(GitLabError, match="isn't whole - zeros fill its end, as in a file that was never finished"):
        gitlab.check_archive(io.BytesIO(zeroed))
    with pytest.raises(GitLabError, match="isn't whole"):
        gitlab.check_config(io.BytesIO(config_bytes()[:1024] + bytes(30 * 512)))


@pytest.mark.parametrize("padding", [0, 512 * 18])
def test_tars_own_end_padding_passes(padding):
    """GNU tar's end: two zero blocks, then zeros to a whole 10 KiB record:
    after the first block, between 512 bytes and a whole record."""
    import tarfile
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("a"))
    data = out.getvalue()
    end = data.rstrip(b"\0")
    body = end + bytes(-len(end) % 512)
    gitlab.read_tar(io.BytesIO(body + bytes(1024 + padding)), "a tar")
