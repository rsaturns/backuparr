"""Tests for config_store.load_config()/save_config() round-trip,
including that fields in _secret_fields() are actually encrypted at rest
and correctly decrypted back on load."""
import copy
import os

import pytest

from conftest import io_error_once
from core import config_store, secrets_crypto


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.delenv("BACKUPARR_SECRETS_KEY", raising=False)
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    yield
    monkeypatch.setattr(secrets_crypto, "_fernet", None)


def test_load_config_creates_defaults_when_missing():
    assert not os.path.exists(config_store.CONFIG_PATH)

    cfg = config_store.load_config()

    assert os.path.exists(config_store.CONFIG_PATH)
    assert cfg["retention_days"] == config_store.DEFAULTS["retention_days"]
    assert cfg["cron_schedule"] == config_store.DEFAULTS["cron_schedule"]
    assert cfg["apps"]["radarr"] == config_store.DEFAULT_APP
    assert cfg["destinations"]["local"] == config_store.DEFAULT_DEST["local"]


def test_a_config_that_cant_be_read_for_a_moment_isnt_replaced(monkeypatch):
    cfg = config_store.load_config()
    cfg["apps"]["radarr"].update(enabled=True, url="http://radarr:7878", api_key="the key")
    config_store.save_config(cfg)
    with monkeypatch.context() as patch:
        io_error_once(patch, config_store.CONFIG_PATH)
        with pytest.raises(OSError):
            config_store.load_config()
    assert config_store.load_config()["apps"]["radarr"]["api_key"] == "the key"


def test_save_and_load_roundtrip_plain_and_encrypted_fields():
    cfg = config_store.load_config()
    cfg["retention_days"] = 30
    cfg["apps"]["radarr"]["enabled"] = True
    cfg["apps"]["radarr"]["url"] = "http://radarr:7878"
    cfg["apps"]["radarr"]["api_key"] = "plain-radarr-key"
    config_store.save_config(cfg)

    reloaded = config_store.load_config()

    # Plain field.
    assert reloaded["retention_days"] == 30
    assert reloaded["apps"]["radarr"]["enabled"] is True
    assert reloaded["apps"]["radarr"]["url"] == "http://radarr:7878"
    # Field that gets encrypted at rest (config_store._secret_fields()).
    assert reloaded["apps"]["radarr"]["api_key"] == "plain-radarr-key"

    # Confirm it's genuinely encrypted on disk, not just round-tripped in
    # memory.
    with open(config_store.CONFIG_PATH) as f:
        raw_on_disk = f.read()
    assert "plain-radarr-key" not in raw_on_disk
    assert secrets_crypto.PREFIX in raw_on_disk


def test_nzbget_password_is_encrypted_at_rest_and_a_config_from_before_it_loads():
    import json

    with open(config_store.CONFIG_PATH, "w") as f:
        json.dump({"apps": {"radarr": {"enabled": False}}}, f)
    cfg = config_store.load_config()
    assert cfg["apps"]["nzbget"]["password"] == ""

    cfg["apps"]["nzbget"].update(enabled=True, url="http://nzbget:6789", username="nzbget", password="plain-nzbget-pass")
    config_store.save_config(cfg)
    assert config_store.load_config()["apps"]["nzbget"]["password"] == "plain-nzbget-pass"
    with open(config_store.CONFIG_PATH) as f:
        assert "plain-nzbget-pass" not in f.read()


@pytest.mark.parametrize("instance_id", ["radarr", "radarr-4k", "sonarr", "lidarr", "whisparr", "prowlarr"])
def test_servarr_login_password_is_encrypted_at_rest(instance_id):
    cfg = config_store.load_config()
    cfg["apps"].setdefault(instance_id, dict(config_store.DEFAULT_INSTANCE))
    cfg["apps"][instance_id].update(enabled=True, url="http://app", api_key="k", username="admin", password="plain-web-pass")
    config_store.save_config(cfg)
    assert config_store.load_config()["apps"][instance_id]["password"] == "plain-web-pass"
    with open(config_store.CONFIG_PATH) as f:
        assert "plain-web-pass" not in f.read()


def test_a_config_saved_before_dropbox_existed_loads_with_an_empty_token():
    import json

    with open(config_store.CONFIG_PATH, "w") as f:
        json.dump({"destinations": {"dropbox": {"enabled": False}}}, f)

    cfg = config_store.load_config()

    assert cfg["destinations"]["dropbox"] == {"enabled": False, "token": "", "retention_days": None}
    assert config_store.enabled_destinations(cfg) == ["local"]


def test_dropbox_token_is_encrypted_at_rest():
    cfg = config_store.load_config()
    cfg["destinations"]["dropbox"].update(enabled=True, token="plain-dropbox-token")
    config_store.save_config(cfg)

    with open(config_store.CONFIG_PATH) as f:
        assert "plain-dropbox-token" not in f.read()
    reloaded = config_store.load_config()
    assert reloaded["destinations"]["dropbox"]["token"] == "plain-dropbox-token"
    assert config_store.enabled_destinations(reloaded) == ["local", "dropbox"]


@pytest.mark.parametrize("content", ["{not json", "", "[1, 2]", '"text"'])
def test_an_unusable_config_file_raises_a_message_that_says_what_to_do(content):
    with open(config_store.CONFIG_PATH, "w") as f:
        f.write(content)
    with pytest.raises(config_store.ConfigError) as caught:
        config_store.load_config()
    message = str(caught.value)
    assert config_store.CONFIG_PATH in message and "delete the file to start over" in message


def _set_key(monkeypatch, key):
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    if key:
        monkeypatch.setenv("BACKUPARR_SECRETS_KEY", key)
    else:
        monkeypatch.delenv("BACKUPARR_SECRETS_KEY", raising=False)


def test_a_save_under_the_wrong_key_keeps_secrets_it_cant_read(monkeypatch, caplog):
    cfg = config_store.load_config()
    cfg["apps"]["radarr"]["api_key"] = "real-radarr-key"
    cfg["apps"]["nzbget"]["password"] = "real-nzbget-pass"
    cfg["request_headers"] = [{"name": "X-Proxy-Token", "value": "real-token"}]
    config_store.save_config(cfg)

    # The key is wrong for a while (say, a mistyped BACKUPARR_SECRETS_KEY) and
    # someone saves a setting: the secrets load blank but must not be erased.
    _set_key(monkeypatch, "A" * 43 + "=")
    cfg = config_store.load_config()
    assert cfg["apps"]["radarr"]["api_key"] == ""
    cfg["retention_days"] = 9
    cfg["apps"]["sonarr"]["api_key"] = "typed-under-the-new-key"
    config_store.save_config(cfg)
    assert "kept 3 stored secret(s)" in caplog.text

    _set_key(monkeypatch, None)  # The original key is back.
    cfg = config_store.load_config()
    assert cfg["apps"]["radarr"]["api_key"] == "real-radarr-key"
    assert cfg["apps"]["nzbget"]["password"] == "real-nzbget-pass"
    assert cfg["request_headers"][0]["value"] == "real-token"
    assert cfg["retention_days"] == 9
    # Written under the other key, so the original key can't read it.
    assert cfg["apps"]["sonarr"]["api_key"] == ""


def test_a_value_entered_under_the_new_key_replaces_the_unreadable_one(monkeypatch):
    cfg = config_store.load_config()
    cfg["apps"]["radarr"]["api_key"] = "old-key"
    config_store.save_config(cfg)
    _set_key(monkeypatch, "A" * 43 + "=")
    cfg = config_store.load_config()
    cfg["apps"]["radarr"]["api_key"] = "re-entered-key"
    config_store.save_config(cfg)
    assert config_store.load_config()["apps"]["radarr"]["api_key"] == "re-entered-key"


def test_clearing_a_readable_secret_still_clears_it():
    cfg = config_store.load_config()
    cfg["apps"]["radarr"]["api_key"] = "some-key"
    config_store.save_config(cfg)
    cfg = config_store.load_config()
    cfg["apps"]["radarr"]["api_key"] = ""
    config_store.save_config(cfg)
    assert config_store.load_config()["apps"]["radarr"]["api_key"] == ""


def test_a_replaced_header_row_doesnt_inherit_an_unreadable_value(monkeypatch):
    cfg = config_store.load_config()
    cfg["request_headers"] = [{"name": "X-Old", "value": "old-secret"}]
    config_store.save_config(cfg)
    _set_key(monkeypatch, "A" * 43 + "=")
    cfg = config_store.load_config()
    cfg["request_headers"] = [{"name": "X-New", "value": ""}]
    config_store.save_config(cfg)
    _set_key(monkeypatch, None)
    assert config_store.load_config()["request_headers"] == [{"name": "X-New", "value": ""}]


def test_every_app_has_a_driver_built_from_its_meta():
    from backups import backup
    assert set(backup.DRIVERS) == set(config_store.APP_NAMES)
    for meta in config_store.APP_META:
        cfg = {"url": "http://app.example", "api_key": "key", **{f["name"]: "x" for f in meta["extra_fields"]}}
        driver = backup.build_app(meta["id"], cfg)
        assert isinstance(driver, backup.DRIVERS[meta["id"]])


def test_two_changes_at_once_dont_undo_each_other():
    # A Settings save beside the first start's self-backup recording itself:
    # each loads, changes and saves, and without the lock the later save
    # would bring back the config from before the other's change.
    import threading
    import time
    config_store.load_config()
    first_in = threading.Event()

    def slow():
        with config_store.editing_config() as cfg:
            first_in.set()
            time.sleep(0.2)
            cfg["ha_enabled"] = True

    def quick():
        first_in.wait(5)
        with config_store.editing_config() as cfg:
            cfg["https_only"] = True

    threads = [threading.Thread(target=slow), threading.Thread(target=quick)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    cfg = config_store.load_config()
    assert cfg["ha_enabled"] is True and cfg["https_only"] is True


def test_a_change_that_raises_isnt_saved():
    config_store.load_config()
    with pytest.raises(RuntimeError):
        with config_store.editing_config() as cfg:
            cfg["https_only"] = True
            raise RuntimeError("stop")
    assert config_store.load_config().get("https_only") is not True


def test_a_stored_setting_is_read_without_decrypting(monkeypatch):
    config_store.load_config()
    with config_store.editing_config() as cfg:
        cfg["https_only"] = True
    monkeypatch.setattr(secrets_crypto, "decrypt", lambda value: pytest.fail("decrypted"))
    assert config_store.stored_setting("https_only") is True
    assert config_store.stored_setting("not-a-setting") is None


def test_a_stored_setting_of_a_missing_or_broken_config(tmp_path):
    if os.path.exists(config_store.CONFIG_PATH):
        os.remove(config_store.CONFIG_PATH)
    assert config_store.stored_setting("https_only") is None  # and nothing made
    assert not os.path.exists(config_store.CONFIG_PATH)
    with open(config_store.CONFIG_PATH, "w") as f:
        f.write("{not json")
    with pytest.raises(config_store.ConfigError, match="isn't valid JSON"):
        config_store.stored_setting("https_only")


@pytest.mark.parametrize("value, on", [(True, True), (None, True), ("yes", True), (False, False)])
def test_self_backup_is_on_unless_turned_off(value, on):
    cfg = copy.deepcopy(config_store.DEFAULTS)
    cfg["self_backup"] = value
    assert config_store.self_backup_on(cfg) is on
    del cfg["self_backup"]
    assert config_store.self_backup_on(cfg) is True


def test_a_full_run_backs_up_the_enabled_apps_then_backuparr():
    cfg = copy.deepcopy(config_store.DEFAULTS)
    cfg["apps"]["sonarr"]["enabled"] = cfg["apps"]["radarr"]["enabled"] = True
    cfg["apps"]["radarr-4k"] = {**cfg["apps"]["radarr"], "name": "4K"}
    assert config_store.run_app_ids(cfg) == ["radarr", "radarr-4k", "sonarr", "backuparr"]
    cfg["self_backup"] = False
    assert config_store.run_app_ids(cfg) == ["radarr", "radarr-4k", "sonarr"]


# ---- fields and restore steps for one kind of backup (#294) -------------------

FIELDS = [
    {"name": "method", "type": "select", "default": "folders",
     "choices": [{"value": "folders", "label": "Folders"}, {"value": "api", "label": "API"}]},
    {"name": "work_dir", "label": "Work folder", "required": True, "show_if": [{"method": ["folders"]}]},
    {"name": "username", "label": "Username", "required": True},
]


def test_a_field_with_show_if_is_shown_only_while_one_condition_holds():
    work, user = FIELDS[1], FIELDS[2]
    assert config_store.field_shown(FIELDS, user, {"method": "api"})
    assert config_store.field_shown(FIELDS, work, {"method": "folders"})
    assert config_store.field_shown(FIELDS, work, {})  # unset: the method's default
    assert config_store.field_shown(FIELDS, work, {"method": ""})
    assert not config_store.field_shown(FIELDS, work, {"method": "api"})


def test_an_app_with_two_kinds_of_backup_gets_each_ones_warning_and_steps(monkeypatch):
    meta = {"restore_warning": [{"files": r"\.zip(\.enc)?$", "lead": "Stop it first", "text": "a"},
                                {"files": r"\.json(\.enc)?$", "lead": "Replaces its settings", "text": "b"}],
            "manual_restore": {"alongside_restore": True, "files": r"\.zip(\.enc)?$", "docs": "x", "steps": []}}
    monkeypatch.setattr(config_store, "app_meta", lambda name: meta)
    assert config_store.restore_warning_for("radarr", "radarr_20261216_030000.zip.enc")["lead"] == "Stop it first"
    assert config_store.restore_warning_for("radarr", "radarr_20261216_030000.json.enc")["lead"] == "Replaces its settings"
    assert config_store.restore_warning_for("radarr", "radarr_20261216_030000.tar") is None
    assert config_store.manual_restore_for("radarr", "radarr_20261216_030000.zip") is meta["manual_restore"]
    assert config_store.manual_restore_for("radarr", "radarr_20261216_030000.json.enc") is None


def test_an_app_with_one_warning_and_steps_gets_them_for_every_backup():
    assert config_store.restore_warning_for("truenas", "truenas_20261216_030000.tar.enc")["lead"].startswith(
        "Replaces TrueNAS's whole configuration")
    assert config_store.manual_restore_for("truenas", "anything")["alongside_restore"] is True
    assert config_store.manual_restore_for("radarr", "radarr_1.zip") is None
