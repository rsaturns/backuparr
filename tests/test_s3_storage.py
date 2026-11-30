"""Cloud Storage settings, provider mapping and rclone boundaries."""
from copy import deepcopy
import json
from pathlib import Path
import re
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from backups import backup, restore_actions
from core import config_store
from destinations import destination_util, rclone_util, s3_storage


CONFIG = {"enabled": True, "provider": "aws", "bucket": "backups-test",
          "access_key_id": "example-key-id", "secret_access_key": "example-secret-value"}
BACKUP = "radarr_20260101_030000.zip"


@pytest.mark.parametrize("provider, endpoint, region, backend, expected_region, expected_endpoint", [
    ("aws", "", "", "AWS", "us-east-1", ""),
    ("aws", "https://s3.amazonaws.com", "", "AWS", "us-east-1", None),
    ("aws", "https://s3.us-east-1.amazonaws.com", "", "AWS", "us-east-1", None),
    ("aws", "https://s3-us-west-2.amazonaws.com", "us-west-2", "AWS", "us-west-2", None),
    ("aws", "https://backups-test.s3-accelerate.amazonaws.com", "", "AWS", "us-east-1", None),
    ("aws", "https://s3.dualstack.cn-north-1.amazonaws.com.cn", "cn-north-1", "AWS", "cn-north-1", None),
    ("aws", "https://ec2.us-east-1.amazonaws.com", "", "Other", "us-east-1", None),
    ("aws", "https://s3.amazonaws.com.example.test", "", "Other", "us-east-1", None),
    ("aws", "http://garage.example.test:3900", "garage", "Other", "garage", None),
    ("backblaze", "", "", "Other", "us-west-004", "https://s3.us-west-004.backblazeb2.com"),
    ("backblaze", "", "eu-central-003", "Other", "eu-central-003", "https://s3.eu-central-003.backblazeb2.com"),
    ("backblaze", "https://s3.eu-central-003.backblazeb2.com", "", "Other", "eu-central-003", None),
    ("cloudflare", "https://account.r2.cloudflarestorage.com", "", "Cloudflare", "auto", None),
    ("cloudflare", "https://account.eu.r2.cloudflarestorage.com", "", "Cloudflare", "auto", None),
    ("wasabi", "", "", "Wasabi", "us-east-1", "https://s3.wasabisys.com"),
    ("wasabi", "", "eu-central-1", "Wasabi", "eu-central-1", "https://s3.eu-central-1.wasabisys.com"),
    ("wasabi", "https://s3.eu-central-1.wasabisys.com", "", "Wasabi", "eu-central-1", None),
    ("minio", "http://minio:9000", "", "Minio", "us-east-1", None),
    ("other", "https://garage.example.test:3900", "garage", "Other", "garage", None),
])
def test_provider_roots_and_rclone_options(monkeypatch, provider, endpoint, region, backend,
                                          expected_region, expected_endpoint):
    dest = {**CONFIG, "provider": provider, "endpoint": endpoint, "region": region}
    set_remote = Mock()
    monkeypatch.setattr(rclone_util, "config_set", set_remote)
    s3_storage.sync_rclone_remote(dest, remotes={})
    name, kind, fields = set_remote.call_args.args
    root = destination_util.remote_root("s3", dest)
    assert root == f"{name}:backups-test/Backuparr"
    assert kind == "s3" and set_remote.call_args.kwargs == {"force": True}
    assert fields == {
        "provider": backend, "endpoint": endpoint if expected_endpoint is None else expected_endpoint,
        "region": expected_region, "env_auth": "false",
        "access_key_id": CONFIG["access_key_id"], "secret_access_key": CONFIG["secret_access_key"],
        "no_check_bucket": "true",
    }

    set_remote.reset_mock()
    s3_storage.sync_rclone_remote(dest, remotes={name: {"type": kind, **fields}})
    set_remote.assert_not_called()
    rotated = {**dest, "secret_access_key": "example-next-secret-value"}
    s3_storage.sync_rclone_remote(rotated, remotes={name: {"type": kind, **fields}})
    assert set_remote.call_args.args[0] == name
    assert set_remote.call_args.args[2]["secret_access_key"] == rotated["secret_access_key"]


def test_target_change_retires_only_the_old_cloud_remote(monkeypatch):
    set_remote, delete_remote = Mock(), Mock()
    monkeypatch.setattr(rclone_util, "config_set", set_remote)
    monkeypatch.setattr(rclone_util, "config_delete", delete_remote)
    old_name = s3_storage.remote_root(CONFIG).split(":", 1)[0]
    dest = {**CONFIG, "provider": "minio", "endpoint": "http://minio:9000", "prefix": "offsite/family"}
    s3_storage.sync_rclone_remote(dest, remotes={old_name: {"type": "s3"}, "my-s3": {"type": "s3"}})
    new_name = set_remote.call_args.args[0]
    assert new_name != old_name
    assert s3_storage.remote_root(dest) == f"{new_name}:backups-test/offsite/family"
    delete_remote.assert_called_once_with(old_name)

    set_remote.reset_mock()
    delete_remote.reset_mock()
    s3_storage.sync_rclone_remote({**dest, "enabled": False}, remotes={new_name: {"type": "s3"}})
    set_remote.assert_not_called()
    delete_remote.assert_called_once_with(new_name)


@pytest.mark.parametrize("edits, message", [
    ({"provider": "unknown"}, "supported storage provider"),
    ({"provider": "cloudflare"}, "endpoint URL is required"),
    ({"provider": "minio"}, "endpoint URL is required"),
    ({"provider": "other"}, "endpoint URL is required"),
    ({"provider": "wasabi", "endpoint": "http://s3.example.test"}, "S3 API endpoint URL"),
    ({"provider": "minio", "endpoint": "https://user:pass@minio.test"}, "S3 API endpoint URL"),
    ({"provider": "other", "endpoint": "https://garage.test?option=1"}, "S3 API endpoint URL"),
    ({"region": "foo/bar"}, "valid region"),
    ({"bucket": "not/a/bucket"}, "bucket name"),
    ({"bucket": "Backups-Test"}, "bucket name"),
    ({"provider": "backblaze", "bucket": "not/a/bucket"}, "bucket name"),
    ({"endpoint": "https://s3.example.test/unexpected-path"}, "S3 API endpoint URL"),
    ({"endpoint": "ftp://s3.example.test"}, "S3 API endpoint URL"),
    ({"prefix": "/backups/../other/"}, "relative path prefix"),
    ({"prefix": "/backups//other/"}, "relative path prefix"),
    ({"prefix": "/backups/\n"}, "single-line text"),
    ({"secret_access_key": "test\ninjected"}, "single-line text"),
    ({"secret_access_key": '"""starts-with-quotes'}, "can't be used in the secret access key"),
    ({"secret_access_key": '"""in-quotes"""'}, "can't be used in the secret access key"),
    ({"secret_access_key": "back`tick"}, "can't be used in the secret access key"),
    ({"secret_access_key": "%(type)s"}, "can't be used in the secret access key"),
    ({"access_key_id": '"""starts-with-quotes'}, "can't be used in the access key ID"),
    ({"access_key_id": "back`tick"}, "can't be used in the access key ID"),
])
def test_rejects_invalid_settings(authed_client, edits, message):
    result = authed_client.post("/api/config", json={"destinations": {"s3": {**CONFIG, **edits}}})
    assert result.status_code == 400
    assert message in result.get_json()["error"]


@pytest.mark.parametrize("key", ["wJalr+XUtn/FEMI=", '"quoted"', '""two', "it's#50%;[x]", "-starts-with-a-dash", "100%", "(x)s"])
def test_accepts_a_key_rclone_can_save(key):
    assert s3_storage.validation_error({**CONFIG, "access_key_id": key, "secret_access_key": key}) is None


def test_test_refuses_a_key_rclone_cannot_save(authed_client, monkeypatch):
    run = Mock()
    monkeypatch.setattr(rclone_util, "check_bucket", run)
    result = authed_client.post("/api/test-destination/s3", json={**CONFIG, "secret_access_key": "back`tick"})
    assert result.status_code == 400 and "back`tick" not in result.get_data(as_text=True)
    run.assert_not_called()


@pytest.mark.parametrize("provider, endpoint, region, valid", [
    ("other", "https://s3.example.test", "RegionOne", True),
    ("minio", "http://minio:9000", "my_region", True),
    ("aws", "https://garage.example.test", "Garage.1", True),
    # Part of the hostname these are sent to, so nothing that could change it.
    ("aws", "", "RegionOne", False),
    ("aws", "", "evil.example.test", False),
    ("backblaze", "", "evil.example.test", False),
    ("wasabi", "https://s3.wasabisys.com", "Us_East", False),
    ("other", "https://s3.example.test", "foo/bar", False),
    ("other", "https://s3.example.test", "foo bar", False),
])
def test_a_signing_region_can_be_any_name_but_a_hostname_region_cannot(provider, endpoint, region, valid):
    dest = {**CONFIG, "provider": provider, "endpoint": endpoint, "region": region}
    assert s3_storage.validation_error(dest) == (None if valid else "Cloud Storage: enter a valid region")


@pytest.mark.parametrize("edits", [
    {"bucket": "My_Bucket"}, {"endpoint": "minio:9000"}, {"region": "foo/bar"}, {"prefix": "a//b"},
    {"access_key_id": "has spaces"}, {"provider": "", "bucket": "Any Thing"},
])
def test_a_mistake_in_the_switched_off_card_does_not_stop_other_settings(authed_client, edits):
    s3 = {**CONFIG, "enabled": False, **edits}
    saved = authed_client.post("/api/config", json={"retention_days": 9, "destinations": {"s3": s3}})
    assert saved.status_code == 200
    assert config_store.load_config()["retention_days"] == 9
    # It's caught when it's switched on, and by Test.
    assert authed_client.post("/api/config", json={"destinations": {"s3": {"enabled": True}}}).status_code == 400
    assert authed_client.post("/api/test-destination/s3", json=s3).status_code == 400
    broken = authed_client.post("/api/config", json={"destinations": {"s3": {"enabled": False, "bucket": "two\nlines"}}})
    assert broken.status_code == 400


def test_an_endpoints_scheme_is_used_in_lowercase(authed_client):
    cfg = {**CONFIG, "provider": "minio", "endpoint": "Http://minio:9000"}
    assert s3_storage._options(cfg)["endpoint"] == "http://minio:9000"  # config.json edited by hand
    assert s3_storage.remote_root(cfg) == s3_storage.remote_root({**cfg, "endpoint": "http://minio:9000"})
    assert authed_client.post("/api/config", json={"destinations": {"s3": cfg}}).status_code == 200
    saved = config_store.load_config()["destinations"]["s3"]
    assert saved["endpoint"] == "http://minio:9000"
    # The same endpoint, so the saved secret stays.
    again = authed_client.post("/api/config", json={"destinations": {"s3": {"endpoint": "HTTP://minio:9000"}}})
    assert again.status_code == 200
    assert config_store.load_config()["destinations"]["s3"] == saved


@pytest.mark.parametrize("provider, endpoint, valid", [
    ("aws", "http://s3.us-east-1.amazonaws.com", False),
    ("aws", "HTTP://s3.amazonaws.com:80/", False),
    ("aws", "http://s3.amazonaws.com.", False),
    ("aws", "http://s3.cn-north-1.amazonaws.com.cn", False),
    ("other", "http://s3.us-east-1.amazonaws.com", False),
    ("aws", "https://s3.us-east-1.amazonaws.com", True),
    ("aws", "http://garage.example.test:3900", True),
    ("aws", "http://s3.amazonaws.com.example.test", True),
    ("minio", "http://minio:9000", True),
])
def test_amazons_own_endpoints_need_https(provider, endpoint, valid):
    error = s3_storage.validation_error({**CONFIG, "provider": provider, "endpoint": endpoint})
    assert error == (None if valid else "Cloud Storage: use https:// for an Amazon endpoint")


@pytest.mark.parametrize("endpoint, valid", [
    ("http://minio:9000", True), ("http://my_minio:9000", True), ("http://192.0.2.10:9000", True),
    ("http://[2001:db8::10]:9000", True), ("https://s3.example.test.", True), ("https://s3.example.test/", True),
    ("https://foo%zz", False), ("https://s3..example.test", False), ("https://s3.exa$mple.test", False),
    ("http://[fe80::1%25eth0]:9000", False), ("https://.", False),
])
def test_an_endpoint_needs_a_valid_hostname_or_address(endpoint, valid):
    error = s3_storage.validation_error({**CONFIG, "provider": "minio", "endpoint": endpoint})
    assert (error is None) == valid, error


def test_a_url_in_backticks_is_left_out_of_errors():
    cleaned = rclone_util._clean_stderr(
        "2026/11/28 23:00:00 NOTICE: Failed to lsf: endpoint rule error, Custom endpoint `https://foo%zz` was not a valid URI")
    assert cleaned == 'Failed to lsf: endpoint rule error, Custom endpoint "<url>" was not a valid URI'


@pytest.mark.parametrize("endpoint, region, expected", [
    ("https://s3.eu-west-1.amazonaws.com", "", "eu-west-1"),
    ("https://s3.dualstack.ap-southeast-2.amazonaws.com", "", "ap-southeast-2"),
    ("https://s3-us-west-2.amazonaws.com", "", "us-west-2"),
    ("https://s3-fips.us-gov-west-1.amazonaws.com", "", "us-gov-west-1"),
    ("https://s3.cn-north-1.amazonaws.com.cn", "", "cn-north-1"),
    ("https://bucket.vpce-1a2b3c4d-5e6f.s3.us-east-2.vpce.amazonaws.com", "", "us-east-2"),
    ("https://s3.eu-west-1.amazonaws.com", "eu-west-2", "eu-west-2"),  # what's entered counts
    # None in these: the default, not a bucket that looks like a region.
    ("https://s3.amazonaws.com", "", "us-east-1"),
    ("https://s3-external-1.amazonaws.com", "", "us-east-1"),
    ("https://my-bucket-1.s3.amazonaws.com", "", "us-east-1"),
    ("https://my-bucket-1.s3-accelerate.dualstack.amazonaws.com", "", "us-east-1"),
    ("https://s3.eu-west-1.amazonaws.com.example.test", "", "us-east-1"),
])
def test_an_aws_endpoints_region_is_used_unless_one_is_entered(endpoint, region, expected):
    assert s3_storage._options({**CONFIG, "endpoint": endpoint, "region": region})["region"] == expected


def test_phone_keyboards_leave_the_text_fields_as_typed(authed_client):
    page = authed_client.get("/").get_data(as_text=True)
    for field in ("endpoint", "region", "bucket", "prefix", "access_key_id"):
        tag = re.search(rf'<input type="text" class="d-field" data-field="{field}"[^>]*>', page)[0]
        assert 'autocapitalize="none"' in tag and 'spellcheck="false"' in tag, tag


def test_old_config_loads_with_cloud_storage_disabled(authed_client):
    Path(config_store.CONFIG_PATH).write_text(json.dumps({"destinations": {"local": {"enabled": True}}}))
    cfg = authed_client.get("/api/config").get_json()["destinations"]
    assert cfg["local"]["enabled"] is True
    assert cfg["s3"]["enabled"] is False and cfg["s3"]["has_secret_access_key"] is False


def test_save_encrypts_credentials_and_keeps_an_omitted_secret(authed_client):
    def save(edits):
        return authed_client.post("/api/config", json={"destinations": {"s3": edits}})

    assert save(CONFIG).status_code == 200
    stored = Path(config_store.CONFIG_PATH).read_text()
    assert CONFIG["access_key_id"] not in stored and CONFIG["secret_access_key"] not in stored
    public = authed_client.get("/api/config").get_json()["destinations"]["s3"]
    assert public["has_secret_access_key"] is True and "secret_access_key" not in public

    assert save({"retention_days": 30}).status_code == 200
    assert config_store.load_config()["destinations"]["s3"]["secret_access_key"] == CONFIG["secret_access_key"]
    for change in ({"provider": "minio", "endpoint": "http://minio:9000"},
                   {"endpoint": "https://s3.example.test"}):
        result = save(change)
        assert result.status_code == 400
        assert "secret access key" in result.get_json()["error"]
    saved = config_store.load_config()["destinations"]["s3"]
    assert saved["provider"] == "aws" and saved["endpoint"] == ""


def test_connection_test_uses_unsaved_details_without_saving_them(authed_client, monkeypatch):
    check = Mock()
    monkeypatch.setattr(rclone_util, "check_bucket", check)
    endpoint = "http://garage.example.test:3900"
    result = authed_client.post("/api/test-destination/s3", json={**CONFIG, "endpoint": endpoint, "prefix": " /try/this/ "})
    assert result.status_code == 200
    assert result.get_json() == {"ok": True, "message": "can list backups-test/try/this"}
    assert check.call_args.args[0] == "backuparr_s3_test:backups-test/try/this"
    assert check.call_args.args[1]["endpoint"] == endpoint
    assert check.call_args.args[1]["provider"] == "Other"
    assert config_store.load_config()["destinations"]["s3"]["enabled"] is False
    assert config_store.load_config()["destinations"]["s3"]["secret_access_key"] == ""


def test_backblaze_accepts_bucket_name_as_displayed_and_uses_default_location(authed_client, monkeypatch):
    check = Mock()
    monkeypatch.setattr(rclone_util, "check_bucket", check)
    cfg = {**CONFIG, "provider": "backblaze", "bucket": "My-Backup-Bucket", "endpoint": "", "region": ""}

    tested = authed_client.post("/api/test-destination/s3", json=cfg)
    assert tested.get_json() == {"ok": True, "message": "can list my-backup-bucket/Backuparr"}
    root, fields = check.call_args.args
    assert root == "backuparr_s3_test:my-backup-bucket/Backuparr"
    assert fields["endpoint"] == "https://s3.us-west-004.backblazeb2.com"
    assert fields["region"] == "us-west-004"
    assert authed_client.post("/api/config", json={"destinations": {"s3": cfg}}).status_code == 200
    saved = config_store.load_config()["destinations"]["s3"]
    assert saved["bucket"] == "my-backup-bucket"
    assert destination_util.remote_root("s3", saved).endswith(":my-backup-bucket/Backuparr")

    new_region = {"region": "eu-central-003"}
    tested = authed_client.post("/api/test-destination/s3", json=new_region)
    assert tested.status_code == 400
    assert "secret access key" in tested.get_json()["message"]
    assert authed_client.post("/api/config", json={"destinations": {"s3": new_region}}).status_code == 400
    assert config_store.load_config()["destinations"]["s3"] == saved


def test_bucket_test_does_not_put_secrets_in_argv_or_errors(monkeypatch):
    key, secret = CONFIG["access_key_id"], CONFIG["secret_access_key"]
    run = Mock(return_value=CompletedProcess([], 1, "", f"rejected {key}/{secret}"))
    monkeypatch.setattr(rclone_util.subprocess, "run", run)

    with pytest.raises(rclone_util.RcloneError) as error:
        s3_storage.test_connection(CONFIG)

    args = run.call_args.args[0]
    env = run.call_args.kwargs["env"]
    assert args == ["rclone", "lsf", "--max-depth", "1", "--retries", "1", "--low-level-retries", "1",
                    "--contimeout", "15s", "backuparr_s3_test:backups-test/Backuparr/"]
    assert run.call_args.kwargs["timeout"] == 120
    assert env["RCLONE_CONFIG_BACKUPARR_S3_TEST_TYPE"] == "s3"
    assert env["RCLONE_CONFIG_BACKUPARR_S3_TEST_SECRET_ACCESS_KEY"] == secret
    assert key not in str(error.value) and secret not in str(error.value)
    assert error.value.detail == "rejected ***/***"


def test_an_unreachable_endpoint_is_reported_without_its_url(monkeypatch):
    stderr = ('2026/11/28 23:00:42 NOTICE: Failed to lsf with 2 errors: last error was: error in ListJSON: operation '
              'error S3: ListObjects, request send failed, Get "http://minio.example.test:9999/backups-test?'
              'delimiter=%2F&max-keys=1000&prefix=": dial tcp 192.0.2.10:9999: connect: connection refused')
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=CompletedProcess([], 1, "", stderr)))

    with pytest.raises(rclone_util.RcloneError) as error:
        s3_storage.test_connection({**CONFIG, "provider": "minio", "endpoint": "http://minio.example.test:9999"})

    assert error.value.detail.endswith("connection refused")
    assert "http://" not in error.value.detail and "http://" not in str(error.value)


NOT_FOUND = CompletedProcess([], 3, "", "2026/11/28 23:00:00 NOTICE: Failed to lsjson: error in ListJSON: directory not found")


def test_a_missing_bucket_is_an_error_not_an_empty_destination(monkeypatch):
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=NOT_FOUND))
    root = s3_storage.remote_root(CONFIG)
    for listing in (lambda: rclone_util.lsjson(root, recursive=True), lambda: rclone_util.lsf(f"{root}/radarr")):
        with pytest.raises(rclone_util.RcloneError) as error:
            listing()
        assert error.value.detail.startswith("the bucket wasn't found")
    # Elsewhere the folder just isn't there yet.
    assert rclone_util.lsjson("dropbox:Backuparr", recursive=True) == []
    assert rclone_util.lsf("/config/backuparr/backups/radarr") == []


def test_a_key_id_inside_the_secret_leaves_none_of_it_showing(monkeypatch):
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=CompletedProcess([], 1, "", "no: minio123")))
    with pytest.raises(rclone_util.RcloneError) as error:
        rclone_util.config_set("backuparr-s3-test", "s3", {"access_key_id": "minio", "secret_access_key": "minio123"}, force=True)
    assert "123" not in str(error.value) and error.value.detail == "no: ***"


@pytest.mark.parametrize("command", [
    lambda root: rclone_util.lsjson(root, recursive=True),
    lambda root: rclone_util.lsf(f"{root}/radarr"),
    lambda root: rclone_util.copyto("/tmp/backup.zip", f"{root}/radarr/backup.zip"),
    lambda root: rclone_util.copyto(f"{root}/radarr/backup.zip", "/tmp/backup.zip"),
    lambda root: rclone_util.delete_file(f"{root}/radarr/backup.zip"),
])
def test_no_command_shows_a_key_the_server_names(monkeypatch, command):
    root = s3_storage.remote_root({**CONFIG, "access_key_id": "GK31c2f218a2e44f485b94239e"})
    stderr = "2026/11/28 23:00:00 ERROR : api error AccessDenied: Forbidden: No such key: GK31c2f218a2e44f485b94239e"
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=CompletedProcess([], 1, "", stderr)))
    with pytest.raises(rclone_util.RcloneError) as error:
        command(root)
    assert error.value.detail.endswith("No such key: ***")
    assert "GK31c2" not in str(error.value)


def test_keys_saved_during_a_run_are_hidden_in_its_errors(monkeypatch):
    root = s3_storage.remote_root(CONFIG)  # the run's, from before the new keys
    new = {**CONFIG, "access_key_id": "GKnew31c2f218a2e44f48", "secret_access_key": "new-secret-value"}
    stderr = "2026/11/28 23:00:00 ERROR : No such key: GKnew31c2f218a2e44f48/new-secret-value"
    failed = []

    def set_remote(name, *args, **kwargs):
        # From here the run's next command uses them.
        monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=CompletedProcess([], 1, "", stderr)))
        with pytest.raises(rclone_util.RcloneError) as error:
            rclone_util.copyto("/tmp/backup.zip", f"{root}/radarr/backup.zip")
        failed.append((name, error.value))
    monkeypatch.setattr(rclone_util, "config_set", set_remote)

    s3_storage.sync_rclone_remote(new, remotes={})

    [(name, error)] = failed
    assert root.startswith(f"{name}:")  # the same remote
    assert error.detail == "No such key: ***/***" and "GKnew" not in str(error)


@pytest.mark.parametrize("command", [
    lambda root: rclone_util.lsjson(root, recursive=True),
    lambda root: rclone_util.lsf(f"{root}/radarr"),
    lambda root: rclone_util.copyto("/tmp/backup.zip", f"{root}/radarr/backup.zip"),
    lambda root: rclone_util.copyto(f"{root}/radarr/backup.zip", __file__),  # a file that's there
    lambda root: rclone_util.delete_file(f"{root}/radarr/backup.zip"),
])
def test_a_server_that_is_down_does_not_hold_up_a_command_for_long(monkeypatch, command):
    run = Mock(return_value=CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    command(s3_storage.remote_root(CONFIG))
    args = run.call_args.args[0]
    assert args[2:6] == ["--low-level-retries", "3", "--contimeout", "15s"]
    # A copy goes in pieces, so a connection that drops doesn't start it
    # again. An upload's retries are Backuparr's own (below).
    if args[1] == "copyto":
        retries = ["--retries", "1", "--checksum"] if args[-1].startswith(rclone_util.S3_REMOTE_PREFIX) else []
        assert args[6:-2] == ["--s3-upload-cutoff", "16Mi", "--multi-thread-cutoff", "16Mi",
                              "--multi-thread-chunk-size", "8Mi", *retries]
    # rclone's wait also comes after the last try, and when the key is refused.
    assert "--retries-sleep" not in args
    # Every other destination keeps rclone's own.
    for root in ("gdrive:", "dropbox:Backuparr", "/config/backuparr/backups"):
        command(root)
        assert not {"--low-level-retries", "--contimeout", "--retries", "--checksum",
                    "--multi-thread-cutoff"} & {*run.call_args.args[0]}


# rclone 1.76.0's own errors.
NO_ANSWER = 'operation error S3: HeadObject, exceeded maximum number of attempts, 3, https response error StatusCode: 0, RequestID: , HostID: , request send failed, Head "http://s3.example.test/x": '
ANSWER = "operation error S3: PutObject, https response error StatusCode: {}, RequestID: , HostID: , api error {}: test"


@pytest.mark.parametrize("error, waits", [
    (NO_ANSWER + "dial tcp 192.0.2.1:9000: connect: connection refused", [30, 30]),
    (NO_ANSWER + "dial tcp: lookup s3.example.test on 127.0.0.11:53: no such host", [30, 30]),
    (NO_ANSWER + "EOF", [30, 30]),
    (ANSWER.format(503, "SlowDown"), [30, 30]),
    ("multi-thread copy: failed to open chunk writer: create multipart upload failed: "
     + ANSWER.format(500, "InternalError"), [30, 30]),
    *[(ANSWER.format(code, "Error"), [30, 30]) for code in (408, 429, 502, 504, 521, 530)],
    (ANSWER.format(404, "NotFound"), [30, 30]),  # from a proxy
    (ANSWER.format(404, "NoSuchBucket"), []),
    (NO_ANSWER + "tls: failed to verify certificate: x509: certificate signed by unknown authority", []),
    (ANSWER.format(401, "Unauthorized"), []),
    (ANSWER.format(403, "AccessDenied"), []),
    (ANSWER.format(400, "InvalidRequest"), []),
    (ANSWER.format(507, "XMinioStorageFull"), []),
    ("didn't find section in config file", []),  # S3's target was changed during the run
    ("directory not found", []),
])
def test_an_upload_waits_only_for_a_server_that_is_down(monkeypatch, error, waits):
    failed = CompletedProcess([], 1, "", f"2026/01/01 03:00:00 NOTICE: Failed to copyto: {error}\n")
    run, sleep = Mock(return_value=failed), Mock()
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    monkeypatch.setattr("time.sleep", sleep)

    def copy(source, target):
        run.reset_mock(), sleep.reset_mock()
        with pytest.raises(rclone_util.RcloneError):
            rclone_util.copyto(source, target)
        return run.call_count, [call.args[0] for call in sleep.call_args_list]

    remote = f"{s3_storage.remote_root(CONFIG)}/radarr/{BACKUP}"
    assert copy("/tmp/backup.zip", remote) == (3, waits)
    # rclone makes every other copy's retries, with no wait. A web request
    # makes most downloads.
    assert copy(remote, "/tmp/backup.zip") == (1, [])
    assert copy("/tmp/backup.zip", f"gdrive:radarr/{BACKUP}") == (1, [])


def test_an_upload_works_once_the_server_is_back(monkeypatch):
    down = CompletedProcess([], 1, "", f"Failed to copyto: {NO_ANSWER}EOF")
    run, sleep = Mock(side_effect=[down, CompletedProcess([], 0, "", "")]), Mock()
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    monkeypatch.setattr("time.sleep", sleep)
    rclone_util.copyto("/tmp/backup.zip", f"{s3_storage.remote_root(CONFIG)}/radarr/{BACKUP}")
    assert run.call_count == 2
    sleep.assert_called_once_with(30)


CHECK_FAILED = 'Failed to copyto: corrupted on transfer: md5 hashes differ src({}) "63a69839f0c5b753349e8970c591aefc" vs dst({}) "b058492e119807bb1b3d9d12ef9214f3"'
LOCAL, BUCKET = "Local file system at /tmp", "S3 bucket backups path Backuparr/radarr"


@pytest.mark.parametrize("error", [
    CHECK_FAILED.format(LOCAL, BUCKET),  # and the key couldn't delete the file
    f"Failed to copyto: {NO_ANSWER}EOF",  # after the file was stored, so it wasn't checked
])
def test_every_try_of_an_upload_compares_checksums(monkeypatch, error):
    # By size and date, the next try would skip the file that's there and exit 0.
    run = Mock(return_value=CompletedProcess([], 1, "", error))
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    monkeypatch.setattr("time.sleep", Mock())
    with pytest.raises(rclone_util.RcloneError):
        rclone_util.copyto("/tmp/backup.zip", f"{s3_storage.remote_root(CONFIG)}/radarr/{BACKUP}")
    assert ["--checksum" in call.args[0] for call in run.call_args_list] == [True, True, True]


@pytest.mark.parametrize("source, target, hinted", [
    (LOCAL, BUCKET, True),
    (BUCKET, LOCAL, True),
    (LOCAL, "Google drive root 'radarr'", False),
])
def test_a_failed_check_says_what_to_do_about_kms_only_on_s3(monkeypatch, source, target, hinted):
    failed = CompletedProcess([], 1, "", CHECK_FAILED.format(source, target))
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=failed))
    with pytest.raises(rclone_util.RcloneError) as error:
        rclone_util.copyto("a.zip", "b.zip")
    hint = " (if the bucket uses KMS encryption, change its default encryption to SSE-S3)"
    assert error.value.detail == failed.stderr + (hint if hinted else "")


def test_a_download_of_a_backup_that_is_gone_fails(tmp_path, monkeypatch):
    # rclone 1.76.0 exits 0 and makes no file.
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=CompletedProcess([], 0, "", "")))
    source, target = f"{s3_storage.remote_root(CONFIG)}/radarr/{BACKUP}", tmp_path / BACKUP
    with pytest.raises(rclone_util.RcloneError) as error:
        rclone_util.copyto(source, str(target))
    assert error.value.detail == f"{BACKUP} isn't in Cloud Storage any more"
    target.write_bytes(b"backup")
    rclone_util.copyto(source, str(target))
    rclone_util.copyto(str(tmp_path / "upload.zip"), source)  # only a download is checked


def test_download_and_restore_say_the_backup_is_gone(authed_client, monkeypatch):
    assert authed_client.post("/api/config", json={"destinations": {"s3": CONFIG}}).status_code == 200
    monkeypatch.setattr(rclone_util, "_run", Mock(return_value=""))
    download = authed_client.get(f"/api/history/s3/radarr/{BACKUP}/download")
    assert download.status_code == 500
    assert download.get_json()["error"] == f"{BACKUP} isn't in Cloud Storage any more"
    with pytest.raises(rclone_util.RcloneError) as error:
        restore_actions.fetch_backup(s3_storage.remote_root(CONFIG), "radarr", BACKUP)
    assert error.value.detail == f"{BACKUP} isn't in Cloud Storage any more"


def test_listings_make_no_request_per_backup(monkeypatch):
    run = Mock(return_value=CompletedProcess([], 0, "[]", ""))
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    root = s3_storage.remote_root(CONFIG)
    rclone_util.lsjson(root, recursive=True, include=["/radarr/*"])
    assert run.call_args.args[0] == ["rclone", "lsjson", "--low-level-retries", "3", "--contimeout", "15s", "--recursive",
                                     "--use-server-modtime", "--no-mimetype", "--include", "/radarr/*", f"{root}/"]
    rclone_util.lsjson("gdrive:", recursive=True)
    assert run.call_args.args[0] == ["rclone", "lsjson", "--recursive", "gdrive:"]


def test_a_listing_says_its_path_is_a_folder(monkeypatch):
    run = Mock(return_value=CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    root = s3_storage.remote_root(CONFIG)
    for folder in (f"{root}/radarr", f"{root}/radarr/"):
        rclone_util.lsf(folder)
        assert run.call_args.args[0][-1] == f"{root}/radarr/"
    rclone_util.lsf("dropbox:Backuparr/radarr")
    assert run.call_args.args[0][-1] == "dropbox:Backuparr/radarr"


def test_test_says_the_bucket_was_not_found(monkeypatch):
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=NOT_FOUND))
    with pytest.raises(rclone_util.RcloneError) as error:
        s3_storage.test_connection(CONFIG)
    assert error.value.detail == "the bucket wasn't found - check its name, endpoint and region"


def test_retention_keeps_the_records_when_the_bucket_is_missing(monkeypatch):
    monkeypatch.setattr(rclone_util.subprocess, "run", Mock(return_value=NOT_FOUND))
    reconcile, delete = Mock(), Mock()
    monkeypatch.setattr(backup.manifest, "reconcile", reconcile)
    monkeypatch.setattr(rclone_util, "delete_file", delete)
    backup.apply_retention(s3_storage.remote_root(CONFIG), 7, dest_id="s3")
    reconcile.assert_not_called()
    delete.assert_not_called()


@pytest.mark.parametrize("listing, error", [
    ("radarr_20260102_030000.zip\n", None),  # really gone
    ("", None),  # it was its folder's last backup
    (rclone_util.RcloneError("lsf failed", "directory not found", 3), "the bucket wasn't found"),  # or a proxy's 404
    (rclone_util.RcloneError("lsf failed", "connection refused", 1), "connection refused"),
    (f"{BACKUP}\n", "object not found"),  # still there
])
def test_bulk_delete_keeps_the_record_unless_the_backup_is_really_gone(authed_client, monkeypatch, listing, error):
    assert authed_client.post("/api/config", json={"destinations": {"s3": CONFIG}}).status_code == 200
    root = s3_storage.remote_root(CONFIG)
    backup.manifest.record("radarr", BACKUP, ["s3"], app_version="5.1", sha256="0" * 64, size=1, backuparr_version="3.5.0")
    calls = []

    def run(args, **kwargs):
        calls.append((args[0], args[-1]))
        if args[0] == "deletefile":
            raise rclone_util.RcloneError("deletefile failed", "Failed to deletefile: object not found", 4)
        if isinstance(listing, Exception):
            raise listing
        return listing
    monkeypatch.setattr(rclone_util, "_run", run)

    body = authed_client.post("/api/history/s3/delete", json={"backups": [{"app": "radarr", "file": BACKUP}]}).get_json()

    assert calls == [("deletefile", f"{root}/radarr/{BACKUP}"), ("lsf", f"{root}/radarr/")]
    if error is None:
        assert body == {"deleted": [{"app": "radarr", "file": BACKUP}], "failed": []}
        assert backup.manifest.get("radarr", BACKUP) is None
    else:
        assert body["deleted"] == [] and error in body["failed"][0]["error"]
        assert backup.manifest.get("radarr", BACKUP) is not None


def test_cloud_storage_space_is_unknown_without_calling_about(authed_client, monkeypatch):
    assert authed_client.post("/api/config", json={"destinations": {"s3": CONFIG}}).status_code == 200
    about = Mock()
    monkeypatch.setattr(rclone_util, "about", about)
    result = authed_client.get("/api/storage/s3/space")
    assert result.status_code == 200 and result.get_json() == {"total": None, "free": None}
    about.assert_not_called()


@pytest.mark.parametrize("pasted, saved, target", [
    (" /offsite/backups/ ", "offsite/backups", "offsite/backups"),
    ("/", "", "Backuparr"),
    (" existing folder ", "existing folder", "existing folder"),
    ("server 1/my backups", "server 1/my backups", "server 1/my backups"),
])
def test_pasted_prefix_is_saved_and_resolved_consistently(authed_client, pasted, saved, target):
    settings = {**CONFIG, "prefix": pasted}
    response = authed_client.post("/api/config", json={"destinations": {"s3": settings}})
    assert response.status_code == 200
    actual = config_store.load_config()["destinations"]["s3"]
    assert actual["prefix"] == saved
    assert s3_storage.remote_root(actual) == s3_storage.remote_root(settings)
    assert s3_storage.backup_target(actual) == f"backups-test/{target}"


def test_cloud_backup_run_uploads_and_applies_retention_in_the_same_prefix(tmp_path, monkeypatch):
    cfg = deepcopy(config_store.DEFAULTS)
    cfg["self_backup"] = False
    cfg["apps"]["radarr"].update(enabled=True, url="http://radarr.example.test", api_key="fixture", encrypt=False)
    cfg["destinations"]["local"]["enabled"] = False
    dest = {**CONFIG, "endpoint": "https://s3.example.test", "prefix": "/offsite/backups/", "retention_days": 1}
    cfg["destinations"]["s3"].update(dest)
    root = s3_storage.remote_root(dest)
    assert root.endswith(":backups-test/offsite/backups")

    archive = tmp_path / "backup.zip"
    archive.write_bytes(b"new backup")
    app = Mock()
    app.backup.return_value = archive
    app.app_version.return_value = "6.4.0"
    monkeypatch.setattr(backup, "build_app", lambda name, app_cfg: app)

    expired = f"{root}/radarr/radarr_20000101_120000.zip"
    unrelated = f"{root}/radarr/notes.txt"
    objects = {expired: b"expired backup", unrelated: b"keep me"}

    def copy_file(source, key):
        objects[key] = Path(source).read_bytes()

    def list_files(prefix, **kwargs):
        return [{"Path": key.removeprefix(prefix + "/")} for key in objects if key.startswith(prefix + "/")]

    monkeypatch.setattr(rclone_util, "config_dump", lambda: {})
    monkeypatch.setattr(rclone_util, "config_set", Mock())
    monkeypatch.setattr(rclone_util, "copyto", copy_file)
    monkeypatch.setattr(rclone_util, "lsjson", list_files)
    monkeypatch.setattr(rclone_util, "delete_file", objects.pop)

    assert backup.run_backup(cfg, only="radarr") == (["radarr"], [])
    assert expired not in objects and objects.pop(unrelated) == b"keep me"
    (uploaded, content), = objects.items()
    assert uploaded.startswith(f"{root}/radarr/radarr_") and uploaded.endswith(".zip")
    assert content == b"new backup"
