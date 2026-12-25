"""Best-effort sandbox runner. Live environments and keys are not supported."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bot.kalman import Candle, calculate

SANDBOX_API = "https://sandbox.myfundedperpetuals.com"
MARKET_ID = "binance|BTCUSDT"


class BotError(RuntimeError):
    """An expected failure that must stop the run without placing an order."""


class ApiRequestError(BotError):
    """An API failure with enough context to decide whether a retry is safe."""

    def __init__(self, message: str, *, status: int | None = None,
                 retry_after: float | None = None, ambiguous: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.ambiguous = ambiguous


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Signal:
    direction: int
    bar_close_time: int
    price: Decimal


def _json_request(url: str, *, headers: dict[str, str] | None = None,
                  body: dict | None = None, retries: int = 0) -> dict | list:
    if body is not None:
        retries = 0
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode()
    request = Request(
        url,
        data=data,
        headers={"Accept": "application/json", **(headers or {})},
        method="GET" if data is None else "POST",
    )
    for attempt in range(retries + 1):
        try:
            with build_opener(_NoRedirect).open(request, timeout=20) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            error_code = None
            try:
                error_payload = json.loads(exc.read())
                if isinstance(error_payload, dict) and isinstance(error_payload.get("error"), dict):
                    candidate = error_payload["error"].get("code")
                    if isinstance(candidate, str) and candidate.replace("_", "").isalnum():
                        error_code = candidate
            except (OSError, json.JSONDecodeError):
                pass
            suffix = f" ({error_code})" if error_code else ""
            retry_after = None
            retry_header = exc.headers.get("Retry-After") if exc.headers else None
            if retry_header:
                try:
                    retry_after = max(0.0, float(retry_header))
                except ValueError:
                    try:
                        retry_at = parsedate_to_datetime(retry_header)
                        retry_after = max(
                            0.0,
                            (retry_at - datetime.now(timezone.utc)).total_seconds(),
                        )
                    except (TypeError, ValueError, OverflowError):
                        retry_after = None
            retryable = exc.code == 429 or 500 <= exc.code <= 599
            if retryable and attempt < retries:
                delay = min(retry_after if retry_after is not None else 2**attempt, 30.0)
                time.sleep(delay)
                continue
            raise ApiRequestError(
                f"API request failed with HTTP {exc.code}{suffix}",
                status=exc.code,
                retry_after=retry_after,
                ambiguous=body is not None and exc.code >= 500,
            ) from exc
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if attempt < retries:
                time.sleep(min(2**attempt, 30))
                continue
            raise ApiRequestError(
                f"API request failed: {type(exc).__name__}",
                ambiguous=body is not None,
            ) from exc
        if not isinstance(payload, (dict, list)):
            raise ApiRequestError("API returned an unexpected response")
        return payload
    raise ApiRequestError("API request retry loop ended unexpectedly")


class SandboxApi:
    def __init__(self, api_key: str, account_id: str) -> None:
        if (
            urlparse(SANDBOX_API).scheme != "https"
            or urlparse(SANDBOX_API).hostname != "sandbox.myfundedperpetuals.com"
        ):
            raise BotError("Trading API endpoint is not the fixed MyFundedPerps sandbox host.")
        if not api_key.startswith("fp_test_"):
            raise BotError("Sandbox trading requires an API key beginning with fp_test_.")
        if not account_id.strip():
            raise BotError("MFP_ACCOUNT_ID is required for sandbox trading.")
        self.account_id = account_id.strip()
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def get(self, path: str, *, params: dict[str, str] | None = None) -> dict:
        url = SANDBOX_API + path
        if params:
            url += "?" + urlencode(params)
        try:
            response = _json_request(url, headers=self.headers, retries=3)
        except BotError as exc:
            if path.startswith("/v1/accounts/"):
                resource = "account lookup"
            elif path.startswith("/v1/markets/") and path.endswith("/quote"):
                resource = "market quote"
            elif path.startswith("/v1/markets/"):
                resource = "market lookup"
            elif path == "/v1/positions":
                resource = "open positions lookup"
            elif path == "/v1/orders":
                resource = "working orders lookup"
            else:
                resource = "API read"
            raise BotError(f"MyFundedPerps {resource} failed: {exc}") from exc
        if not isinstance(response, dict) or not isinstance(response.get("data"), (dict, list)):
            raise BotError("MyFundedPerps returned an unexpected response shape.")
        return response["data"]

    def post(self, path: str, body: dict, idempotency_key: str) -> dict:
        try:
            response = _json_request(
                SANDBOX_API + path,
                headers={**self.headers, "Content-Type": "application/json",
                         "Idempotency-Key": idempotency_key},
                body=body,
            )
        except BotError as exc:
            operation = "position reversal" if path.endswith("/reverse") else (
                "position close" if path.endswith("/close") else "order placement"
            )
            raise BotError(f"MyFundedPerps {operation} failed: {exc}") from exc
        if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
            raise BotError("MyFundedPerps returned an unexpected order response.")
        return response["data"]


def latest_signal(now_ms: int | None = None) -> Signal:
    """Get Binance BTCUSDT candles from MyFundedPerps' public market stream."""
    try:
        response = subprocess.run(
            ["node", "bot/fetch_candles.mjs"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BotError(f"Could not retrieve market candles: {type(exc).__name__}") from exc
    if response.returncode != 0:
        reason = response.stderr.strip()[:300]
        raise BotError(f"Could not retrieve MyFundedPerps candles: {reason or 'market stream failed'}.")
    try:
        candles = json.loads(response.stdout)
    except json.JSONDecodeError as exc:
        raise BotError("MyFundedPerps returned malformed candle data.") from exc
    if not isinstance(candles, list):
        raise BotError("MyFundedPerps returned an unexpected candle response.")
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    bars_by_close: dict[int, Candle] = {}
    for row in candles:
        if not isinstance(row, dict):
            raise BotError("MyFundedPerps returned a malformed candle.")
        if (row.get("provider") != "binance" or row.get("symbol") != "BTCUSDT"
                or row.get("interval") != "5m"):
            raise BotError("MyFundedPerps returned candles for a different market or timeframe.")
        try:
            close_time = int(row["closeTime"])
            high = float(row["high"])
            low = float(row["low"])
            close = float(row["close"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BotError("MyFundedPerps returned a malformed candle.") from exc
        if (close_time + 1) % (5 * 60 * 1000) != 0:
            raise BotError("MyFundedPerps returned a candle with an invalid 5-minute close time.")
        if (
            not all(math.isfinite(value) and value > 0 for value in (high, low, close))
            or high < low
            or not low <= close <= high
        ):
            raise BotError("MyFundedPerps returned invalid candle prices.")
        candle = Candle(high, low, close)
        if close_time < now_ms:
            previous = bars_by_close.get(close_time)
            if previous is not None and previous != candle:
                raise BotError("MyFundedPerps returned conflicting candles for one close time.")
            bars_by_close[close_time] = candle
    bars = sorted(bars_by_close.items())
    if len(bars) < 15:
        raise BotError("Not enough closed 5-minute candles to initialize the indicator.")
    if any(
        bars[index][0] - bars[index - 1][0] != 5 * 60 * 1000
        for index in range(1, len(bars))
    ):
        raise BotError("MyFundedPerps candle history contains a missing 5-minute candle.")
    points = calculate([bar for _, bar in bars])
    return Signal(points[-1].direction, bars[-1][0], Decimal(str(bars[-1][1].close)))


def size_for_equity(equity: Decimal, price: Decimal, size_step: Decimal) -> Decimal:
    """Use 98% of total equity at 1x, rounded down to the market size step."""
    if equity <= 0 or price <= 0 or size_step <= 0:
        raise BotError("Account balance, price, and market size step must be positive.")
    units = (
        equity * Decimal("0.98") / price / size_step
    ).to_integral_value(rounding=ROUND_FLOOR)
    size = units * size_step
    if size <= 0:
        raise BotError("Account balance is too small for the market's minimum size step.")
    return size


def _one_market_position(api: SandboxApi) -> dict | None:
    positions = api.get(
        "/v1/positions",
        params={"account_id": api.account_id, "status": "open"},
    )
    if not isinstance(positions, list):
        raise BotError("MyFundedPerps returned an invalid open-positions list.")
    open_positions = [
        p for p in positions
        if isinstance(p, dict) and p.get("status", "open") == "open"
    ]
    unexpected = [p for p in open_positions if p.get("market_id") != MARKET_ID]
    if unexpected:
        raise BotError("Other open account positions found; refusing to allocate the full balance.")
    if len(open_positions) > 1:
        raise BotError("Multiple BTCUSDT positions found; manual reconciliation is required.")
    return open_positions[0] if open_positions else None


def _check_no_working_orders(api: SandboxApi) -> None:
    orders = api.get(
        "/v1/orders",
        params={"account_id": api.account_id, "status": "working", "limit": "100"},
    )
    if not isinstance(orders, list):
        raise BotError("MyFundedPerps returned an invalid working-orders response.")
    if any(isinstance(o, dict) and o.get("market_id") == MARKET_ID for o in orders):
        raise BotError("A BTCUSDT order is still working; waiting instead of duplicating it.")


def _resolve_account_id(api: SandboxApi) -> None:
    accounts = api.get("/v1/accounts")
    if not isinstance(accounts, list):
        raise BotError("MyFundedPerps returned an invalid account list.")
    matches = [
        candidate
        for candidate in accounts
        if isinstance(candidate, dict)
        and (
            candidate.get("id") == api.account_id
            or candidate.get("account_number") == api.account_id
        )
    ]
    if len(matches) != 1:
        raise BotError(
            "MFP_ACCOUNT_ID must exactly match one sandbox account's API id or account number."
        )
    resolved_id = matches[0].get("id")
    if not isinstance(resolved_id, str) or not resolved_id:
        raise BotError("MyFundedPerps account list has no usable account id.")
    api.account_id = resolved_id


def _check_account_and_market(api: SandboxApi) -> tuple[dict, dict]:
    _resolve_account_id(api)
    account = api.get(f"/v1/accounts/{quote(api.account_id, safe='')}")
    if account.get("status") != "active":
        raise BotError("Sandbox account is not active.")
    market = api.get(f"/v1/markets/{quote(MARKET_ID, safe='')}")
    if market.get("market_id") != MARKET_ID or market.get("provider") != "binance":
        raise BotError("The API market identity does not match the configured Binance BTCUSDT market.")
    if market.get("trading_enabled") is not True:
        raise BotError("The sandbox market is not explicitly marked trading-enabled.")
    if Decimal(str(market.get("max_leverage", 0))) < Decimal("1"):
        raise BotError("The market does not allow the requested 1x leverage.")
    return account, market


def _quote(api: SandboxApi, side: str | None = None, size: Decimal | None = None) -> dict:
    path = f"/v1/markets/{quote(MARKET_ID, safe='')}/quote"
    params = None
    if side is not None and size is not None:
        params = {"side": side, "size": str(size)}
    result = api.get(path, params=params)
    if result.get("status") != "ok":
        raise BotError("MyFundedPerps did not return a valid execution quote.")
    return result


def _submit_order(api: SandboxApi, signal: Signal, side: str,
                  size: Decimal, expected_price: Decimal,
                  before_order: Callable[[str], None] | None = None) -> dict:
    suffix = "buy" if side == "buy" else "sell"
    identity = f"kalman-{signal.bar_close_time}-{suffix}"
    if before_order:
        before_order(identity)
    return api.post(
        "/v1/orders",
        {
            "client_order_id": identity,
            "type": "market",
            "account_id": api.account_id,
            "market_id": MARKET_ID,
            "side": side,
            "size": float(size),
            "expected_price": float(expected_price),
            "leverage": 1,
            "margin_mode": "cross",
        },
        idempotency_key=identity,
    )


def _position_log_fields(position: dict | None) -> dict:
    if position is None:
        return {"side": "flat", "size": None, "leverage": None, "margin_mode": None}
    return {
        "side": position.get("side"),
        "size": position.get("size"),
        "leverage": position.get("leverage"),
        "margin_mode": position.get("margin_mode"),
        "status": position.get("status", "open"),
    }


def _order_log_fields(order: dict, side: str) -> dict:
    return {
        "order_id": order.get("id"),
        "status": order.get("status"),
        "side": order.get("side", side),
        "size": order.get("size"),
    }


def trade_signal(
    api: SandboxApi,
    signal: Signal,
    *,
    before_order: Callable[[str], None] | None = None,
    on_event: Callable[..., None] | None = None,
) -> str:
    account, market = _check_account_and_market(api)
    _check_no_working_orders(api)
    position = _one_market_position(api)
    desired = "long" if signal.direction == 1 else "short"
    side = "buy" if desired == "long" else "sell"
    if on_event:
        on_event("position_reconciled", **_position_log_fields(position))

    if position and position.get("side") == desired:
        if (Decimal(str(position.get("leverage", 0))) != Decimal("1")
                or position.get("margin_mode") != "cross"):
            raise BotError("Existing position is not 1x cross; refusing to alter it.")
        return f"Hold {desired}; latest confirmed 5m Kalman direction is unchanged."

    if position:
        position_id = position.get("id")
        if not isinstance(position_id, str) or not position_id:
            raise BotError("Open position has no usable identity.")
        if (Decimal(str(position.get("leverage", 0))) != Decimal("1")
                or position.get("margin_mode") != "cross"):
            raise BotError("Existing position is not 1x cross; refusing to reverse it.")
        expected_price = _quote(api).get("mid")
        if expected_price is None or Decimal(str(expected_price)) <= 0:
            raise BotError("No valid execution midpoint is available to reverse the position.")
        reverse_id = f"kalman-{signal.bar_close_time}-reverse"
        if before_order:
            before_order(reverse_id)
        order = api.post(
            f"/v1/positions/{quote(position_id, safe='')}/reverse",
            {
                "client_order_id": reverse_id,
                "expected_price": float(Decimal(str(expected_price))),
            },
            idempotency_key=reverse_id,
        )
        if on_event:
            on_event("order_response", action="reverse", **_order_log_fields(order, side))
        return (
            f"Submitted sandbox reversal to {desired} (order "
            f"{order.get('id', 'accepted')}); MyFundedPerps reverses the existing position size."
        )

    risk = account.get("risk")
    if not isinstance(risk, dict) or risk.get("marks_complete") is not True:
        raise BotError("Account risk snapshot is incomplete; refusing to size a new position.")
    equity_value = risk.get("equity")
    equity = (
        Decimal(str(equity_value))
        if equity_value is not None
        else Decimal(str(risk.get("available_balance", 0)))
    )
    initial_quote = _quote(api)
    mid = initial_quote.get("mid")
    if mid is None:
        raise BotError("No valid execution midpoint is available to size the new position.")
    price = Decimal(str(mid))
    step = Decimal(str(market.get("size_step", 0)))
    minimum = Decimal(str(market.get("min_size", 0)))
    minimum_notional = Decimal(str(market.get("min_notional", 0)))
    size = size_for_equity(equity, price, step)
    if size < minimum or size * price < minimum_notional:
        raise BotError("Available collateral does not meet market minimum size or notional.")
    firm_quote = _quote(api, side, size)
    if firm_quote.get("fillable") is not True:
        raise BotError("The execution quote says this full-balance order is not fillable.")
    order = _submit_order(api, signal, side, size, price, before_order)
    if on_event:
        on_event("order_response", action="open", **_order_log_fields(order, side))
    return f"Submitted sandbox {desired} market order for {size} BTC (order {order.get('id', 'accepted')})."


def main() -> int:
    try:
        api_key = os.environ.get("MFP_API_KEY", "")
        if not api_key.startswith("fp_test_"):
            raise BotError("Set a sandbox API key beginning with fp_test_ as MFP_API_KEY.")
        signal = latest_signal()
        direction = "LONG" if signal.direction == 1 else "SHORT"
        print(f"Confirmed 5m Kalman direction: {direction}; bar close: {signal.bar_close_time}")
        if os.environ.get("FORCE_DRY_RUN", "").lower() == "true":
            print("Manual dry run: no sandbox orders submitted.")
            return 0
        manual_trade = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        if (
            os.environ.get("ENABLE_SANDBOX_TRADING", "").lower() != "true"
            and not manual_trade
        ):
            print("Trading disabled: set the ENABLE_SANDBOX_TRADING Actions secret to true to enable sandbox orders.")
            return 0
        account_id = os.environ.get("MFP_ACCOUNT_ID", "")
        if not account_id:
            raise BotError("Set MFP_ACCOUNT_ID as an Actions secret before enabling trading.")
        api = SandboxApi(api_key, account_id)
        print(trade_signal(api, signal))
        return 0
    except BotError as exc:
        print(f"Stopped safely: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
