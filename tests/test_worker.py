import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot.trader import BotError
from bot.worker import (
    WorkerState,
    acquire_worker_lock,
    expected_latest_close,
    recover_pending_attempt,
    seconds_until_next_candle,
    _validate_worker_environment,
)


class WorkerStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "worker.sqlite3"

    def test_schedule_aligns_to_next_five_minute_close(self) -> None:
        self.assertEqual(seconds_until_next_candle(0), 302)
        self.assertEqual(seconds_until_next_candle(300_000), 302)
        self.assertEqual(seconds_until_next_candle(302_000), 300)
        self.assertEqual(expected_latest_close(300_000), 299_999)
        self.assertEqual(expected_latest_close(301_500), 299_999)

    def test_completed_candle_is_not_processed_again_after_restart(self) -> None:
        state = WorkerState(self.db_path)
        self.assertEqual(state.reserve(299_999, 1), "new")
        state.complete(299_999)
        state.close()

        restarted = WorkerState(self.db_path)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.reserve(299_999, -1), "duplicate")

    def test_order_attempt_survives_restart_and_blocks_new_mutations(self) -> None:
        state = WorkerState(self.db_path)
        self.assertEqual(state.reserve(299_999, -1), "new")
        state.mark_attempted(299_999, -1, "kalman-299999-reverse")
        state.close()

        restarted = WorkerState(self.db_path)
        self.addCleanup(restarted.close)
        pending = restarted.pending_attempt()
        self.assertEqual(pending["candle_close_time"], 299_999)
        self.assertEqual(pending["action_key"], "kalman-299999-reverse")
        self.assertEqual(restarted.reserve(599_999, 1), "blocked")

    def test_unsubmitted_check_can_retry_after_restart(self) -> None:
        state = WorkerState(self.db_path)
        self.assertEqual(state.reserve(299_999, 1), "new")
        state.close()

        restarted = WorkerState(self.db_path)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.reserve(299_999, 1), "retry")

    def test_recovery_marks_order_complete_only_after_position_reconciliation(self) -> None:
        state = WorkerState(self.db_path)
        self.addCleanup(state.close)
        state.reserve(299_999, -1)
        state.mark_attempted(299_999, -1, "kalman-299999-sell")

        with (
            patch("bot.worker._check_account_and_market"),
            patch(
                "bot.worker._one_market_position",
                return_value={
                    "side": "short",
                    "size": "0.016",
                    "leverage": 1,
                    "margin_mode": "cross",
                },
            ),
            patch("bot.worker._working_order_exists", return_value=False),
        ):
            self.assertTrue(recover_pending_attempt(state, object(), emit=lambda *_a, **_k: None))

        self.assertIsNone(state.pending_attempt())

    def test_ambiguous_attempt_is_never_retried_when_position_disagrees(self) -> None:
        state = WorkerState(self.db_path)
        self.addCleanup(state.close)
        state.reserve(299_999, -1)
        state.mark_attempted(299_999, -1, "kalman-299999-reverse")

        with (
            patch("bot.worker._check_account_and_market"),
            patch(
                "bot.worker._one_market_position",
                return_value={
                    "side": "long",
                    "size": "0.016",
                    "leverage": 1,
                    "margin_mode": "cross",
                },
            ),
            patch("bot.worker._working_order_exists", return_value=False),
        ):
            self.assertFalse(recover_pending_attempt(state, object(), emit=lambda *_a, **_k: None))

        self.assertEqual(state.pending_attempt()["status"], "uncertain")

    def test_working_order_keeps_recovery_pending(self) -> None:
        state = WorkerState(self.db_path)
        self.addCleanup(state.close)
        state.reserve(299_999, -1)
        state.mark_attempted(299_999, -1, "kalman-299999-reverse")

        with (
            patch("bot.worker._check_account_and_market"),
            patch("bot.worker._one_market_position", return_value=None),
            patch("bot.worker._working_order_exists", return_value=True),
        ):
            self.assertFalse(recover_pending_attempt(state, object(), emit=lambda *_a, **_k: None))

        self.assertEqual(state.pending_attempt()["status"], "attempted")

    def test_worker_requires_test_key_and_persistent_state_path(self) -> None:
        env = {
            "MFP_API_KEY": "live_key",
            "MFP_ACCOUNT_ID": "sandbox-account",
            "ENABLE_SANDBOX_TRADING": "true",
            "BOT_STATE_PATH": str(self.db_path),
        }
        with self.assertRaisesRegex(BotError, "fp_test_"):
            _validate_worker_environment(env)

        env["MFP_API_KEY"] = "fp_test_placeholder"
        env.pop("BOT_STATE_PATH")
        with self.assertRaisesRegex(BotError, "BOT_STATE_PATH"):
            _validate_worker_environment(env)

    def test_worker_lock_rejects_a_second_instance(self) -> None:
        with acquire_worker_lock(self.db_path):
            with self.assertRaisesRegex(BotError, "already using this state file"):
                with acquire_worker_lock(self.db_path):
                    self.fail("second worker acquired the lock")


if __name__ == "__main__":
    unittest.main()
