"""Proton Drive (#299), run through a stand-in for Proton's CLI
(fake_proton_drive.py) with its real shell protocol and the real `pass`
stand-in (destinations/proton_pass.py). scripts/proton_cli_check.py runs the
CLI itself, in the image."""
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime

import pytest

import fake_proton_drive
from backups import backup, self_backup, self_restore
from core import config_store, secrets_crypto
from destinations import destination_util, proton_cli, proton_drive, proton_pass, proton_sign_in, storage
from destinations.proton_cli import ProtonDriveError

ROOT = proton_drive.ROOT
NAME = "radarr_20261222_030000.zip"
OLD = "radarr_20261201_030000.zip"


class Account:
    """The made-up account the stand-in works on."""

    def __init__(self, folder):
        self.path = str(folder / "fake-proton.json")
        self.write({"nodes": {}, "faults": {}, "calls": []})

    def read(self):
        with open(self.path) as f:
            return json.load(f)

    def write(self, state):
        with open(self.path, "w") as f:
            json.dump(state, f)

    def set(self, **values):
        self.write({**self.read(), **values})

    def faults(self, **faults):
        self.set(faults=faults)

    def add(self, name, parent="root", kind="file", trashed=False, data=b"PK old"):
        state = self.read()
        node = {"name": name, "parent": parent, "type": kind}
        if kind == "file":
            node.update(size=len(data), sha1=fake_proton_drive.hashlib.sha1(data).hexdigest(), data=data.hex())
        uid = fake_proton_drive.new(state, **node)
        state["nodes"][uid]["trashed"] = trashed
        self.write(state)
        return uid

    def files(self, trashed=False):
        return sorted(n["name"] for n in self.read()["nodes"].values() if n["type"] == "file" and n["trashed"] == trashed)

    def commands(self):
        return [call[1] for call in self.read()["calls"]]


@pytest.fixture
def config(tmp_path, monkeypatch):
    """Backuparr's folder, and the stand-in as the CLI on the PATH."""
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "proton-drive").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_proton_drive.__file__}" "$@"\n')
    (tools / "proton-drive").chmod(0o755)
    # proton_bin/pass runs python3: the one the tests run in.
    (tools / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (tools / "python3").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(proton_drive, "_TRY_WAIT", 0)
    monkeypatch.setattr(proton_sign_in, "_current", None)
    proton_drive.forget_listing()
    yield tmp_path
    proton_sign_in.cancel()
    proton_drive.forget_listing()


def sign_in():
    os.makedirs(proton_cli.folder(), mode=0o700, exist_ok=True)
    with open(proton_cli.session_path(), "w") as f:
        f.write(secrets_crypto.encrypt('{"token":"first"}'))


@pytest.fixture
def account(config):
    sign_in()
    return Account(config)


@pytest.fixture
def radarr(account):
    """The account with one old backup of Radarr's; its folder's ID."""
    backups = account.add("Backuparr", kind="folder")
    folder = account.add("radarr", parent=backups, kind="folder")
    account.add(OLD, parent=folder)
    return folder


@pytest.fixture
def archive(tmp_path):
    folder = tmp_path / "a run [1]"  # what the CLI takes for a pattern
    folder.mkdir()
    (folder / NAME).write_bytes(b"PK new" * 1000)
    return str(folder / NAME)


def upload(archive):
    storage.copyto(archive, f"{ROOT}/radarr/{NAME}")


# --- uploads ---------------------------------------------------------------

def test_the_first_upload_makes_the_folders_and_the_next_ones_use_them(account, archive):
    upload(archive)
    other = os.path.join(os.path.dirname(archive), "sonarr_20261222_030000.zip")
    shutil.copy(archive, other)
    storage.copyto(other, f"{ROOT}/sonarr/sonarr_20261222_030000.zip")
    nodes = account.read()["nodes"]
    paths = {uid: n["name"] for uid, n in nodes.items() if n["type"] == "folder"}
    assert sorted(paths.values()) == ["Backuparr", "radarr", "sonarr"]
    assert {(paths[n["parent"]], n["name"]) for n in nodes.values() if n["type"] == "file"} == {
        ("radarr", NAME), ("sonarr", "sonarr_20261222_030000.zip")}


def test_an_upload_that_proton_recorded_differently_is_removed_and_fails(account, archive):
    account.faults(upload="damaged")
    with pytest.raises(ProtonDriveError, match="isn't the same as the local one"):
        upload(archive)
    assert account.commands().count("upload") == 3
    assert account.files() == account.files(trashed=True) == []


def test_a_damaged_upload_that_cant_be_removed_says_so(account, archive):
    account.faults(upload="damaged", trash="one fails")
    with pytest.raises(ProtonDriveError, match=f"couldn't be removed: delete {NAME} on Proton Drive yourself"):
        upload(archive)
    assert NAME in account.files()


def test_an_upload_waits_for_another_transfer_once(account, archive, monkeypatch):
    waits = []
    monkeypatch.setattr(proton_drive, "_upload", lambda *args: waits.append(args[-1]) or proton_cli.session(0.01).__enter__())
    with proton_cli.locked(1), pytest.raises(proton_cli.ProtonBusyError):
        upload(archive)
    assert waits == [storage.RUN_WAIT]


def test_an_upload_that_isnt_there_fails_though_the_cli_said_yes(account, archive):
    account.faults(upload="missing")
    with pytest.raises(ProtonDriveError, match="it isn't there"):
        upload(archive)


def test_an_upload_is_tried_again(account, archive):
    account.faults(upload=["item:APICodeError: Something went wrong. Please try again.", "crash"])
    upload(archive)
    assert account.files() == [NAME] and account.commands().count("upload") == 3


def test_a_name_the_cli_cant_be_given_only_fails_there(account, tmp_path):
    odd = "radarr_20261222_030000.b$k"
    (tmp_path / odd).write_bytes(b"x")
    with pytest.raises(ProtonDriveError, match="has a character"):
        storage.copyto(str(tmp_path / odd), f"{ROOT}/radarr/{odd}")
    assert account.commands() == []


@pytest.mark.parametrize("error, says", [
    ("ValidationError: You have insufficient storage quota", "your Proton storage is full"),
    ("APICodeError: Could not verify the nodeKey was used for encrypting , contentKeyPacket", "clock may be ahead"),
])
def test_an_error_that_waiting_cant_fix_isnt_tried_again(account, archive, error, says):
    account.faults(upload=f"item:{error}")
    with pytest.raises(ProtonDriveError, match=says):
        upload(archive)
    assert account.commands().count("upload") == 1


def test_a_session_proton_ends_says_to_connect_again(account, archive):
    account.faults(list="refused")
    with pytest.raises(ProtonDriveError) as exc:
        upload(archive)
    assert exc.value.detail == proton_cli.SESSION_ENDED
    assert not proton_cli.connected() and account.commands() == ["list"]
    with pytest.raises(destination_util.DestinationError, match="isn't connected"):
        destination_util.remote_root("proton", {})


def test_a_refreshed_session_is_kept_encrypted(account):
    account.faults(list=["refreshed"])
    proton_drive.check()
    with open(proton_cli.session_path()) as f:
        stored = f.read()
    assert "second" not in stored and secrets_crypto.decrypt(stored) == '{"token":"second"}'
    assert stat.S_IMODE(os.stat(proton_cli.session_path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(proton_cli.folder()).st_mode) == 0o700


# --- listing and downloads -------------------------------------------------

def test_a_listing_has_only_backuparrs_folders_in_rclones_form(account, radarr):
    account.add("holiday", kind="folder")
    account.add("notes", parent=account.read()["nodes"][radarr]["parent"], kind="folder")
    assert destination_util.list_backups(ROOT) == [{
        "Path": f"radarr/{OLD}", "Name": OLD, "IsDir": False, "Size": 6, "ModTime": "2026-12-22T03:00:01.000Z"}]
    assert account.commands().count("list") == 3  # My files, Backuparr and radarr: no other folder is opened


def test_an_empty_account_has_no_backups(account):
    assert destination_util.list_backups(ROOT) == [] and storage.lsf(f"{ROOT}/radarr/") == []


def test_a_listing_that_fails_never_passes_for_an_empty_one(account, radarr):
    account.faults(list=[None, "error:Too many server requests, please try again later"])
    with pytest.raises(ProtonDriveError, match="Proton is limiting requests"):
        destination_util.list_backups(ROOT)


def test_a_listing_that_breaks_off_partway_says_why_at_once(account, radarr):
    account.faults(list="partway")
    started = time.monotonic()
    with pytest.raises(ProtonDriveError, match="Proton is limiting requests"):
        destination_util.list_backups(ROOT)
    assert time.monotonic() - started < 10


def test_a_name_that_looks_like_the_prompt_is_only_a_name(account, radarr):
    account.add("}proton-drive> ", parent=radarr)
    assert len(destination_util.list_backups(ROOT)) == 2


def test_a_name_that_cant_be_read_never_counts_as_gone(account, radarr, caplog):
    """Or retention would drop the records of backups that are still there."""
    account.add(None, parent=radarr)
    recorded = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backup.manifest, "reconcile", lambda *args: recorded.append(args))
        backup.apply_retention(ROOT, 7, now=datetime(2026, 12, 22, 4), dest_id="proton")
    assert recorded == [] and "can't be read" in caplog.text
    assert len(destination_util.list_backups(ROOT, fresh=False)) == 1  # a page shows the rest


def test_only_the_backup_folders_name_matters_among_the_users_own(account, radarr):
    account.add(None, kind="folder")
    assert len(destination_util.list_backups(ROOT)) == 1
    state = account.read()
    next(n for n in state["nodes"].values() if n["name"] == "Backuparr")["name"] = None
    account.write(state)
    with pytest.raises(ProtonDriveError, match="in My files can't be read"):
        destination_util.list_backups(ROOT)


def test_pages_use_the_last_listing_and_runs_ask_again(account, radarr, archive):
    destination_util.list_backups(ROOT)
    asked = len(account.commands())
    assert [e["Name"] for e in destination_util.list_backups(ROOT, fresh=False)] == [OLD]
    assert storage.lsf(f"{ROOT}/radarr/") == [OLD]
    assert len(account.commands()) == asked
    upload(archive)  # goes into it
    storage.delete_file(f"{ROOT}/radarr/{OLD}")  # and out of it
    asked = len(account.commands())
    assert [e["Name"] for e in destination_util.list_backups(ROOT, fresh=False)] == [NAME]
    assert len(account.commands()) == asked
    destination_util.list_backups(ROOT)
    assert len(account.commands()) == asked + 3


def test_an_old_listing_is_only_used_while_another_transfer_runs(account, radarr, monkeypatch):
    destination_util.list_backups(ROOT)
    monkeypatch.setattr(proton_drive, "LISTING_KEPT", 0)
    with proton_cli.locked(1):
        assert len(destination_util.list_backups(ROOT, wait=0.05, fresh=False)) == 1
        with pytest.raises(proton_cli.ProtonBusyError, match="busy with another transfer"):
            destination_util.list_backups(ROOT, wait=0.05)
    asked = len(account.commands())
    destination_util.list_backups(ROOT, fresh=False)
    assert len(account.commands()) == asked + 3


def test_a_download_is_the_same_file(account, radarr, tmp_path):
    target = tmp_path / "copy.zip"
    storage.copyto(f"{ROOT}/radarr/{OLD}", str(target))
    assert target.read_bytes() == b"PK old"
    assert [p for p in os.listdir(tmp_path) if p.startswith(".proton-")] == []


@pytest.mark.parametrize("name, fault, says", [
    (OLD, "damaged", "isn't the same as the file that was uploaded"),
    (NAME, None, f"{NAME} isn't on Proton Drive any more"),
])
def test_a_download_that_fails_leaves_nothing(account, radarr, tmp_path, name, fault, says):
    account.faults(download=fault)
    with pytest.raises(ProtonDriveError, match=says):
        storage.copyto(f"{ROOT}/radarr/{name}", str(tmp_path / "copy.zip"))
    assert not (tmp_path / "copy.zip").exists()


def test_a_download_that_stalls_is_ended_and_a_slow_one_isnt(account, radarr, tmp_path, monkeypatch):
    monkeypatch.setattr(proton_cli, "STALLED", 1)
    monkeypatch.setattr(proton_cli, "_LOOK_AGAIN", 0.1)
    account.faults(download="slow")  # 6 bytes, one every 0.3 s
    storage.copyto(f"{ROOT}/radarr/{OLD}", str(tmp_path / "slow.zip"))
    account.faults(download="stalls")
    with pytest.raises(ProtonDriveError, match="didn't answer"):
        storage.copyto(f"{ROOT}/radarr/{OLD}", str(tmp_path / "copy.zip"))
    assert not (tmp_path / "copy.zip").exists()


# --- deletes ---------------------------------------------------------------

def test_a_delete_goes_through_the_trash_and_leaves_the_users_own_there(account, radarr):
    account.add("tax.pdf", trashed=True)
    storage.delete_file(f"{ROOT}/radarr/{OLD}")
    assert account.files() == [] and account.files(trashed=True) == ["tax.pdf"]


def test_a_file_of_the_same_name_in_the_trash_is_never_deleted(account, radarr, caplog):
    theirs = account.add(OLD, trashed=True)
    storage.delete_file(f"{ROOT}/radarr/{OLD}")
    assert theirs in account.read()["nodes"] and account.files(trashed=True) == [OLD, OLD]
    assert "delete" not in account.commands()
    assert f"left {OLD} in Proton Drive's trash" in caplog.text and "the same name" in caplog.text


def test_several_go_in_one_command_and_one_that_fails_is_named(account, radarr):
    for day in range(2, 5):
        account.add(f"radarr_2026120{day}_030000.zip", parent=radarr)
    account.faults(trash="one fails")
    paths = [f"{ROOT}/radarr/radarr_2026120{day}_030000.zip" for day in range(1, 5)]
    results = dict(storage.delete_files([*paths, f"{ROOT}/radarr/{NAME}"]))
    assert "Something went wrong" in results.pop(paths[0]).detail
    assert "any more" in results.pop(f"{ROOT}/radarr/{NAME}").detail
    assert results == dict.fromkeys(paths[1:])
    assert account.files() == [OLD] and account.files(trashed=True) == []
    assert account.commands().count("trash") == account.commands().count("delete") == 1


def test_those_already_in_the_trash_leave_it_when_a_later_command_fails(account, radarr):
    names = [f"radarr_202611{day:02d}_030000.zip" for day in range(1, 31)]
    for name in names:
        account.add(name, parent=radarr)
    account.faults(trash=[None, "error:Too many server requests, please try again later"])
    results = dict(storage.delete_files([f"{ROOT}/radarr/{name}" for name in names]))
    assert [error is None for error in results.values()] == [True] * 25 + [False] * 5
    assert account.files() == sorted([OLD, *names[25:]]) and account.files(trashed=True) == []
    assert proton_drive._left_in_trash() == {}  # the 5 never got there


def test_a_delete_that_finds_proton_busy_keeps_the_listing(account, radarr):
    destination_util.list_backups(ROOT)
    with proton_cli.locked(1):
        with pytest.raises(proton_cli.ProtonBusyError):
            storage.delete_file(f"{ROOT}/radarr/{OLD}", wait=0.01)
        assert len(destination_util.list_backups(ROOT, wait=0.01, fresh=False)) == 1


def test_one_that_stays_in_the_trash_counts_as_deleted_and_is_logged(account, radarr, caplog):
    account.faults(delete="error:Something went wrong")
    storage.delete_file(f"{ROOT}/radarr/{OLD}")
    assert account.files(trashed=True) == [OLD] and "still use space" in caplog.text


def test_the_next_delete_clears_what_an_earlier_one_left_in_the_trash(account, radarr, caplog):
    theirs = account.add(OLD, trashed=True)
    account.add("radarr_20261202_030000.zip", parent=radarr)
    account.add("radarr_20261203_030000.zip", parent=radarr)
    storage.delete_file(f"{ROOT}/radarr/{OLD}")  # stays: another there has its name
    account.faults(delete=["error:Something went wrong"])
    storage.delete_file(f"{ROOT}/radarr/radarr_20261202_030000.zip")  # stays: the command fails
    assert len(proton_drive._left_in_trash()) == 2 and len(account.files(trashed=True)) == 3
    state = account.read()
    del state["nodes"][theirs]  # the user emptied theirs
    account.write(state)
    storage.delete_file(f"{ROOT}/radarr/radarr_20261203_030000.zip")
    assert account.files(trashed=True) == [] and proton_drive._left_in_trash() == {}


def test_one_thats_already_gone_can_be_fine(account, radarr):
    path = f"{ROOT}/radarr/{NAME}"
    assert list(storage.delete_files([path], missing_ok=True)) == [(path, None)]
    with pytest.raises(ProtonDriveError, match="any more"):
        storage.delete_file(path)


def test_retention_deletes_old_backups_together(account, radarr, caplog):
    account.add("radarr_20261210_030000.zip", parent=radarr)
    account.add(NAME, parent=radarr)
    backup.apply_retention(ROOT, 7, now=datetime(2026, 12, 22, 4), dest_id="proton")
    assert account.files() == [NAME] and account.files(trashed=True) == []
    assert account.commands().count("trash") == 1 and f"removed radarr/{OLD}" in caplog.text


# --- running the CLI -------------------------------------------------------

@pytest.mark.parametrize("bad", ["a b", "a;b", "$(x)", "a'b", "a\nb", "*.zip", "--Foo", "-", "~/x", ""])
def test_only_plain_words_are_sent(account, bad):
    with proton_cli.session() as shell, pytest.raises(ValueError):
        shell.run("filesystem", "list", bad)
    assert account.commands() == []


def test_a_command_that_never_answers_is_stopped(account, monkeypatch):
    account.faults(list="hang")
    started = time.monotonic()
    with proton_cli.session() as shell:
        with pytest.raises(ProtonDriveError, match="didn't answer"):
            shell.run("filesystem", "list", "/my-files", timeout=0.3)
        with pytest.raises(ProtonDriveError, match="stopped"):
            shell.run("filesystem", "list", "/my-files")
    assert time.monotonic() - started < 10


def test_the_cli_gets_none_of_backuparrs_other_secrets(account, monkeypatch):
    for name in ("RCLONE_CONFIG_PASS", "PROTON_DRIVE_BASE_URL", "PROTON_DRIVE_UNSAFE_CACHE", "NODE_OPTIONS", "BUN_OPTIONS"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    env = proton_cli._env()
    assert "x" not in env.values() and env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["PROTON_DRIVE_CREDENTIALS_STORE"] == "pass" and env["PROTON_DRIVE_LOG_LEVEL"] == "WARNING"


def test_a_cut_off_lock_file_doesnt_stop_the_cli(account):
    with open(os.path.join(proton_cli.folder(), "events.lock"), "w"):
        pass
    proton_drive.check()


def test_an_error_of_this_server_is_only_proton_drives(account, radarr, archive, tmp_path, monkeypatch):
    def no_memory(*args, **kwargs):
        raise OSError(errno.ENOMEM, "Cannot allocate memory")

    monkeypatch.setattr(proton_cli.subprocess, "Popen", no_memory)
    path = f"{ROOT}/radarr/{OLD}"
    for fails in (lambda: upload(archive), lambda: destination_util.list_backups(ROOT),
                  lambda: storage.copyto(path, str(tmp_path / "copy.zip"))):
        with pytest.raises(storage.StorageError, match="Cannot allocate memory"):
            fails()
    assert "Cannot allocate memory" in dict(storage.delete_files([path]))[path].detail
    with pytest.raises(storage.StorageError, match="No such file"):
        storage.copyto(path, str(tmp_path / "no folder" / "copy.zip"))


@pytest.mark.parametrize("text, detail", [
    ("You need to login first", proton_cli.SESSION_ENDED),
    ("Update recommended: suggested SDK version 1.0.0 or newer (currently using 0.22.2)\nSomething went wrong", "Something went wrong"),
    ("====\nTrace: TypeError: bad https://drive-api.proton.me/drive/v2/x here\n    at foo\nError details:\n{}", "bad <url> here"),
    ("Node abcdefghijklmnopqrstuv==~abcdefghijklmnopqrstuv== not found", "Node <id> not found"),
    ("", "Proton's CLI stopped without saying why"),
    ("x" * 1000, "x" * 299 + "…"),
])
def test_errors_are_one_clean_line(text, detail):
    assert proton_cli.explain(text).detail == detail


# --- the stand-in for pass -------------------------------------------------

def run_pass(*args, data=None, **env):
    return subprocess.run([os.path.join(proton_cli.BIN, "pass"), *args], input=data, capture_output=True, text=True,
                          env={**proton_cli._env(), **env})


def test_pass_keeps_shows_and_removes_the_session(config):
    secrets_crypto.current_key()
    session = json.dumps({"userKeyPassword": "hunter2-é", "session": {"uid": "u"}})
    missing = run_pass("show", proton_pass.NAME)
    assert missing.returncode == 1 and "is not in the password store" in missing.stderr
    assert run_pass("insert", "-f", "-m", proton_pass.NAME, data=session).returncode == 0
    with open(proton_cli.session_path()) as f:
        assert "hunter2" not in f.read()
    assert run_pass("show", proton_pass.NAME).stdout == session
    assert run_pass("rm", "-f", proton_pass.NAME).returncode == 0
    assert not os.path.exists(proton_cli.session_path())
    assert "is not in the password store" in run_pass("rm", "-f", proton_pass.NAME).stderr


@pytest.mark.parametrize("args", [
    (), ("show",), ("show", "other"), ("ls",), ("insert", "-m", proton_pass.NAME), ("rm", "-rf", proton_pass.NAME),
    ("show", proton_pass.NAME, "x"),
])
def test_pass_refuses_any_other_call(account, args):
    result = run_pass(*args, data="x")
    assert result.returncode == 2 and "password store" not in result.stderr
    assert proton_cli.connected()


def test_a_session_kept_with_another_key_is_left_as_it_is(account, monkeypatch):
    with open(proton_cli.session_path()) as f:
        stored = f.read()
    os.remove(secrets_crypto.KEY_PATH)
    result = run_pass("show", proton_pass.NAME)
    assert result.returncode == 1 and "encryption key is missing" in result.stderr
    assert not os.path.exists(secrets_crypto.KEY_PATH)  # never made here
    secrets_crypto.forget_key()
    secrets_crypto.current_key()
    assert not proton_cli.connected()
    result = run_pass("show", proton_pass.NAME)
    assert result.returncode == 1 and result.stdout == "" and "can't be read" in result.stderr
    with open(proton_cli.session_path()) as f:
        assert f.read() == stored


def test_pass_can_be_run():
    assert os.access(os.path.join(proton_cli.BIN, "pass"), os.X_OK)


# --- the web UI ------------------------------------------------------------

@pytest.fixture
def client(isolated_webui, config, authed_client):
    return authed_client


def saved(client):
    return client.get("/api/config").get_json()["destinations"]["proton"]


def wait_for(client, state):
    for _ in range(200):
        status = client.get("/api/destinations/proton/connect").get_json()
        if status["state"] == state:
            return status
        time.sleep(0.05)
    raise AssertionError(f"still {status}")


def test_signing_in_connects_and_disconnecting_forgets(client, config, caplog):
    fake = Account(config)
    assert saved(client) == {"enabled": False, "connected": False, "signed_in_at": "", "retention_days": None}
    enable = client.post("/api/config", json={"destinations": {"proton": {"enabled": True}}})
    assert enable.status_code == 400 and "connect it first" in enable.get_json()["error"]
    answer = client.post("/api/destinations/proton/connect", json={}).get_json()
    assert answer["state"] == "waiting" and answer["url"].startswith("https://account.proton.me/")
    fake.set(approved=True)
    assert wait_for(client, "connected") == {"state": "connected", "url": None, "error": None}
    now = saved(client)
    assert now["connected"] and now["enabled"] and now["signed_in_at"].startswith("20")
    assert client.post("/api/destinations/proton/connect", json={}).status_code == 409
    test = client.post("/api/test-destination/proton", json={}).get_json()
    assert test == {"ok": True, "message": "connected, backing up to the Backuparr folder in your Proton Drive"}
    assert client.get("/api/storage/proton/space").get_json() == {"total": None, "free": None}
    assert client.post("/api/destinations/proton/disconnect", json={}).get_json() == {"ok": True}
    assert saved(client) == {"enabled": False, "connected": False, "signed_in_at": "", "retention_days": None}
    assert not os.path.exists(proton_cli.folder())
    assert "payload" not in caplog.text and "account.proton.me" not in caplog.text


@pytest.mark.parametrize("fault, says", [("other site", "didn't give a sign-in link"), ("no link", "check this container's network")])
def test_a_sign_in_that_cant_start_says_why(client, config, fault, says):
    Account(config).faults(login=fault)
    answer = client.post("/api/destinations/proton/connect", json={}).get_json()
    assert answer["state"] == "failed" and answer["url"] is None and says in answer["error"]
    assert not saved(client)["connected"]


def test_a_sign_in_nobody_finishes_ends(client, config):
    Account(config).set(ended=True)
    client.post("/api/destinations/proton/connect", json={})
    assert "within 10 minutes" in wait_for(client, "failed")["error"]


def test_a_sign_in_can_be_cancelled_and_started_again(client, config):
    fake = Account(config)
    for _ in range(2):  # the second takes the place of the first
        assert client.post("/api/destinations/proton/connect", json={}).get_json()["state"] == "waiting"
    client.post("/api/destinations/proton/connect/cancel", json={})
    assert client.get("/api/destinations/proton/connect").get_json()["state"] == "none"
    fake.set(approved=True)
    with proton_cli.locked(5):  # it has ended
        assert not proton_cli.connected()
    assert not saved(client)["enabled"]


def test_history_lists_and_deletes_proton_backups(client, config):
    fake = Account(config)
    sign_in()
    folder = fake.add("radarr", parent=fake.add("Backuparr", kind="folder"), kind="folder")
    fake.add(OLD, parent=folder)
    client.post("/api/config", json={"destinations": {"proton": {"enabled": True}}})
    assert [e["name"] for e in client.get("/api/history/proton").get_json()["radarr"]] == [OLD]
    assert client.get(f"/api/history/proton/radarr/{OLD}/download").data == b"PK old"
    answer = client.post("/api/history/proton/delete", json={"backups": [{"app": "radarr", "file": OLD}]}).get_json()
    assert answer == {"deleted": [{"app": "radarr", "file": OLD}], "failed": []}
    assert client.get("/api/history/proton").get_json()["radarr"] == []


def test_the_restore_tab_doesnt_wait_for_a_long_transfer(client, config, monkeypatch):
    fake = Account(config)
    sign_in()
    folder = fake.add("radarr", parent=fake.add("Backuparr", kind="folder"), kind="folder")
    fake.add(OLD, parent=folder)
    client.post("/api/config", json={"destinations": {"proton": {"enabled": True}}})
    monkeypatch.setattr(storage, "PAGE_WAIT", 0.05)
    started = time.monotonic()
    with proton_cli.locked(1):
        busy = client.get("/api/restore/proton/radarr/backups")
        assert busy.status_code == 500 and "busy" in busy.get_json()["error"]
    assert time.monotonic() - started < 3
    client.get("/api/history/proton")
    monkeypatch.setattr(proton_drive, "LISTING_KEPT", 0)  # too old, but better than nothing
    with proton_cli.locked(1):
        assert client.get("/api/restore/proton/radarr/backups").get_json()["files"] == [OLD]


def test_a_download_of_several_waits_for_another_transfer(client, config, monkeypatch):
    fake = Account(config)
    sign_in()
    folder = fake.add("radarr", parent=fake.add("Backuparr", kind="folder"), kind="folder")
    files = [fake.add(name, parent=folder) and name for name in (OLD, NAME)]
    client.post("/api/config", json={"destinations": {"proton": {"enabled": True}}})
    monkeypatch.setattr(storage, "PAGE_WAIT", 0.01)
    with proton_cli.locked(1):
        job = client.post("/api/history/proton/download",
                          json={"backups": [{"app": "radarr", "file": name} for name in files]}).get_json()["job_id"]
        time.sleep(0.3)
    for _ in range(100):
        status = client.get(f"/api/history/proton/download/{job}").get_json()
        if status.get("ready") or status.get("error") or status.get("state") in ("ready", "failed"):
            break
        time.sleep(0.05)
    assert not status.get("error"), status
    assert client.get(f"/api/history/proton/download/{job}/file").status_code == 200


def test_settings_save_after_proton_ended_the_session(client, config):
    sign_in()
    client.post("/api/config", json={"destinations": {"proton": {"enabled": True}}})
    proton_cli.forget()
    everything = {"retention_days": 9, "destinations": {"proton": {"enabled": True, "retention_days": 3}}}
    assert client.post("/api/config", json=everything).status_code == 200
    assert saved(client)["enabled"] and saved(client)["retention_days"] == 3
    client.post("/api/config", json={"destinations": {"proton": {"enabled": False}}})
    assert client.post("/api/config", json=everything).status_code == 400  # switched on again


def test_a_sign_in_cancelled_as_its_session_is_saved_leaves_none(client, config):
    fake = Account(config)
    client.post("/api/destinations/proton/connect", json={})
    fake.set(approved="slowly")
    time.sleep(0.5)
    client.post("/api/destinations/proton/connect/cancel", json={})
    time.sleep(1.5)
    with proton_cli.locked(5):
        assert not proton_cli.connected() and not os.path.exists(proton_cli.session_path())


def test_disconnecting_waits_for_a_transfer(client, config, monkeypatch):
    sign_in()
    monkeypatch.setattr(proton_cli, "PAGE_WAIT", 0.05)
    with proton_cli.locked(1):
        assert client.post("/api/destinations/proton/disconnect", json={}).status_code == 409
    assert proton_cli.connected()


def test_a_reset_ends_a_sign_in_thats_finishing(client, config):
    """Without leaving settings behind: with some, the setup screen would ask
    for the key the reset deleted (#123)."""
    fake = Account(config)
    client.post("/api/destinations/proton/connect", json={})
    current = proton_sign_in._current
    finished = current._on_connected
    current._on_connected = lambda: time.sleep(0.5) or finished()
    fake.set(approved=True)
    time.sleep(0.6)
    assert client.post("/api/reset", json={"confirm": "i-want-to-reset-and-delete-files"}).status_code == 200
    time.sleep(0.6)
    assert not os.path.exists(config_store.CONFIG_PATH) and not os.path.exists(proton_cli.folder())


def test_a_reset_forgets_the_session(client, config):
    sign_in()
    answer = client.post("/api/reset", json={"confirm": "i-want-to-reset-and-delete-files"})
    assert answer.status_code == 200 and answer.get_json()["warnings"] == []
    assert not os.path.exists(proton_cli.folder())


def test_a_reset_says_when_the_session_stays(client, config, monkeypatch):
    sign_in()
    monkeypatch.setattr(proton_cli.shutil, "rmtree", lambda *args, **kwargs: None)  # as a folder that can't be deleted
    answer = client.post("/api/reset", json={"confirm": "i-want-to-reset-and-delete-files"})
    assert answer.status_code == 200 and not os.path.exists(config_store.CONFIG_PATH)
    assert answer.get_json()["warnings"] == [f"couldn't delete {proton_cli.folder()}, which holds Proton Drive's session - delete it by hand"]


# --- Backuparr's own backup ------------------------------------------------

def test_backuparrs_own_backup_leaves_the_session_out(client, config, monkeypatch):
    sign_in()
    client.post("/api/config", json={"destinations": {"proton": {"enabled": True}}})
    monkeypatch.setattr(self_backup.rclone_util, "config_dump", dict)
    data = self_backup.build()
    key = secrets_crypto.current_key()
    members = self_backup.open_archive(data)
    with open(proton_cli.session_path()) as f:
        stored = f.read()
    assert all(stored.encode() not in content for content in members.values())
    prepared = self_restore.prepare(data, key)
    assert not any("Proton" in w for w in self_restore.apply(prepared, key))  # the same install: still connected
    proton_cli.forget()
    assert any("connect it again" in w for w in self_restore.apply(prepared, key))
