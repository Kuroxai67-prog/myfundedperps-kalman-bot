# MyFundedPerps Kalman bot

Sandbox-first project for the **Kalman Timeframe Compass [SoberLine]** strategy
on BTC/USD perpetuals. The 5-minute Kalman direction is the only intended
trading signal: start in its current direction, then reverse when the direction
changes. Compass/majority signals and higher timeframes are not entry rules.

## Current status

- `bot/kalman.py` implements the indicator's level, velocity, ATR, and
  direction calculation using its Pine Script defaults.
- `bot/worker.py` is the persistent worker entry point. It evaluates completed
  5-minute candles, keeps a SQLite candle/order journal, and recovers interrupted
  attempts by reconciling the sandbox account before it can submit more orders.
- `bot/trader.py` remains the Python strategy/API layer; Node.js and the
  declared `ws` package are used by `bot/fetch_candles.mjs` for market data.
- Tests cover indicator calculations, candle scheduling, state recovery,
  position reconciliation, and sandbox-only order guards.
- GitHub Actions runs tests on pushes, pull requests, and manual runs. Its
  scheduled workflow is signal-only; the deployed worker is the scheduled
  sandbox trading process.
- The trading runner is hard-coded to the sandbox host and rejects live-key
  prefixes. Order execution is opt-in and requires a separate enable secret.

## Important: GitHub Actions is not a 24/7 trading server

GitHub Actions runs short, temporary jobs. Scheduled workflows can start late,
and a five-minute schedule cannot guarantee action at each candle close. It
does not keep a WebSocket connection alive between jobs, and the bot can only
reconcile the latest confirmed direction when a job starts; it cannot guarantee
execution of every intermediate flip if Actions is delayed or unavailable.
The GitHub scheduled workflow is signal-only to avoid competing with EthioDeploy.
Do not manually dispatch a trading run while the deployed worker is active.

## Safety

Never put an API key, account ID, or `.env` file in this public repository or in
chat. In the repository, open **Settings → Secrets and variables → Actions** and
add these repository secrets:

- `MFP_API_KEY`: your sandbox key (must begin with `fp_test_`)
- `MFP_ACCOUNT_ID`: the sandbox account's API `id` or exact account number
- `ENABLE_SANDBOX_TRADING`: set to `true` to authorize the deployed worker to
  submit sandbox orders. The GitHub schedule itself is dry-run.

Manual workflow runs default to dry-run mode; explicitly setting `dry_run` to
`false` authorizes one sandbox strategy pass. Dry runs still need `MFP_API_KEY`
to read authenticated market data, but they do not need `MFP_ACCOUNT_ID` or
submit orders. Scheduled GitHub runs never place orders.

Only trusted people should have write access to this public repository: a person
able to change its workflow could potentially expose configured secrets.
The bot refuses live API keys and uses only the sandbox API host.

Using 98% of total equity at 1x cross margin can still lose a substantial part
of the account's equity. Fees, funding, slippage, and liquidation rules apply. This project does
not add a stop-loss or any extra entry filters.

## Run the indicator tests

Tests and the worker require Python 3.11 or later. The worker also requires
Node.js 22 and the `ws` package to authenticate its market-data WebSocket.

```sh
npm ci
npm test
```

## EthioDeploy Background Worker

Configure a Linux service runtime with Node.js 22 and Python 3.11 available.
Use these commands:

```text
Install command: npm ci
Start command:   npm start
```

`npm start` runs `python3 -m bot.worker`; the worker starts the existing Node.js
candle-fetch client only when it needs market data. Set these environment
variables in EthioDeploy (never put their values in the repository):

- `MFP_API_KEY` — required sandbox key; must begin with `fp_test_`.
- `MFP_ACCOUNT_ID` — required sandbox account id or exact account number.
- `ENABLE_SANDBOX_TRADING` — must be `true` to authorize sandbox orders.
- `BOT_STATE_PATH` — required path for the SQLite journal on a persistent
  mounted volume. The worker refuses to start trading without an explicit path.
- `BOT_DRY_RUN` — optional; set to `true` to evaluate/log candles without
  placing orders.

Use exactly one deployed worker with the same persistent volume. A local SQLite
journal cannot coordinate separate EthioDeploy instances or GitHub Actions.
The worker records an order attempt before sending it and uses a stable
candle-based idempotency key. If the response is lost, it checks open orders
and the actual position; if it cannot prove the result, it pauses trading
instead of blindly resending. Inspect the sandbox and journal before manually
clearing an uncertain attempt.

On SIGTERM or SIGINT the worker stops waiting for new work and closes its
journal. The platform should allow a shutdown grace period. API reads retry
rate limits, server errors, and network failures with capped backoff. Mutating
requests are not automatically retried after an ambiguous outcome.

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
running trading service. A persistent worker can still stop due to host
availability, network/API outages, expired credentials, or an uncertain order
that requires manual reconciliation. It can miss intermediate color changes
while offline and only reconcile to the latest available confirmed candle.
Orders require a valid sandbox key, the correct sandbox account ID, and
`ENABLE_SANDBOX_TRADING=true`. Never share API keys or account credentials in
an issue or chat message.
