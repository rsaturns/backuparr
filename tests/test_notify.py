"""What a run's notification says, and how much of it each service takes."""
import pytest
import requests

from backups import backup

DISCORD = "https://discord.com/api/webhooks/1/x"
TELEGRAM = "https://api.telegram.org/bot1:x/sendMessage?chat_id=1"
NTFY = "https://ntfy.example/backups"
GOTIFY = "https://gotify.example/message?token=x"
SLACK = "https://hooks.slack.com/services/x"


@pytest.fixture
def sent(monkeypatch):
    """Sends a message with backup.notify(); the text the service got."""
    def send(url, message):
        got = []

        def post(url, json=None, data=None, timeout=None):
            got.append(data.decode("utf-8") if data is not None else json.get("content") or json.get("text") or json["message"])
            response = requests.Response()
            response.status_code = 200
            return response

        monkeypatch.setattr(backup.requests, "post", post)
        backup.notify(url, message)
        return got[0]
    return send


def failed_run(count, length=200):
    return backup.format_run_message(["tdarr"], [f"app-{n}: {'x' * length}" for n in range(count)])


def test_what_failed_comes_first():
    assert backup.format_run_message(["radarr", "backuparr"], ["sonarr: boom"]).splitlines() == [
        "⚠️ Backuparr completed with errors", "", "❌ sonarr: boom", "✅ radarr", "✅ backuparr"]


def test_a_message_that_fits_is_sent_as_it_is(sent):
    message = failed_run(5)
    assert all(sent(url, message) == message for url in (DISCORD, TELEGRAM, NTFY, GOTIFY, SLACK))


@pytest.mark.parametrize("url, limit, size", [
    (DISCORD, 2000, len), (TELEGRAM, 4096, len), (NTFY, 4096, lambda text: len(text.encode("utf-8")))])
def test_a_longer_one_is_cut_at_a_line_and_says_how_many_are_missing(sent, url, limit, size):
    # Telegram refuses a longer one, and nobody would hear of the run at all.
    text = sent(url, failed_run(40))
    lines = text.splitlines()
    assert size(text) <= limit and size(text) > limit - 300  # as much as fits
    shown = [line for line in lines if line.startswith("❌")]
    assert all(line.endswith("x" * 200) for line in shown)  # whole lines
    assert lines[-1] == f"...and {41 - len(shown)} more - see Run & Status"  # 40 failed, one worked


def test_services_without_a_limit_get_all_of_it(sent):
    message = failed_run(40)
    assert sent(GOTIFY, message) == message and sent(SLACK, message) == message


def test_one_line_too_long_on_its_own_is_cut(sent):
    header, _, failure, worked = sent(DISCORD, failed_run(1, length=5000)).splitlines()
    assert failure.startswith("❌ app-0: xxx") and failure.endswith("x...") and len(failure) == 1000
    assert worked == "✅ tdarr"


def test_emoji_count_as_telegram_and_discord_count_them(sent):
    # Characters outside the basic plane, such as in the header, count as two there.
    text = sent(DISCORD, "\n".join(["header", ""] + ["🎉" * 50] * 100))
    assert len(text.encode("utf-16-le")) // 2 <= 2000


def test_a_name_that_isnt_text_doesnt_stop_the_notification(sent):
    # A file name in an app's folder that isn't UTF-8.
    assert "photo-?.jpg" in sent(NTFY, "couldn't read photo-\udce9.jpg")


@pytest.mark.parametrize("host", ["ntfy..example", f"{'n' * 64}.example"])
def test_a_host_no_request_can_be_sent_to_doesnt_stop_the_run(host, caplog):
    # Saved before Settings refused it; its error isn't one of requests' own.
    backup.notify(f"https://{host}/backups", "done")
    assert "failed to reach NOTIFY_URL" in caplog.text
