"""A Jellystat backup as its Backup task makes it (#291): the SQLite schema
2.0.0 and 2.0.3 wrote in the lab, with a few made-up rows. As in a real one,
its newest log is the backup's own, unfinished."""
import json
import os
import sqlite3

SCHEMA = """
CREATE TABLE "Activity" ("Id" TEXT NOT NULL CONSTRAINT "PK_Activity" PRIMARY KEY, "ServerId" TEXT NOT NULL, "Name" TEXT NOT NULL, "SeriesName" TEXT NULL, "UserId" TEXT NOT NULL, "UserName" TEXT NOT NULL, "Client" TEXT NULL, "Device" TEXT NULL, "DeviceId" TEXT NULL, "ItemId" TEXT NOT NULL, "SeriesId" TEXT NULL, "SeasonId" TEXT NULL, "Duration" INTEGER NOT NULL, "DirectPlay" INTEGER NOT NULL, "PlayMethod" TEXT NULL, "MediaStreams" TEXT NOT NULL, "TranscodingInfo" TEXT NULL, "Imported" INTEGER NOT NULL, "DateCreated" TEXT NOT NULL, "Container" TEXT NULL, "IpAddress" TEXT NOT NULL, "RuntimeTicks" INTEGER NOT NULL);
CREATE TABLE "ExcludedLibraries" ("ServerId" TEXT NOT NULL, "LibraryId" TEXT NOT NULL, CONSTRAINT "PK_ExcludedLibraries" PRIMARY KEY ("ServerId", "LibraryId"));
CREATE TABLE "ExcludedUsers" ("ServerId" TEXT NOT NULL, "UserId" TEXT NOT NULL, CONSTRAINT "PK_ExcludedUsers" PRIMARY KEY ("ServerId", "UserId"));
CREATE TABLE "Libraries" ("Id" TEXT NOT NULL, "ServerId" TEXT NOT NULL, "Name" TEXT NOT NULL, "Type" INTEGER NOT NULL, "ImageTag" TEXT NULL DEFAULT '', "ImageHash" TEXT NULL DEFAULT '', "archived" INTEGER NOT NULL DEFAULT 0, CONSTRAINT "Id" PRIMARY KEY ("ServerId", "Id"));
CREATE TABLE "LibrarySizeHistory" ("ServerId" TEXT NOT NULL, "LibraryId" TEXT NOT NULL, "Date" TEXT NOT NULL, "Size" INTEGER NOT NULL, "ItemCount" INTEGER NOT NULL, CONSTRAINT "PK_LibrarySizeHistory" PRIMARY KEY ("ServerId", "LibraryId", "Date"));
CREATE TABLE "LocalUsers" ("Id" TEXT NOT NULL CONSTRAINT "PK_LocalUsers" PRIMARY KEY, "Username" TEXT NOT NULL, "Password" TEXT NOT NULL, "ServerId" TEXT NULL, "ImageTag" TEXT NULL);
CREATE TABLE "Logs" ("Id" TEXT NOT NULL CONSTRAINT "PK_Logs" PRIMARY KEY, "ServerId" TEXT NULL, "Task" INTEGER NOT NULL, "DateCreated" TEXT NOT NULL, "Duration" REAL NOT NULL, "Messages" TEXT NOT NULL, "Success" INTEGER NULL);
CREATE TABLE "Permissions" ("Id" INTEGER NOT NULL CONSTRAINT "PK_Permissions" PRIMARY KEY AUTOINCREMENT, "PermissionKey" TEXT NOT NULL, "Description" TEXT NOT NULL, "Active" INTEGER NOT NULL);
CREATE TABLE "Servers" ("Id" TEXT NOT NULL CONSTRAINT "PK_Servers" PRIMARY KEY, "URL" TEXT NOT NULL, "ExternalURL" TEXT NOT NULL, "APIKey" TEXT NOT NULL, "Name" TEXT NOT NULL, "Type" INTEGER NOT NULL, "AllowRemoteAuth" INTEGER NOT NULL, "TaskSettings" TEXT NOT NULL);
CREATE TABLE "UserData" ("Id" INTEGER NOT NULL CONSTRAINT "PK_UserData" PRIMARY KEY, "LocalUserId" TEXT NULL, "UserId" TEXT NULL, "Key" TEXT NOT NULL, "Value" TEXT NOT NULL, "Size" INTEGER NOT NULL, "Version" INTEGER NOT NULL, "UpdatedAt" TEXT NOT NULL);
CREATE TABLE "UserPermissions" ("PermissionId" INTEGER NOT NULL, "UserId" TEXT NOT NULL, CONSTRAINT "PK_UserPermissions" PRIMARY KEY ("PermissionId", "UserId"));
CREATE TABLE "Users" ("Id" TEXT NOT NULL CONSTRAINT "PK_Users" PRIMARY KEY, "Username" TEXT NOT NULL, "ServerId" TEXT NOT NULL, "ImageTag" TEXT NULL);
"""


def make_backup(path, accounts=(("u1", "admin"),), plays=3, changes=""):
    """Writes the backup to path and returns it as a string. accounts: (id,
    username) of each Jellystat account. changes: SQL run on it."""
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO LocalUsers VALUES (?, ?, '$2a$11$hash', '', '')", accounts)
    db.execute("INSERT INTO Permissions VALUES (1, 'Administrator', 'Administrator', 1)")
    db.execute("INSERT INTO Servers VALUES ('s1', 'http://jellyfin:8096', '', '', 'Jellyfin', 0, 0, '[]')")
    db.executemany("INSERT INTO Activity VALUES (?, 's1', 'Film', NULL, 'v1', 'anna', 'Web', 'Firefox', 'd', 'i', NULL, NULL, 60, "
                   "1, 'DirectPlay', '[]', NULL, 0, '2026-12-22 03:00:00', 'mkv', '192.168.1.50', 1)",
                   [(f"play-{n}",) for n in range(plays)])
    db.executemany("INSERT INTO Logs VALUES (?, NULL, 0, ?, 1.0, ?, ?)", [
        ("old", "2026-12-21 03:00:00", json.dumps(["Backup Task Complete"]), 1), ("itself", "2026-12-22 03:00:00", "[]", None)])
    db.executescript(changes)
    db.commit()
    db.close()
    return str(path)
