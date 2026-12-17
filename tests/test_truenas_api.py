"""The TrueNAS API check (#293, scripts/truenas_api_check.py): the newest
TrueNAS releases must still carry the API version the driver pins and every
method it calls. The last test asks GitHub's git server for real, and skips
with the reason when it can't (no git, no network)."""
import importlib.util
import os
import textwrap

import pytest

from apps import truenas

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "truenas_api_check.py")
_spec = importlib.util.spec_from_file_location("truenas_api_check", _SCRIPT)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def test_the_check_reads_the_drivers_own_list():
    assert check.driver_constants() == (truenas.API_VERSION, truenas.API_METHODS)
    assert check.version_folder("v25.10.0") == "v25_10_0"


def test_it_checks_the_newest_release_and_a_newer_pre_release():
    tags = ["TS-24.10.2", "TS-25.10.0", "TS-25.10.0.1", "TS-25.10.9", "TS-26.0.0-BETA.3", "TS-27.0.0-RC.1",
            "TS-27.0.0", "TS-27.0.1", "TS-28.0.0-BETA.1", "TS-28.0.0-BETA.2", "something-else"]
    assert check.pick_tags(tags) == ["TS-27.0.1", "TS-28.0.0-BETA.2"]
    # An RC of a version already released, or older pre-releases, aren't "newer".
    assert check.pick_tags(tags[:8]) == ["TS-27.0.1"]
    assert check.pick_tags(["TS-25.10.0.1", "TS-25.10.0", "TS-25.10.1-RC.1"]) == ["TS-25.10.0.1", "TS-25.10.1-RC.1"]
    assert check.pick_tags(["TS-27.0.0-RC.1"]) == []


def test_a_release_sorts_after_its_pre_releases():
    order = ["TS-27.0.0-BETA.1", "TS-27.0.0-BETA.2", "TS-27.0.0-RC.1", "TS-27.0.0", "TS-27.0.0.1", "TS-27.0.1"]
    assert sorted(reversed(order), key=check.tag_key) == order
    assert check.tag_key("TS-27.0.0-alpha") is None


def _source(tmp_path, files):
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))
    return str(tmp_path)


def test_it_finds_each_method_and_its_removed_in(tmp_path):
    root = _source(tmp_path, {
        "plugins/config.py": """
            class ConfigService(Service):
                class Config:
                    cli_namespace = 'system.config'

                @api_method(ConfigSaveArgs, ConfigSaveResult, roles=['FULL_ADMIN'])
                @job(pipes=["output"])
                async def save(self, job, options):
                    pass

                @api_method(ConfigUploadArgs, ConfigUploadResult, roles=['FULL_ADMIN'], removed_in="v28")
                def upload(self, app, job):
                    pass
            """,
        "plugins/truenas/license.py": """
            class TrueNASLicenseService(Service):
                class Config:
                    namespace = "truenas.license"

                @api_method(A, B)
                def upload(self):
                    pass
            """,
        "service/core_service.py": """
            class CoreService(Service):
                @filterable_api_method(item=CoreGetJobsItem)
                def get_jobs(self, app, filters, options):
                    pass

                def download(self):  # not exposed: no api_method
                    pass
            """,
    })
    markers = check.method_markers(root)
    assert markers == {"config.save": None, "config.upload": "v28", "truenas.license.upload": None,
                       "core.get_jobs": None}
    problems = check.problems_at("TS-28.0.0", {"v25_10_0", "v28_0_0"}, markers, "v25.10.0",
                                 ("config.save", "config.upload", "core.download"))
    assert problems == [
        "TS-28.0.0: config.upload is marked removed_in=v28 - TrueNAS plans to drop it",
        "TS-28.0.0: core.download isn't defined any more (or moved somewhere this check doesn't look)",
    ]
    assert check.problems_at("TS-29.0.0", {"v28_0_0"}, markers, "v25.10.0", ("config.save",)) == [
        "TS-29.0.0: TrueNAS no longer carries API v25.10.0 (no src/middlewared/middlewared/api/v25_10_0/) - the "
        "driver's pinned version is gone"]


def test_the_newest_truenas_still_has_what_the_driver_uses():
    """Asks GitHub for TrueNAS's tags and source: a new release that drops
    the pinned API version, or schedules a method's removal, fails here."""
    try:
        picked, problems = check.check()
    except check.CheckUnavailable as exc:
        pytest.skip(f"the TrueNAS API check couldn't run: {exc}")
    assert picked
    assert problems == []
