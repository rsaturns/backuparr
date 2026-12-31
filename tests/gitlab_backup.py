"""Fake GitLab backups for the tests, laid out as real ones (#269, lab
2026-12-11): GitLab 19.6.3's archive (Docker) - its members in GitLab's
order and its backup_information.yml - 15.2.0's yml, and gitlab-ctl
backup-etc's tar of /etc/gitlab, with absolute names. Python's tarfile ends
a tar as GNU tar does: two zero blocks, then zeros to a 10 KiB record."""
import gzip
import io
import json
import tarfile
import zipfile
from compression import zstd

INFO_19 = """:db_version: '20261112221109'
:backup_created_at: 2026-12-11 20:25:24.951693001 Z
:gitlab_version: {version}
:tar_version: tar (GNU tar) 1.35
:installation_type: gitlab-docker
:skipped: {skipped}
:repositories_storages: ''
:repositories_paths: ''
:skip_repositories_paths: ''
:repositories_server_side: false
:backup_id: {backup_id}
:full_backup_id:
"""
INFO_15 = """:db_version: '20220715163254'
:backup_created_at: 2026-12-11 20:32:59.441878772 +00:00
:gitlab_version: 15.2.0
:tar_version: tar (GNU tar) 1.30
:installation_type: gitlab-docker
:skipped:
:repositories_storages:
:repositories_paths:
"""
_REPO = "repositories/default/@hashed/6b/86/6b86b273ff34fce19d6b804eff5a3f5747ada4eaa22f1d49c01e52ddb7875b4b"
# What 19.6.3 packs after the yml and the database, each an empty .tar.gz.
TASK_TARS = ("uploads", "builds", "artifacts", "pages", "lfs", "terraform_state", "packages", "ci_secure_files",
             "agent_plan_content", "ci_catalog_bundles", "external_diffs")


def backup_id(version="19.6.3"):
    return f"1797020724_2026_12_11_{version}"


def info_text(version="19.6.3", skipped="''", **repositories):
    """19.6.3's yml; repositories: its repositories_* lines' values, e.g.
    paths="group-a" or server_side="true"."""
    text = INFO_19.format(version=version, skipped=skipped, backup_id=backup_id(version))
    for key, value in repositories.items():
        name = f":repositories_{key}:" if key != "skip_paths" else ":skip_repositories_paths:"
        line = next(line for line in text.splitlines() if line.startswith(name))
        text = text.replace(line, f"{name} {value}")
    return text


# How GitLab compresses each part: gzip by default, else its COMPRESS_CMD's
# (zstd --compress --stdout, which adds a checksum by default, or tee for
# none). The names stay .gz. Checked against real 19.6.3 backups (lab,
# 2026-12-11): COMPRESS_CMD=tee, and COMPRESS_CMD="zstd --compress --stdout
# --fast --threads=4" (zstd 1.5.5), whose parts start with zstd's magic.
def zstd_cli(data):
    return zstd.compress(data, options={zstd.CompressionParameter.checksum_flag: 1})


COMPRESS = {"gzip": gzip.compress, "zstd": zstd_cli, "none": lambda data: data}


def _add(tar, name, data=None, mode=0o600):
    member = tarfile.TarInfo(name)
    member.mtime = 1797020724
    if data is None:
        member.type, member.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(member)
        return
    member.size, member.mode = len(data), mode
    tar.addfile(member, io.BytesIO(data))


def archive_bytes(version="19.6.3", info=None, skipped="''", database=True, gz=None, compress="gzip"):
    """GitLab's archive. info: the yml's text (None for 19.6.3's; False for
    none); gz: {member: bytes} replacing a .gz member's; compress: a COMPRESS
    key."""
    pack = COMPRESS[compress]
    info = info_text(version, skipped) if info is None else info
    bid = backup_id(version)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        if info is not False:
            _add(tar, "backup_information.yml", info.encode(), 0o644)
        _add(tar, "db/")
        if database:
            _add(tar, "db/database.sql.gz", (gz or {}).get("db/database.sql.gz",
                                                          pack(b"-- PostgreSQL database dump\n" * 400)))
        _add(tar, "repositories/")
        _add(tar, f"{_REPO}.git/{bid}/001.refs", b"7c3f1a2e refs/heads/main\n", 0o644)
        _add(tar, f"{_REPO}.git/{bid}/001.bundle", b"# v2 git bundle\n" + bytes(range(256)) * 8, 0o644)
        _add(tar, f"repositories/manifests/default/@hashed/6b/86/x.git/{bid}.toml", b"object_format = 'sha1'\n", 0o644)
        _add(tar, f"repositories/backup_ids/{bid}", b"", 0o644)
        for task in TASK_TARS:
            name = f"{task}.tar.gz"
            _add(tar, name, (gz or {}).get(name, pack(bytes(10240))))
    return out.getvalue()


def write_archive(folder, version="19.6.3", name=None, **kwargs):
    """GitLab's archive in folder; returns its path."""
    path = folder / (name or f"{backup_id(version)}_gitlab_backup.tar")
    path.write_bytes(archive_bytes(version, **kwargs))
    return path


CONFIG_FILES = ("gitlab.rb", "ssh_host_rsa_key", "ssh_host_rsa_key.pub", "ssh_host_ecdsa_key", "ssh_host_ecdsa_key.pub",
                "ssh_host_ed25519_key", "ssh_host_ed25519_key.pub", "gitlab-secrets.json", "initial_root_password")


def config_bytes(files=CONFIG_FILES, extra=()):
    """gitlab-ctl backup-etc's tar: /etc/gitlab, absolute names."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        _add(tar, "/etc/gitlab/")
        for name in files:
            _add(tar, f"/etc/gitlab/{name}", b"{}" if name.endswith(".json") else b"x")
        _add(tar, "/etc/gitlab/trusted-certs/")
        for name in extra:
            _add(tar, name, b"x")
    return out.getvalue()


CONFIG_NAME = "gitlab_config_1797020728_2026_12_11.tar"


def write_config(folder, name=CONFIG_NAME, **kwargs):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(config_bytes(**kwargs))
    return path


def backuparr_zip(path, version="19.6.3", config=True, manifest=None, extra=None, **kwargs):
    """Backuparr's zip of GitLab's archive, its configuration backup and
    backuparr-gitlab.json, as the driver writes it."""
    name = f"{backup_id(version)}_gitlab_backup.tar"
    record = {"gitlab_version": version, "backup": name, "config": CONFIG_NAME if config else None, "skipped": []}
    record.update(manifest or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo(name), archive_bytes(version, **kwargs), compress_type=zipfile.ZIP_STORED)
        if config:
            zf.writestr(CONFIG_NAME, config_bytes())
        zf.writestr("backuparr-gitlab.json", json.dumps(record))
        for member, data in (extra or {}).items():
            zf.writestr(member, data)
    return str(path)
