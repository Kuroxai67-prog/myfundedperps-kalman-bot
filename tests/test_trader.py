import json
import os
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from urllib.error import URLError
from unittest.mock import Mock, patch

from bot.trader import (
    BotError,
    SandboxApi,
    Signal,
    _json_request,
    latest_signal,
    main,
    size_for_equity,
    trade_signal,
)


class TraderSafetyTests(unittest.TestCase):
    def test_forced_manual_dry_run_never_submits_orders(self) -> None:
        output = StringIO()
        with (
            patch.dict(
                os.environ,
                {"FORCE_DRY_RUN": "true", "MFP_API_KEY": "fp_test_market_key"},
                clear=True,
            ),
            patch(
                "bot.trader.latest_signal",
                return_value=Signal(1, 123456, Decimal("60000")),
            ),
            patch("bot.trader.SandboxApi") as api_client,
            patch("bot.trader.trade_signal") as submit_trade,
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)

        self.assertIn("Manual dry run", output.getvalue())
        api_client.assert_not_called()
        submit_trade.assert_not_called()

    def test_manual_non_dry_run_authorizes_one_sandbox_strategy_pass(self) -> None:
        output = StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "FORCE_DRY_RUN": "false",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "MFP_API_KEY": "fp_test_",
                    "MFP_ACCOUNT_ID": "sandbox-account",
                },
                clear=True,
            ),
            patch(
                "bot.trader.latest_signal",
                return_value=Signal(1, 123456, Decimal("60000")),
            ),
            patch("bot.trader.SandboxApi") as client,
            patch("bot.trader.trade_signal", return_value="sandbox order submitted"),
            redirect_stdout(output),
        ):
            self.assertEqual(main(), 0)

        client.assert_called_once_with("fp_test_", "sandbox-account")
        self.assertIn("sandbox order submitted", output.getvalue())

    def test_signal_uses_only_closed_market_stream_candles(self) -> None:
        candles = [
            {
                "openTime": index * 300000,
                "closeTime": (index + 1) * 300000 - 1,
                "provider": "binance",
                "symbol": "BTCUSDT",
                "interval": "5m",
                "high": str(100 + index),
                "low": str(98 + index),
                "close": str(99 + index),
            }
            for index in range(20)
        ]
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(candles),
            stderr="",
        )
        with patch("bot.trader.subprocess.run", return_value=completed) as run:
            signal = latest_signal(now_ms=7_000_000)

        self.assertEqual(signal.bar_close_time, 5_999_999)
        run.assert_called_once()

    def test_duplicate_history_candles_are_only_used_once(self) -> None:
        candles = [
            {
                "closeTime": (index + 1) * 300000 - 1,
                "provider": "binance",
                "symbol": "BTCUSDT",
                "interval": "5m",
                "high": str(100 + index),
                "low": str(98 + index),
                "close": str(99 + index),
            }
            for index in range(20)
        ]
        duplicate_response = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(candles + [candles[10]]),
            stderr="",
        )
        normal_response = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(candles),
            stderr="",
        )
        with patch(
            "bot.trader.subprocess.run",
            side_effect=[duplicate_response, normal_response],
        ):
            duplicate_signal = latest_signal(now_ms=7_000_000)
            normal_signal = latest_signal(now_ms=7_000_000)

        self.assertEqual(duplicate_signal, normal_signal)

    def test_conflicting_duplicate_candle_is_rejected(self) -> None:
        candles = [
            {
                "closeTime": (index + 1) * 300000 - 1,
                "provider": "binance",
                "symbol": "BTCUSDT",
                "interval": "5m",
                "high": str(100 + index),
                "low": str(98 + index),
                "close": str(99 + index),
            }
            for index in range(20)
        ]
        conflicting = {**candles[10], "high": "110.5", "close": "109.5"}
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(candles + [conflicting]),
            stderr="",
        )
        with patch("bot.trader.subprocess.run", return_value=completed):
            with self.assertRaisesRegex(BotError, "conflicting candles"):
                latest_signal(now_ms=7_000_000)

    def test_missing_candle_in_history_is_rejected(self) -> None:
        candles = [
            {
                "closeTime": (index + 1) * 300000 - 1,
                "provider": "binance",
                "symbol": "BTCUSDT",
                "interval": "5m",
                "high": str(100 + index),
                "low": str(98 + index),
                "close": str(99 + index),
            }
            for index in range(20)
            if index != 10
        ]
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(candles),
            stderr="",
        )
        with patch("bot.trader.subprocess.run", return_value=completed):
            with self.assertRaisesRegex(BotError, "missing 5-minute candle"):
                latest_signal(now_ms=7_000_000)

    def test_sandbox_rejects_non_test_key(self) -> None:
        with self.assertRaisesRegex(BotError, "fp_test_"):
            SandboxApi("not-a-real-key", "account")

    def test_get_network_error_retries_but_post_does_not(self) -> None:
        class Response:
            def read(self):
                return b'{"data":[]}'

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        opener = SimpleNamespace(open=Mock(side_effect=[URLError("offline"), Response()]))
        with (
            patch("bot.trader.build_opener", return_value=opener),
            patch("bot.trader.time.sleep"),
        ):
            self.assertEqual(
                _json_request("https://sandbox.myfundedperpetuals.com/v1/accounts", retries=1),
                {"data": []},
            )
        self.assertEqual(opener.open.call_count, 2)

        post_opener = SimpleNamespace(open=Mock(side_effect=URLError("offline")))
        with (
            patch("bot.trader.build_opener", return_value=post_opener),
            patch("bot.trader.time.sleep"),
        ):
            with self.assertRaisesRegex(BotError, "API request failed"):
                _json_request(
                    "https://sandbox.myfundedperpetuals.com/v1/orders",
                    body={"side": "buy"},
                    retries=3,
                )
        self.assertEqual(post_opener.open.call_count, 1)

    def test_post_error_names_operation_without_exposing_resource_id(self) -> None:
        api = SandboxApi("fp_test_placeholder", "sandbox-account")
        with patch(
            "bot.trader._json_request",
            side_effect=BotError("API request failed with HTTP 404 (not_found)"),
        ):
            with self.assertRaisesRegex(BotError, "position reversal failed") as raised:
                api.post(
                    "/v1/positions/private-position-id/reverse",
                    {"expected_price": 60000},
                    "test-idempotency-key",
                )

        self.assertNotIn("private-position-id", str(raised.exception))

    def test_unknown_account_selector_fails_without_guessing(self) -> None:
        class FakeApi:
            account_id = "configured-account"

            @staticmethod
            def get(path, *, params=None):
                if path.startswith("/v1/accounts/"):
                    raise BotError("MyFundedPerps account lookup failed: HTTP 404")
                if path == "/v1/accounts":
                    return [{"id": "different-account", "account_number": "hidden"}]
                raise AssertionError(f"Unexpected API read: {path}")

        with self.assertRaisesRegex(BotError, "match one sandbox account"):
            trade_signal(FakeApi(), Signal(1, 1, Decimal("1")))

    def test_position_size_uses_available_balance_and_rounds_down(self) -> None:
        self.assertEqual(
            size_for_equity(Decimal("1000"), Decimal("60000"), Decimal("0.001")),
            Decimal("0.016"),
        )

    def test_position_size_reserves_two_percent_of_equity(self) -> None:
        self.assertEqual(
            size_for_equity(Decimal("10000"), Decimal("60000"), Decimal("0.001")),
            Decimal("0.163"),
        )

    def test_invalid_size_inputs_fail_closed(self) -> None:
        for balance, price, step in [
            (Decimal("0"), Decimal("1"), Decimal("0.001")),
            (Decimal("1"), Decimal("0"), Decimal("0.001")),
            (Decimal("1"), Decimal("1"), Decimal("0")),
        ]:
            with self.subTest(balance=balance, price=price, step=step):
                with self.assertRaises(BotError):
                    size_for_equity(balance, price, step)

    def test_flat_account_submits_sandbox_order_for_current_direction(self) -> None:
        class FakeApi:
            account_id = "sandbox-account-number"

            def __init__(self):
                self.orders = []
                self.operations = []

            def get(self, path, *, params=None):
                self.operations.append(("get", path))
                if path == "/v1/accounts":
                    return [{
                        "id": "sandbox-account-id",
                        "account_number": "sandbox-account-number",
                    }]
                if path.startswith("/v1/accounts/"):
                    return {
                        "status": "active",
                        "risk": {"marks_complete": True, "available_balance": 1000},
                    }
                if path.startswith("/v1/markets/") and path.endswith("/quote"):
                    if params:
                        return {"status": "ok", "fillable": True}
                    return {"status": "ok", "mid": 60000}
                if path.startswith("/v1/markets/"):
                    return {
                        "market_id": "binance|BTCUSDT",
                        "provider": "binance",
                        "trading_enabled": True,
                        "max_leverage": 20,
                        "size_step": "0.001",
                        "min_size": "0.001",
                        "min_notional": 10,
                    }
                if path == "/v1/positions":
                    return []
                if path == "/v1/orders":
                    return []
                self.fail(f"Unexpected API read: {path}")

            def post(self, path, body, idempotency_key):
                self.operations.append(("post", path))
                self.orders.append((path, body, idempotency_key))
                return {"id": "test-order"}

            @staticmethod
            def fail(message):
                raise AssertionError(message)

        api = FakeApi()
        message = trade_signal(
            api,
            Signal(direction=1, bar_close_time=123456, price=Decimal("60000")),
        )

        self.assertIn("sandbox long market order", message)
        self.assertEqual(len(api.orders), 1)
        path, body, key = api.orders[0]
        self.assertEqual(path, "/v1/orders")
        self.assertEqual(body["side"], "buy")
        self.assertEqual(body["size"], 0.016)
        self.assertEqual(body["leverage"], 1)
        self.assertEqual(body["margin_mode"], "cross")
        self.assertEqual(body["account_id"], "sandbox-account-id")
        self.assertEqual(key, "kalman-123456-buy")
        position_read_index = api.operations.index(("get", "/v1/positions"))
        order_post_index = api.operations.index(("post", "/v1/orders"))
        self.assertLess(position_read_index, order_post_index)

    def test_opposite_signal_uses_provider_position_reverse_endpoint(self) -> None:
        class FakeApi:
            account_id = "sandbox-account"

            def __init__(self):
                self.position = {
                    "id": "position-1",
                    "market_id": "binance|BTCUSDT",
                    "side": "long",
                    "leverage": 1,
                    "margin_mode": "cross",
                    "status": "open",
                }
                self.mutations = []
                self.operations = []

            def get(self, path, *, params=None):
                self.operations.append(("get", path))
                if path == "/v1/accounts":
                    return [{
                        "id": "sandbox-account",
                        "account_number": "sandbox-number",
                    }]
                if path.startswith("/v1/accounts/"):
                    return {
                        "status": "active",
                        "risk": {"marks_complete": True, "available_balance": 1000},
                    }
                if path.startswith("/v1/markets/") and path.endswith("/quote"):
                    if params:
                        return {"status": "ok", "fillable": True}
                    return {"status": "ok", "mid": 60000}
                if path.startswith("/v1/markets/"):
                    return {
                        "market_id": "binance|BTCUSDT",
                        "provider": "binance",
                        "trading_enabled": True,
                        "max_leverage": 20,
                        "size_step": "0.001",
                        "min_size": "0.001",
                        "min_notional": 10,
                    }
                if path == "/v1/positions":
                    return [self.position] if self.position else []
                if path == "/v1/orders":
                    return []
                raise AssertionError(f"Unexpected API read: {path}")

            def post(self, path, body, idempotency_key):
                self.operations.append(("post", path))
                self.mutations.append((path, body, idempotency_key))
                return {"id": f"test-order-{len(self.mutations)}"}

        api = FakeApi()
        message = trade_signal(
            api,
            Signal(direction=-1, bar_close_time=654321, price=Decimal("60000")),
        )

        self.assertIn("sandbox reversal to short", message)
        self.assertIn("reverses the existing position size", message)
        self.assertEqual(len(api.mutations), 1)
        path, body, key = api.mutations[0]
        self.assertEqual(path, "/v1/positions/position-1/reverse")
        self.assertEqual(body["expected_price"], 60000.0)
        self.assertEqual(key, "kalman-654321-reverse")
        position_read_index = api.operations.index(("get", "/v1/positions"))
        reverse_post_index = api.operations.index(("post", path))
        self.assertLess(position_read_index, reverse_post_index)


if __name__ == "__main__":
    unittest.main()
