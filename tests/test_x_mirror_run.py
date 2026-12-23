"""End-to-end tests for one X -> BlueSky mirror run.

Everything that would touch the network is replaced, so these pin the order of
decisions in ``run()``: what is posted, what is skipped, how far the watermark
moves, and which exit code comes back.
"""
from __future__ import annotations

import logging

import pytest

from process_bluesky import x_mirror
from process_bluesky.core.x_mirror_state import PostedRef, XMirrorState
from process_bluesky.services.x_input_service import XCreditsDepletedError

LONG = "これは二十文字を確実に超える長さの手作業で転記した投稿の本文です"


def _post(post_id: str, text: str = "hi", replied_to: str | None = None) -> dict:
    return {"id": post_id, "content": text, "metadata": {"replied_to": replied_to, "urls": []}}


class World:
    """The outside world as one run sees it. Set an exception to make a call fail."""

    def __init__(self, path):
        self.path = str(path)
        self.x_posts: list | Exception = []
        self.bluesky: list | Exception = []
        self.balance: float | Exception = 5.0
        self.connects = True
        self.fails_on: set[str] = set()
        self.sent: list[tuple[str, dict]] = []
        self.calls: list[str] = []

    def answer(self, name, value):
        self.calls.append(name)
        if isinstance(value, Exception):
            raise value
        return value

    @property
    def watermark(self):
        return XMirrorState(self.path).watermark


@pytest.fixture
def world(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    result = World(tmp_path / "state.json")
    for name in (
        "X_USER_ID", "X_ACCESS_TOKEN", "X_REFRESH_TOKEN", "X_CLIENT_ID", "X_CLIENT_SECRET",
        "BLUESKY_MIRROR_HANDLE", "BLUESKY_IDENTIFIER", "BLUESKY_PASSWORD",
    ):
        monkeypatch.setenv(name, "dummy")
    monkeypatch.setenv("X_ENV_FILE", str(env))
    monkeypatch.setenv("X_SCREEN_NAME", "ebi")
    monkeypatch.setenv("X_MIRROR_STATE", result.path)

    class FakeInput:
        def __init__(self, **kwargs):
            pass

        def get_latest_posts(self):
            return result.answer("x", result.x_posts)

        def get_credit_balance(self):
            return result.answer("balance", result.balance)

    class FakeOutput:
        def __init__(self, identifier, password, state):
            self.state = state

        def connect(self):
            return result.answer("connect", result.connects)

        def post_content(self, text, metadata):
            if metadata["x_id"] in result.fails_on:
                return {"success": False, "id": "", "error": "rejected"}
            result.sent.append((text, metadata))
            self.state.record_posted(metadata["x_id"], PostedRef("u", "c", "u", "c"))
            return {"success": True, "id": f"at://{metadata['x_id']}", "error": ""}

    monkeypatch.setattr(x_mirror, "XInputService", FakeInput)
    monkeypatch.setattr(x_mirror, "BlueskyOutputService", FakeOutput)
    monkeypatch.setattr(
        x_mirror, "fetch_recent_bluesky_texts", lambda handle: result.answer("feed", result.bluesky)
    )
    return result


def _start(world, watermark="100"):
    XMirrorState(world.path).initialise(watermark)


def test_missing_setting_stops_before_any_request(world, monkeypatch):
    monkeypatch.delenv("X_SCREEN_NAME")
    with pytest.raises(SystemExit, match="X_SCREEN_NAME is not set"):
        x_mirror.run()
    assert world.calls == []


def test_depleted_credits_fail_the_run(world):
    world.x_posts = XCreditsDepletedError("402")
    assert x_mirror.run() == 1


def test_no_posts_is_a_quiet_success(world):
    assert x_mirror.run() == 0
    assert (world.calls, world.watermark) == (["x"], None)


def test_first_run_only_records_the_newest_id(world):
    world.x_posts = [_post("9"), _post("10"), _post("8")]
    assert x_mirror.run() == 0
    assert (world.calls, world.watermark, world.sent) == (["x"], "10", [])


def test_nothing_new_does_not_contact_bluesky(world):
    _start(world)
    world.x_posts = [_post("100")]
    assert x_mirror.run() == 0
    assert world.calls == ["x"]


def test_unreadable_feed_aborts_before_posting(world):
    _start(world)
    world.x_posts = [_post("101")]
    world.bluesky = OSError("timeout")
    assert x_mirror.run() == 1
    assert (world.calls, world.watermark) == (["x", "feed"], "100")


def test_failed_login_aborts_before_posting(world):
    _start(world)
    world.x_posts = [_post("101")]
    world.connects = False
    assert x_mirror.run() == 1
    assert (world.sent, world.watermark) == ([], "100")


def test_posts_oldest_first_and_passes_reply_parent(world):
    _start(world)
    world.x_posts = [_post("102", "second", replied_to="101"), _post("101", "first")]
    assert x_mirror.run() == 0
    assert world.sent == [
        ("first", {"x_id": "101", "replied_to": None}),
        ("second", {"x_id": "102", "replied_to": "101"}),
    ]
    assert world.watermark == "102"


def test_hand_relayed_post_is_skipped_and_passed(world, caplog):
    caplog.set_level(logging.INFO)
    _start(world)
    world.bluesky = ["newest", LONG]
    world.x_posts = [_post("101", LONG)]
    assert x_mirror.run() == 0
    assert (world.sent, world.watermark) == ([], "101")
    assert "mirrored 0, skipped 1 as echoes or repeated links, of 1 candidates" in caplog.text


def test_only_back_to_back_links_are_skipped(world):
    _start(world)
    link = "https://example.com/a"
    world.bluesky = [f"already {link}"]
    world.x_posts = [_post("101", f"one {link}"), _post("102", "plain"), _post("103", f"two {link}"),
                     _post("104", f"three {link}")]
    assert x_mirror.run() == 0
    assert [text for text, _ in world.sent] == ["plain", f"two {link}"]
    assert world.watermark == "104"


def test_a_failure_stops_the_run_without_passing_the_post(world, caplog):
    _start(world)
    world.x_posts = [_post("101", "a"), _post("102", "b"), _post("103", "c")]
    world.fails_on = {"102"}
    assert x_mirror.run() == 0
    assert [m["x_id"] for _, m in world.sent] == ["101"]
    assert world.watermark == "101"
    assert "stopping after failure on 102: rejected" in caplog.text


@pytest.mark.parametrize(
    ("balance", "warning"),
    [(0.19, "balance is low: $0.1900"), (0.20, None), (OSError("x"), "could not read credit balance: x")],
)
def test_balance_is_reported_but_never_fatal(world, caplog, balance, warning):
    _start(world)
    world.x_posts = [_post("101")]
    world.balance = balance
    assert x_mirror.run() == 0
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert (warning in warnings[0]) if warning else warnings == []
