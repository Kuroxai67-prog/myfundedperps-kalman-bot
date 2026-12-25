# MyFundedPerps Kalman bot

Sandbox-first project for the **Kalman Timeframe Compass [SoberLine]** strategy
on BTC/USD perpetuals. The 5-minute Kalman direction is the only intended
trading signal: start in its current direction, then reverse when the direction
changes. Compass/majority signals and higher timeframes are not entry rules.

## Current status

- `bot/kalman.py` implements the indicator's level, velocity, ATR, and
  direction calculation using its Pine Script defaults.
- The tests check startup, ATR warm-up, direction reversals, and sandbox-only
  account sizing guards.
- GitHub Actions runs tests on pushes, pull requests, and manual runs. A
  separate scheduled workflow provides best-effort sandbox execution.
- The trading runner is hard-coded to the sandbox host and rejects live-key
  prefixes. Order execution is opt-in and requires a separate enable secret.

## Important: GitHub Actions is not a 24/7 trading server

GitHub Actions runs short, temporary jobs. Scheduled workflows can start late,
and a five-minute schedule cannot guarantee action at each candle close. It
does not keep a WebSocket connection alive between jobs, and the bot can only
reconcile the latest confirmed direction when a job starts; it cannot guarantee
execution of every intermediate flip if Actions is delayed or unavailable.

## Safety

Never put an API key, account ID, or `.env` file in this public repository or in
chat. In the repository, open **Settings → Secrets and variables → Actions** and
add these repository secrets:

- `MFP_API_KEY`: your sandbox key (must begin with `fp_test_`)
- `MFP_ACCOUNT_ID`: the sandbox account's API `id` or exact account number
- `ENABLE_SANDBOX_TRADING`: set to `true` only when you want scheduled jobs to
  submit sandbox orders. Leave it unset or set it to another value for signal
  logging without trades.

Manual workflow runs default to dry-run mode; explicitly setting `dry_run` to
`false` authorizes one sandbox strategy pass. Dry runs still need `MFP_API_KEY`
to read authenticated market data, but they do not need `MFP_ACCOUNT_ID` or
submit orders. Scheduled runs submit orders only when the enable secret above
is `true`.

Only trusted people should have write access to this public repository: a person
able to change its workflow could potentially expose configured secrets.
The bot refuses live API keys and uses only the sandbox API host.

Using 98% of total equity at 1x cross margin can still lose a substantial part
of the account's equity. Fees, funding, slippage, and liquidation rules apply. This project does
not add a stop-loss or any extra entry filters.

## Run the indicator tests

Tests require Python 3.11 or later. The trading runner uses Node.js 22 and the
`ws` package to authenticate its WebSocket connection.

```sh
python -m unittest discover -s tests -v
```

## Trading behavior and limitations

The strategy uses closed Binance BTCUSDT perpetual 5-minute candles received
from MyFundedPerps' public market-data WebSocket, the indicator defaults, and
the latest confirmed direction. It opens in that
direction when flat and uses MyFundedPerps' dedicated position-reverse API when
an opposite direction is observed. The provider's reverse operation preserves
the existing position size (it submits twice that size to close and reopen on
the opposite side); it does not recalculate the 98% size during a reversal.
Execution uses MyFundedPerps sandbox market/account/position/order endpoints,
1x cross margin, and sizes from 98% of total equity rounded down to the market
size step. It does not add a stop-loss, indicator filter, or
confirmation delay. A 98%-equity order can still be rejected if fees or
provider rules require additional collateral.

The position-reversal endpoint has been exercised successfully in the sandbox,
but GitHub Actions remains a best-effort scheduler rather than a continuously
running trading service. Orders require a valid sandbox key, the correct
sandbox account ID, and `ENABLE_SANDBOX_TRADING=true`. Never share API keys or
account credentials in an issue or chat message.
