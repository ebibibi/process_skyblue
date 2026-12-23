"""A webhook URL is a credential: whoever has it can post. It must not reach logs or state."""
from unittest.mock import patch

import pytest
import requests

from process_bluesky.core.config_manager import Config
from process_bluesky.services.discord_log_service import DiscordLogService
from process_bluesky.services.discord_notifier import DiscordNotifier

SECRET = "dummy-token-for-test"
URL = f"https://discord.com/api/webhooks/123/{SECRET}"
# What requests really puts in the message when Discord cannot be reached.
UNREACHABLE = requests.ConnectionError(
    f"HTTPSConnectionPool(host='discord.com', port=443): Max retries exceeded with url: "
    f"/api/webhooks/123/{SECRET} (Caused by NameResolutionError('Failed to resolve'))"
)


def test_the_mirror_reports_the_failure_without_the_url():
    with patch("requests.post", side_effect=UNREACHABLE):
        result = DiscordLogService(URL).post_content("hello")

    assert result["success"] is False
    assert SECRET not in result["error"]
    assert "Failed to resolve" in result["error"]


@pytest.mark.parametrize("send", [
    lambda notifier: notifier.send_error_notification("Error", "m", "2026-01-01T00:00:00"),
    lambda notifier: notifier.send_success_notification("t", "m"),
])
def test_the_notifier_prints_the_failure_without_the_url(send, capsys):
    with patch("requests.post", side_effect=UNREACHABLE):
        assert send(DiscordNotifier(URL)) is False

    printed = capsys.readouterr().out
    assert SECRET not in printed
    assert "Failed to resolve" in printed


def test_an_invalid_setting_is_rejected_without_showing_its_value():
    with pytest.raises(ValueError) as error:
        Config(bluesky_identifier="me", bluesky_password="pw", discord_webhook_url=f"http://wrong/{SECRET}")

    assert SECRET not in str(error.value)
    assert "Invalid Discord webhook URL format" in str(error.value)
