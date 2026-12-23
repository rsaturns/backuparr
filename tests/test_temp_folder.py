"""Backuparr's temporary files hold apps' backups unencrypted: a run cut off
by a restart can't tidy up after itself, so the next start does."""
import errno
import fcntl
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile

import pytest

from core import temp_folder
from test_wsgi_asgi import body_of, call, run
from webui.wsgi_asgi import WsgiToAsgi

# Another Backuparr: starts, makes a file as a run would, then says where.
_OTHER = """
import os, sys, tempfile
tempfile.tempdir = sys.argv[1]
from core import temp_folder
temp_folder.start()
folder = tempfile.mkdtemp(prefix="backuparr-run-")
with open(os.path.join(folder, "tautulli.db"), "wb") as f:
    f.write(b"x" * 2_000_000)
print(folder, flush=True)
sys.stdin.read()
"""


@pytest.fixture
def base(tmp_path, monkeypatch):
    """The machine's temporary folder, restored after the test."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    for name, value in (("_base", None), ("_held", None), ("_told", False)):
        monkeypatch.setattr(temp_folder, name, value)
    yield folder
    if temp_folder._held is not None:
        os.close(temp_folder._held)


@pytest.fixture
def other(base):
    """Starts another Backuparr on the same temporary folder; its process."""
    started = []

    def start():
        process = subprocess.Popen([sys.executable, "-c", _OTHER, str(base)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   text=True, env={**os.environ, "PYTHONPATH": os.getcwd()})
        started.append(process)
        process.folder = process.stdout.readline().strip()
        assert os.path.isfile(os.path.join(process.folder, "tautulli.db"))
        return process

    yield start
    for process in started:
        process.kill()
        process.communicate()


def test_temporary_files_go_in_a_private_folder_of_this_process(base):
    temp_folder.start()
    [own] = base.iterdir()
    assert stat.S_IMODE(own.stat().st_mode) == 0o700
    assert os.path.dirname(tempfile.mkdtemp()) == str(own)


def test_the_folder_is_made_again_when_something_deleted_it(base):
    # As what empties the host's temporary folder can, mounted into the container.
    temp_folder.start()
    shutil.rmtree(tempfile.tempdir)
    temp_folder.keep()
    [own] = base.iterdir()
    assert stat.S_IMODE(own.stat().st_mode) == 0o700
    assert os.path.dirname(tempfile.mkdtemp()) == str(own)
    temp_folder.keep()  # it's there: nothing to do
    assert list(base.iterdir()) == [own]


def test_a_folder_that_isnt_this_processs_is_never_used(base):
    # Once the folder is gone, any user of the host can make one with its name.
    temp_folder.start()
    name = tempfile.tempdir
    shutil.rmtree(name)
    os.mkdir(name)
    os.chmod(name, 0o777)
    temp_folder.keep()
    assert tempfile.tempdir != name
    assert stat.S_IMODE(os.stat(tempfile.tempdir).st_mode) == 0o700


def test_a_request_finds_the_folder_there(base):
    """Its body too: one over 1 MiB is kept in a temporary file while it
    arrives, before Flask gets the request."""
    def app(environ, start_response):
        start_response("200 OK", [])
        return [str(len(environ["wsgi.input"].read())).encode(), b" ", tempfile.mkdtemp().encode()]

    temp_folder.start()
    shutil.rmtree(tempfile.tempdir)
    mib = b"x" * 1024 * 1024
    sent = run(call(WsgiToAsgi(app, 3 * len(mib)), chunks=[mib, mib], method="POST"))
    size, folder = body_of(sent).decode().split(" ")
    assert sent[0]["status"] == 200 and int(size) == 2 * len(mib) and os.path.dirname(folder) == tempfile.tempdir


def test_a_scheduled_run_finds_the_folder_there(base, isolated_webui, monkeypatch):
    class Stop(BaseException):
        pass

    def end_of_the_tick(_seconds):
        raise Stop

    made = []
    monkeypatch.setattr(isolated_webui.runs, "_scheduled_cron", lambda: "* * * * *")
    monkeypatch.setattr(isolated_webui.runs, "_start_backup_run", lambda: made.append(tempfile.mkdtemp()) or True)
    monkeypatch.setattr(isolated_webui.runs.time, "sleep", end_of_the_tick)
    temp_folder.start()
    shutil.rmtree(tempfile.tempdir)
    with pytest.raises(Stop):
        isolated_webui.runs._scheduler_loop()
    assert made and os.path.isdir(made[0])


def test_a_start_removes_what_a_restart_cut_off(base, other, caplog):
    killed = other()
    killed.kill()
    killed.wait()
    with caplog.at_level(logging.INFO, logger="backuparr"):
        temp_folder.start()
    assert not os.path.exists(killed.folder)
    assert len(list(base.iterdir())) == 1  # this process's own
    assert "removed 2.0 MB of temporary files left by a run or restore that was cut off" in caplog.text


def test_another_backuparr_that_is_running_keeps_its_files(base, other):
    # As with the host's /tmp mounted into two containers.
    running = other()
    temp_folder.start()
    assert os.path.isfile(os.path.join(running.folder, "tautulli.db"))


def test_nothing_else_in_the_temporary_folder_is_touched(base, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "file").write_text("")
    (base / f"{temp_folder.PREFIX}link").symlink_to(target)
    (base / "someone-elses").mkdir()
    temp_folder.start()
    assert (target / "file").exists()
    assert {"someone-elses", f"{temp_folder.PREFIX}link"} < {p.name for p in base.iterdir()}


def test_a_backuparr_that_is_just_starting_keeps_its_folder(base, other, monkeypatch):
    # Another starts between the making of this one's folder and its lock.
    real = fcntl.flock

    def flock(handle, how):
        monkeypatch.setattr(fcntl, "flock", real)
        other()
        real(handle, how)

    monkeypatch.setattr(fcntl, "flock", flock)
    temp_folder.start()
    assert os.path.dirname(tempfile.tempdir) == str(base) and os.path.isdir(tempfile.mkdtemp())


# A start on a full disk: no file can be written, though a folder can be made.
# Prints the temporary folder, and what's in the first place it looks.
_FULL = """
import os, resource, tempfile
resource.setrlimit(resource.RLIMIT_FSIZE, (0, resource.RLIM_INFINITY))
from core import temp_folder
temp_folder.start()
print(tempfile.tempdir, *sorted(os.listdir(os.environ["TMPDIR"])))
"""


def test_backuparr_starts_with_a_full_disk_and_clears_what_filled_it(base, other):
    # tempfile looks for a folder it can write a file in, and raises without one.
    killed = other()
    killed.kill()
    killed.wait()
    out = subprocess.run([sys.executable, "-c", _FULL], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": os.getcwd(), "TMPDIR": str(base)}).stdout.split()
    assert not os.path.exists(killed.folder)
    assert out[0] == str(base / out[1]) and out[1].startswith(temp_folder.PREFIX) and len(out) == 2


def test_the_folder_is_made_once_there_is_room(base, monkeypatch, caplog):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "mkdtemp", full)
        temp_folder.start()
        temp_folder.keep()
    assert tempfile.tempdir == str(base)  # what needs it says there's no space
    assert caplog.text.count("couldn't make a folder for temporary files") == 1  # not at every request
    temp_folder.keep()
    assert os.path.dirname(tempfile.tempdir) == str(base) and temp_folder._held is not None


def test_backuparr_starts_without_a_folder_of_its_own(base, caplog):
    base.chmod(0o500)
    try:
        temp_folder.start()
    finally:
        base.chmod(0o700)
    assert tempfile.gettempdir() == str(base)
    assert "couldn't make a folder for temporary files" in caplog.text


def test_a_folder_that_cant_be_locked_isnt_used_or_left_behind(base, monkeypatch, caplog):
    def no_locks(_handle, _how):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    temp_folder.start()
    assert tempfile.gettempdir() == str(base) and list(base.iterdir()) == []
    assert "couldn't make a folder for temporary files" in caplog.text
    monkeypatch.setattr(tempfile, "mkdtemp", lambda **kwargs: pytest.fail("tried again, at every request"))
    temp_folder.keep()
