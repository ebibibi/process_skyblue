"""End-to-end behaviour of one `process_bluesky.main` run, with BlueSky and Discord faked.

The state manager is the real one (on a temporary file): what must not change is
what gets sent, what gets remembered, what gets reported and the exit code.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from process_bluesky import main as app
from process_bluesky.core.state_manager import StateManager
from process_bluesky.services.bluesky_input_service import (
    BlueskyAuthError,
    BlueskyInputService,
    BlueskyRateLimitError,
    BlueskyServerError,
)

BASE_TIME = datetime.now(timezone.utc) - timedelta(hours=1)


def make_post(name, minute, content=None):
    stamp = (BASE_TIME + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")
    return {"id": name, "content": content or f"content of {name}", "timestamp": stamp, "images": []}


class World:
    """Everything outside main(): scripted input, recorded output."""

    def __init__(self, tmp_path, monkeypatch):
        self.state_path = str(tmp_path / "state" / "state.json")
        self.posts = []
        self.fetch_error = None
        self.connects = True
        self.log_webhook = "https://discord.com/api/webhooks/log"
        self.send_results = {}
        self.sent = []
        self.errors = []
        self.recoveries = []
        self.disconnected = 0
        world = self

        class FakeBluesky:
            _describe_exception_chain = staticmethod(BlueskyInputService._describe_exception_chain)
            _is_transient_error = staticmethod(BlueskyInputService._is_transient_error)

            def __init__(self, identifier, password):
                pass

            def connect(self):
                return world.connects

            def get_latest_posts(self, since_timestamp=None):
                world.since = since_timestamp
                if world.fetch_error:
                    raise world.fetch_error
                return [dict(p) for p in world.posts if p["timestamp"] > since_timestamp]

            def disconnect(self):
                world.disconnected += 1

        class FakeDiscordLog:
            def __init__(self, webhook_url):
                pass

            def post_content(self, content, metadata=None):
                world.sent.append(metadata["post_id"])
                result = world.send_results.get(metadata["post_id"], {"success": True})
                if isinstance(result, Exception):
                    raise result
                return result

        class FakeNotifier:
            def __init__(self, webhook_url):
                pass

            def send_error_notification(self, error_type, message, timestamp):
                world.errors.append(message)

            def send_success_notification(self, title, message):
                world.recoveries.append(title)

        monkeypatch.setattr(app, "ConfigManager", lambda: SimpleNamespace(
            discord_webhook_url="https://discord.com/api/webhooks/err",
            discord_log_webhook_url=world.log_webhook,
            bluesky_identifier="me", bluesky_password="pw", polling_interval=60,
        ))
        monkeypatch.setattr(app, "StateManager", lambda: StateManager(world.state_path))
        monkeypatch.setattr(app, "DiscordNotifier", FakeNotifier)
        monkeypatch.setattr(app, "BlueskyInputService", FakeBluesky)
        monkeypatch.setattr(app, "DiscordLogService", FakeDiscordLog)
        monkeypatch.delenv("SKIP_POST_IDS", raising=False)

    def run(self):
        """One invocation; the exit code (0 when main returns normally)."""
        try:
            app.main()
        except SystemExit as stop:
            return stop.code
        return 0

    @property
    def state(self):
        return StateManager(self.state_path)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_new_posts_are_mirrored_oldest_first_and_only_once(world):
    world.posts = [make_post("b", 2), make_post("a", 1)]

    assert world.run() == 0
    assert world.sent == ["a", "b"]
    assert world.state.last_processed_at == world.posts[0]["timestamp"]
    assert world.state.processed_posts_cache == ["a", "b"]
    assert world.errors == []
    assert world.disconnected == 1

    assert world.run() == 0
    assert world.sent == ["a", "b"]


def test_a_post_already_completed_is_not_sent_again(world):
    world.posts = [make_post("a", 1), make_post("b", 2)]
    world.state.mark_destination_completed("a", "discord_log")

    world.run()

    assert world.sent == ["b"]


def test_skip_list_marks_the_post_processed_without_sending(world, monkeypatch):
    monkeypatch.setenv("SKIP_POST_IDS", "a,zzz")
    world.posts = [make_post("a", 1), make_post("b", 2)]

    world.run()

    assert world.sent == ["b"]
    assert world.state.processed_posts_cache == ["a", "b"]


@pytest.mark.parametrize("failure", [
    {"success": False, "error": "Discord webhook returned 500"},
    RuntimeError("Discord webhook returned 500"),
])
def test_a_failed_post_is_retried_then_given_up(world, failure):
    world.posts = [make_post("a", 1)]
    world.send_results["a"] = failure

    for attempt in (1, 2):
        assert world.run() == 0
        assert world.state.get_discord_log_failed_count("a") == attempt
    assert world.run() == 0

    assert world.sent == ["a"] * 3
    assert world.state.is_discord_log_permanently_failed("a")
    assert sum("500" in message for message in world.errors) == 3

    world.run()
    assert world.sent == ["a"] * 3


def test_giving_up_is_reported_when_discord_answered(world):
    world.posts = [make_post("a", 1)]
    world.send_results["a"] = {"success": False}

    for _ in range(3):
        world.run()

    assert world.errors[0] == "Failed to post to Discord えびログ: Unknown error"
    assert "permanently failed after 3 retries" in world.errors[-1]
    assert world.state.processed_posts_cache == ["a"]


def test_duplicate_content_counts_as_mirrored(world):
    world.posts = [make_post("a", 1, "same"), make_post("b", 2, "same"), make_post("c", 3)]

    assert world.run() == 0

    assert world.sent == ["a", "c"]
    assert world.state.is_destination_completed("b", "discord_log")
    assert world.state.processed_posts_cache == ["a", "b", "c"]
    assert world.errors == []


def test_the_circuit_breaker_stops_the_run_and_every_later_run(world):
    world.posts = [make_post(f"p{i:02}", i) for i in range(32)]

    assert world.run() == 1
    assert len(world.sent) == 30
    assert "CIRCUIT BREAKER TRIPPED" in world.errors[-1]
    assert "Posts this run: 30" in world.errors[-1]

    assert world.run() == 1
    assert len(world.sent) == 30
    assert "refusing to run" in world.errors[-1]


@pytest.mark.parametrize("error, code, expected", [
    (BlueskyServerError("502"), 0, "サーバー側エラー: 502"),
    (BlueskyRateLimitError("429"), 0, "レートリミット: 429"),
    (BlueskyAuthError("401"), 1, "認証エラー: 401"),
    (RuntimeError("bad json"), 0, "Failed to get posts from Bluesky API: RuntimeError: bad json"),
])
def test_fetch_errors_are_reported_with_their_exit_code(world, error, code, expected):
    world.fetch_error = error

    assert world.run() == code

    assert len(world.errors) == 1
    assert expected in world.errors[0]


def test_a_transient_network_error_ends_the_run_without_a_notification(world, caplog):
    world.fetch_error = RuntimeError("Temporary failure in name resolution")

    assert world.run() == 0

    assert world.errors == []
    assert world.recoveries == []


def test_a_failed_connection_is_reported(world):
    world.connects = False

    assert world.run() == 0
    assert world.errors == ["Failed to connect to Bluesky"]


def test_a_missing_destination_is_an_error(world):
    world.log_webhook = None

    assert world.run() == 1
    assert "DISCORD_LOG_WEBHOOK_URL is not set" in world.errors[0]


def test_an_unexpected_error_is_reported_and_the_next_run_can_continue(world, monkeypatch):
    def broken(self, timestamp=None):
        raise OSError("disk full")

    monkeypatch.setattr(StateManager, "update_last_check", broken)

    assert world.run() == 0
    assert world.errors == ["Unexpected error during check: disk full"]


def test_a_startup_failure_exits_with_1(world, monkeypatch):
    def broken():
        raise ValueError("no config")

    monkeypatch.setattr(app, "ConfigManager", broken)

    assert world.run() == 1


def test_the_last_check_time_is_saved_even_without_posts(world):
    before = world.state.last_check

    world.run()

    saved = json.load(open(world.state_path, encoding="utf-8"))
    assert saved["last_check"] > before


def test_a_failed_post_is_still_retried_after_a_newer_one_succeeds(world):
    world.posts = [make_post("a", 1), make_post("b", 2)]
    world.send_results["a"] = {"success": False, "error": "Discord webhook returned 500"}
    world.run()
    assert world.sent == ["a", "b"]

    world.send_results.clear()
    world.run()

    assert world.sent == ["a", "b", "a"]
    assert not world.state.is_discord_log_failed("a")
    # Nothing is pending any more, so the next run starts after the newest post.
    world.run()
    assert world.state.last_processed_at == world.posts[1]["timestamp"]
    assert world.sent == ["a", "b", "a"]


def test_a_post_given_up_no_longer_holds_the_position_back(world):
    world.posts = [make_post("a", 1), make_post("b", 2)]
    world.send_results["a"] = {"success": False, "error": "Discord webhook returned 400"}

    for _ in range(4):
        world.run()

    assert world.sent == ["a", "b", "a", "a"]
    assert world.state.last_processed_at == world.posts[1]["timestamp"]


def test_a_failed_post_that_never_comes_back_stops_holding_after_a_day(world):
    """Deleted on BlueSky before its retry: it must not pin the position forever."""
    old = (BASE_TIME - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    world.state.add_discord_log_failed_post("gone", old, "500")
    world.posts = [make_post("b", 2)]

    world.run()

    assert world.state.last_processed_at == world.posts[0]["timestamp"]
