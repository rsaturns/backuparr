"""A Technitium DNS Server backup as GET /api/settings/backup makes it
(#288): its zip, with the member names 15.6.2 gave in the lab. Its config
files are Technitium's own binary formats, which Backuparr never reads."""
import zipfile

MEMBERS = {
    "auth.config": b"AS\x07users",
    "webservice.config": b"WS\x01settings",
    "dns.config": b"DS\x31settings",
    "log.config": b"LS\x02",
    "zones/example.lan.zone": b"\x05zone",
    "allowed.config": b"AZ\x01\x00\x00\x00\x00",
    "blocked.config": b"BZ\x01\x00\x00\x00\x00",
    "blocklist.config": b"BL\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x30",
    "blocklists/0d8f1a2b3c4d5e6f": b"ads.example\n",
    # The Query Logs (Sqlite) app's database, copied while in use: never
    # checked as SQLite.
    "apps/Query Logs (Sqlite)/QueryLogsSqliteApp.dll": b"MZ",
    "apps/Query Logs (Sqlite)/dnsApp.config": b'{"enableLogging": true, "maxLogDays": 7}',
    "apps/Query Logs (Sqlite)/querylogs.db": b"SQLite format 3\x00 copied mid-write",
    "scopes/Default.scope": b"SC\x09scope",
    "stats/2026121803.stat": b"\x0bstats",
}


def make_backup(path, members=None, logs=False, cluster=False):
    """Writes the zip to path and returns it as a string. members: {name:
    bytes} replacing or adding to the usual ones (None leaves one out)."""
    files = dict(MEMBERS)
    if logs:
        files["logs/2026-12-18.log"] = b"[2026-12-18 03:00:00 UTC] DNS Server started.\n"
    if cluster:
        files["cluster.config"] = b"CL\x01cluster"
    files.update(members or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            if data is not None:
                archive.writestr(name, data)
    return str(path)
