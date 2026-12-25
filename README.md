# MyFundedPerps Kalman bot

Sandbox-first project for the **Kalman Timeframe Compass [SoberLine]** strategy
on BTC/USD perpetuals. The 5-minute Kalman direction is the only intended
trading signal: start in its current direction, then reverse when the direction
changes. Compass/majority signals and higher timeframes are not entry rules.

## Current status

- `bot/kalman.py` implements the indicator's level, velocity, ATR, and
  direction calculation using its Pine Script defaults.
- The tests check startup, ATR warm-up, and direction reversals.
- GitHub Actions runs those tests on pushes, pull requests, and manual runs.
- **No API client or order placement is enabled.** The official API site was
  unreachable during setup, so endpoint and market details still need
  verification before any account can be connected.

## Important: GitHub Actions is not a 24/7 trading server

GitHub Actions runs short, temporary jobs. Scheduled workflows can start late,
and a five-minute schedule cannot guarantee action at each candle close. It
also does not keep a WebSocket connection alive between jobs. It is suitable
for testing this project, but not a dependable way to execute a strategy that
must react to every 5-minute candle.

## Safety

Never put an API key, account ID, or `.env` file in this public repository or in
chat. If API access is added later, use a sandbox-only key with the minimum
permissions available and store it in GitHub Actions secrets. Do not enable live
trading without separately reviewing the API contract, order sizing, and
failure/recovery behavior.

Using 100% of available equity at 1x cross margin can still lose the account's
equity. Fees, funding, slippage, and liquidation rules apply. This project does
not add a stop-loss or any extra entry filters.

## Run the indicator tests

Requires Python 3.11 or later; no third-party packages are needed.

```sh
python -m unittest discover -s tests -v
```

## Before sandbox API integration

We still need to verify the exact API market ID, candle feed and candle-close
semantics, account/position endpoints, order sizing rules, and sandbox key
behavior against MyFundedPerps' official documentation. Do not share API keys
or account credentials in an issue or chat message.
