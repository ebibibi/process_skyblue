"""
Main entry point for Process BlueSky.

Runs once per invocation: checks for new BlueSky posts and mirrors them to the
Discord えびログ channel.  Designed to be called repeatedly by an external
scheduler (e.g. every 60 seconds).

X (Twitter) output was removed on 2026-07-31: posting to X is no longer done at
all, so neither the API path nor the Web Intent path exists any more.
"""
import os
import sys
from typing import Any, Dict, List, Set

from process_bluesky.core.config_manager import ConfigManager
from process_bluesky.core.state_manager import (
    CircuitBreakerTripped,
    DuplicateContentSkipped,
    StateManager,
)
from process_bluesky.core.logger import Logger
from process_bluesky.services.discord_notifier import DiscordNotifier
from process_bluesky.services.bluesky_input_service import (
    BlueskyInputService,
    BlueskyServerError,
    BlueskyRateLimitError,
    BlueskyAuthError
)
from process_bluesky.services.discord_log_service import DiscordLogService


DESTINATION = 'discord_log'

Post = Dict[str, Any]


def _exit_if_breaker_tripped(state: StateManager, logger: Logger) -> None:
    if not state.circuit_breaker_tripped:
        return
    logger.error(
        f"🚨 Circuit breaker is TRIPPED — refusing to run.\n"
        f"Tripped at: {state.circuit_breaker_tripped_at}\n"
        f"Reason: {state.circuit_breaker_reason}\n"
        f"To reset: edit data/state.json and set circuit_breaker_tripped to false, "
        f"or run: python3 -c \"from process_bluesky.core.state_manager import StateManager; "
        f"s=StateManager(); s.reset_circuit_breaker(); print('Reset OK')\""
    )
    sys.exit(1)


def _read_skip_list(logger: Logger) -> Set[str]:
    """Post IDs to skip, from SKIP_POST_IDS (for debugging)."""
    skip_env = os.environ.get('SKIP_POST_IDS', '')
    if not skip_env:
        return set()
    skip_post_ids = set(skip_env.split(','))
    logger.info(f"Will skip posts with IDs: {skip_post_ids}")
    return skip_post_ids


def _fetch_new_posts(
    bluesky_service: BlueskyInputService, state: StateManager, logger: Logger
) -> List[Post]:
    """Posts newer than the last processed one. Reports a failure and ends the run."""
    since_timestamp = state.last_processed_at
    logger.info(f"Looking for posts newer than: {since_timestamp}")
    try:
        posts = bluesky_service.get_latest_posts(since_timestamp=since_timestamp)
    except BlueskyServerError as e:
        logger.error(
            f"Bluesky API サーバー側エラー: {str(e)}\n"
            f"【原因推測】Bluesky側のインフラ障害（502/503/504）。コード側の問題ではありません。\n"
            f"【対応】次回実行時に自動リトライします。継続する場合は https://status.bsky.app/ を確認してください。"
        )
        sys.exit(0)
    except BlueskyRateLimitError as e:
        logger.error(
            f"Bluesky API レートリミット: {str(e)}\n"
            f"【原因推測】API呼び出し回数が上限に達しました。\n"
            f"【対応】次回実行時に自動リトライします。通常は数分で回復します。"
        )
        sys.exit(0)
    except BlueskyAuthError as e:
        logger.error(
            f"Bluesky API 認証エラー: {str(e)}\n"
            f"【原因推測】認証情報が無効または期限切れです。\n"
            f"【対応】.envファイルのBLUESKY_IDENTIFIER/PASSWORDを確認してください。"
        )
        sys.exit(1)
    except Exception as e:
        error_msg = BlueskyInputService._describe_exception_chain(e)
        if BlueskyInputService._is_transient_error(e):
            # A warning, not an error: the next run retries within a minute, and
            # errors are sent to Discord.
            logger.warning(f"Bluesky API network error: {error_msg}")
        else:
            logger.error(f"Failed to get posts from Bluesky API: {error_msg}")
        sys.exit(0)

    logger.info(f"Raw API returned {len(posts)} posts")
    return posts


def _select_posts(
    posts: List[Post], skip_post_ids: Set[str], state: StateManager, logger: Logger
) -> List[Post]:
    """The posts still to be mirrored, oldest first (so threads stay in order)."""
    selected = []
    for post in posts:
        if post['id'] in skip_post_ids:
            logger.info(f"🚫 Skipping post {post['id']} (in skip list)")
            state.add_processed_post(post['id'], post['timestamp'])
            continue

        if state.is_destination_terminal(post['id'], DESTINATION):
            logger.debug(f"Skipping fully completed post: {post['id']}")
            # Fetched again only because an older post was waiting for its retry.
            state.add_processed_post(post['id'], post['timestamp'])
            continue

        if state.is_discord_log_failed(post['id']):
            retry_count = state.get_discord_log_failed_count(post['id'])
            logger.info(f"🔄 Retrying Discord ebilog for post {post['id']} (attempt {retry_count + 1}/{state.max_retry_count})")

        selected.append(post)

    return sorted(selected, key=lambda post: post['timestamp'])


def _mark_mirrored(post: Post, state: StateManager) -> None:
    state.mark_destination_completed(post['id'], DESTINATION)
    state.remove_from_discord_log_failed(post['id'])


def _mark_processed_if_done(post: Post, state: StateManager) -> None:
    if state.is_all_destinations_completed(post['id']):
        state.add_processed_post(post['id'], post['timestamp'])


def _send_post(
    post: Post, discord_log_service: DiscordLogService, state: StateManager, logger: Logger
) -> None:
    logger.info(f"Processing post: {post['id']}")
    logger.info(f"Post content preview: {post['content'][:100]}{'...' if len(post['content']) > 100 else ''}")
    logger.info("📢 Attempting to post to Discord えびログ...")

    # Guards against a runaway loop re-sending the same batch: rate limit +
    # duplicate-content detection.
    state.pre_post_check(post['content'])

    result = discord_log_service.post_content(
        content=post['content'],
        metadata={'post_id': post['id'], 'images': post.get('images', [])},
    )

    if result['success']:
        logger.info("Successfully posted to Discord えびログ")
        state.record_post(post['content'])
        _mark_mirrored(post, state)
    else:
        error_msg = result.get('error', 'Unknown error')
        logger.error(f"Failed to post to Discord えびログ: {error_msg}")
        if state.add_discord_log_failed_post(post['id'], post['timestamp'], error_msg):
            logger.error(
                f"Post {post['id']} Discord ebilog permanently failed after {state.max_retry_count} retries."
            )

    _mark_processed_if_done(post, state)


def _mirror_post(
    post: Post, discord_log_service: DiscordLogService, state: StateManager, logger: Logger
) -> None:
    """Mirror one post. A failure is recorded and must not stop the next post."""
    try:
        _send_post(post, discord_log_service, state, logger)
    except DuplicateContentSkipped as dup_err:
        logger.warning(f"⏭️ Skipping duplicate post: {str(dup_err)}")
        # Content was already mirrored — treat as done
        _mark_mirrored(post, state)
        _mark_processed_if_done(post, state)
    except CircuitBreakerTripped as cb_err:
        logger.error(
            f"🚨 CIRCUIT BREAKER TRIPPED!\n"
            f"Reason: {str(cb_err)}\n"
            f"All えびログ posting halted. Manual reset required.\n"
            f"Posts this run: {state._posts_this_run}"
        )
        # Force exit — do not process any more posts
        sys.exit(1)
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Error processing post {post.get('id', 'unknown')}: {error_msg}")
        if not state.is_destination_completed(post['id'], DESTINATION):
            state.add_discord_log_failed_post(post['id'], post['timestamp'], error_msg)


def _run_check(
    bluesky_service: BlueskyInputService,
    discord_log_service: DiscordLogService,
    skip_post_ids: Set[str],
    state: StateManager,
    logger: Logger,
) -> None:
    logger.info("Checking for new posts...")
    posts = _fetch_new_posts(bluesky_service, state, logger)

    if posts:
        logger.info(f"Found {len(posts)} new posts")
        selected = _select_posts(posts, skip_post_ids, state, logger)
        if selected:
            logger.info(f"Found {len(selected)} posts to process out of {len(posts)} total")
        else:
            logger.info("All posts have already been processed")
        for post in selected:
            _mirror_post(post, discord_log_service, state, logger)
    else:
        logger.info("No new posts found")

    state.update_last_check()
    logger.info("Check completed")


def _run(config: ConfigManager, state: StateManager, logger: Logger) -> None:
    _exit_if_breaker_tripped(state, logger)

    bluesky_service = BlueskyInputService(
        identifier=config.bluesky_identifier,
        password=config.bluesky_password
    )

    # Discord えびログ is the only destination — without it there is nothing to do
    if not config.discord_log_webhook_url:
        logger.error(
            "DISCORD_LOG_WEBHOOK_URL is not set. えびログ is the only output "
            "destination, so there is nothing to do."
        )
        sys.exit(1)
    discord_log_service = DiscordLogService(webhook_url=config.discord_log_webhook_url)

    logger.info("Process BlueSky started successfully")
    logger.info(f"Polling interval: {config.polling_interval} seconds")
    logger.info(f"Target user: {config.bluesky_identifier}")
    logger.info("Output: Discord えびログ only (X output removed)")

    logger.info("Connecting to Bluesky...")
    if not bluesky_service.connect():
        logger.error("Failed to connect to Bluesky")
        return
    logger.info("All services connected successfully!")

    skip_post_ids = _read_skip_list(logger)
    logger.info("Starting single-run check...")
    try:
        _run_check(bluesky_service, discord_log_service, skip_post_ids, state, logger)
    except Exception as e:
        logger.error(f"Unexpected error during check: {str(e)}")
        sys.exit(0)

    logger.info("Disconnecting from services...")
    bluesky_service.disconnect()
    logger.info("Process BlueSky stopped")


def main():
    """Main application entry point: one invocation, one check."""
    try:
        print("🚀 Initializing Process BlueSky...")
        config = ConfigManager()
        state = StateManager()
        logger = Logger(discord_notifier=DiscordNotifier(webhook_url=config.discord_webhook_url))
        _run(config, state, logger)
    except Exception as e:
        print(f"❌ Failed to start Process BlueSky: {str(e)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
