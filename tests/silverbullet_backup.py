"""SilverBullet's data folder and Backuparr's zip of it (#383), laid out as
SilverBullet 3.0.1 writes it."""
import json
import stat
import zipfile

VERSION = "3.0.1"


def make_backup(path, members=None, version=VERSION, modes=None):
    """Backuparr's zip of a SilverBullet data folder, written to path and
    returned as a string. members: {name: bytes} replacing or adding to the
    usual ones (None leaves one out). modes: {name: mode}, else 0644."""
    files = {
        "spaces.json": json.dumps({"root": {"name": "Root", "binding": {"prefix": ""},
                                            "access": "read"}}).encode(),
        "users.json": b"{}",
        "server.json": b"{}",
        "spaces/root/index.md": b"# Root\n",
        "backuparr-silverbullet.json": json.dumps({"silverbullet_version": version}).encode(),
    }
    files.update(members or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            if data is not None:
                info = zipfile.ZipInfo(name, (2026, 12, 22, 3, 0, 0))
                info.external_attr = (stat.S_IFREG | (modes or {}).get(name, 0o644)) << 16
                archive.writestr(info, data)
    return str(path)
