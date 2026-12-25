"""Persistent, candle-aligned sandbox worker."""

from __future__ import annotations

import fcntl
import json
import os
import signal as os_signal
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from bot.trader import (
    MARKET_ID,
    SANDBOX_API,
    BotError,
    SandboxApi,
    Signal,
    _one_market_position,
    _check_account_and_market,
    latest_signal,
    trade_signal,
)

CANDLE_MS = 5 * 60 * 1000
CANDLE_GRACE_MS = 2_000
MAX_CANDLE_STALENESS_MS = 90_000
MAX_RETRY_SECONDS = 30


def log_event(event: str, **fields: object) -> None:
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **fields,
    }
    print(json.dumps(record, separators=(",", ":"), default=str), flush=True)


def seconds_until_next_candle(now_ms: int, grace_ms: int = CANDLE_GRACE_MS) -> float:
    next_boundary = (now_ms // CANDLE_MS + 1) * CANDLE_MS
    return max(0.0, (next_boundary + grace_ms - now_ms) / 1000)


def expected_latest_close(now_ms: int) -> int:
    return (now_ms // CANDLE_MS) * CANDLE_MS - 1


class WorkerState:
    """SQLite journal for candle deduplication and uncertain order recovery."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA synchronous = FULL")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS candle_runs (
                candle_close_time INTEGER PRIMARY KEY,
                direction INTEGER NOT NULL CHECK (direction IN (-1, 1)),
                status TEXT NOT NULL CHECK (
                    status IN ('checking', 'attempted', 'uncertain', 'completed', 'skipped')
                ),
                attempted INTEGER NOT NULL DEFAULT 0 CHECK (attempted IN (0, 1)),
                action_key TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.connection.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        self.connection.close()

    def pending_attempt(self) -> sqlite3.Row | None:
        return self.connection.execute(
            """
            SELECT candle_close_time, direction, status, attempted, action_key
            FROM candle_runs
            WHERE attempted = 1 AND status IN ('attempted', 'uncertain')
            ORDER BY candle_close_time
            LIMIT 1
            """
        ).fetchone()

    def reserve(self, candle_close_time: int, direction: int) -> str:
        """Return new/retry, duplicate, or blocked while atomically claiming a candle."""
        now = datetime.now(timezone.utc).isoformat()
        with self.connection:
            pending = self.pending_attempt()
            if pending and pending["candle_close_time"] != candle_close_time:
                return "blocked"

            existing = self.connection.execute(
                "SELECT status, attempted FROM candle_runs WHERE candle_close_time = ?",
                (candle_close_time,),
            ).fetchone()
            if existing:
                if existing["status"] in ("completed", "skipped"):
                    return "duplicate"
                if existing["attempted"]:
                    return "blocked"
                self.connection.execute(
                    "UPDATE candle_runs SET direction = ?, status = 'checking', updated_at = ? "
                    "WHERE candle_close_time = ?",
                    (direction, now, candle_close_time),
                )
                return "retry"

            self.connection.execute(
                """
                UPDATE candle_runs SET status = 'skipped', updated_at = ?
                WHERE attempted = 0 AND status = 'checking' AND candle_close_time < ?
                """,
                (now, candle_close_time),
            )
            self.connection.execute(
                """
                INSERT INTO candle_runs
                    (candle_close_time, direction, status, attempted, updated_at)
                VALUES (?, ?, 'checking', 0, ?)
                """,
                (candle_close_time, direction, now),
            )
            return "new"

    def mark_attempted(self, candle_close_time: int, direction: int, action_key: str) -> None:
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE candle_runs
                SET direction = ?, status = 'attempted', attempted = 1,
                    action_key = ?, updated_at = ?
                WHERE candle_close_time = ? AND attempted = 0
                """,
                (
                    direction,
                    action_key,
                    datetime.now(timezone.utc).isoformat(),
                    candle_close_time,
                ),
            )
            if cursor.rowcount != 1:
                raise BotError("Could not durably record the order attempt; refusing to submit it.")

    def complete(self, candle_close_time: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE candle_runs SET status = 'completed', updated_at = ? "
                "WHERE candle_close_time = ?",
                (datetime.now(timezone.utc).isoformat(), candle_close_time),
            )

    def mark_uncertain(self, candle_close_time: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE candle_runs SET status = 'uncertain', updated_at = ? "
                "WHERE candle_close_time = ? AND attempted = 1",
                (datetime.now(timezone.utc).isoformat(), candle_close_time),
            )


@contextmanager
def acquire_worker_lock(state_path: str | Path) -> Iterator[None]:
    lock_path = Path(f"{Path(state_path).expanduser().resolve()}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = lock_path.open("a")
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BotError("Another worker is already using this state file.") from exc
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


def _working_order_exists(api: SandboxApi) -> bool:
    orders = api.get(
        "/v1/orders",
        params={"account_id": api.account_id, "status": "working", "limit": "100"},
    )
    if not isinstance(orders, list):
        raise BotError("MyFundedPerps returned an invalid working-orders response.")
    return any(
        isinstance(order, dict) and order.get("market_id") == MARKET_ID
        for order in orders
    )


def recover_pending_attempt(
    state: WorkerState,
    api: SandboxApi,
    emit: Callable[..., None] = log_event,
) -> bool:
    """Resolve an interrupted mutation from exchange state; never blindly resend it."""
    pending = state.pending_attempt()
    if pending is None:
        return True

    candle_close_time = int(pending["candle_close_time"])
    desired = "long" if int(pending["direction"]) == 1 else "short"
    _check_account_and_market(api)
    position = _one_market_position(api)
    working = _working_order_exists(api)
    position_side = position.get("side") if position else "flat"
    emit(
        "recovery_reconciliation",
        candle_close_time=candle_close_time,
        intended_side=desired,
        position_side=position_side,
        working_order=working,
        position={
            "side": position_side,
            "size": position.get("size") if position else None,
            "leverage": position.get("leverage") if position else None,
            "margin_mode": position.get("margin_mode") if position else None,
        },
    )

    if not working and position_side == desired:
        state.complete(candle_close_time)
        emit("recovered_order", candle_close_time=candle_close_time, side=desired)
        return True

    if not working:
        state.mark_uncertain(candle_close_time)
    return False


def _wait(stop_event: threading.Event, seconds: float) -> None:
    if seconds > 0:
        stop_event.wait(seconds)


def _validate_worker_environment(env: dict[str, str]) -> tuple[str, str, str, bool]:
    api_key = env.get("MFP_API_KEY", "")
    if not api_key.startswith("fp_test_"):
        raise BotError("Sandbox worker requires MFP_API_KEY beginning with fp_test_.")
    if not env.get("MFP_ACCOUNT_ID", "").strip():
        raise BotError("MFP_ACCOUNT_ID is required for the sandbox worker.")
    if env.get("ENABLE_SANDBOX_TRADING", "").lower() != "true":
        raise BotError("Set ENABLE_SANDBOX_TRADING=true to explicitly enable sandbox orders.")
    state_path = env.get("BOT_STATE_PATH", "").strip()
    if not state_path:
        raise BotError("BOT_STATE_PATH must point to a persistent SQLite file.")
    dry_run = env.get("BOT_DRY_RUN", "").lower() == "true"
    return api_key, env["MFP_ACCOUNT_ID"], state_path, dry_run


def run_worker(
    stop_event: threading.Event,
    *,
    env: dict[str, str] | None = None,
    clock: Callable[[], float] = time.time,
    fetch_signal: Callable[..., Signal] = latest_signal,
    api_factory: Callable[[str, str], SandboxApi] = SandboxApi,
    wait: Callable[[threading.Event, float], None] = _wait,
) -> None:
    config = _validate_worker_environment(dict(os.environ if env is None else env))
    api_key, account_id, state_path, dry_run = config
    if SANDBOX_API != "https://sandbox.myfundedperpetuals.com":
        raise BotError("Trading endpoint is not the fixed MyFundedPerps sandbox host.")

    api = api_factory(api_key, account_id)
    state = WorkerState(state_path)
    failures = 0
    log_event(
        "worker_started",
        market=MARKET_ID,
        timeframe="5m",
        trading_environment="sandbox",
        dry_run=dry_run,
        state_path=str(state.path),
    )
    try:
        while not stop_event.is_set():
            now_ms = int(clock() * 1000)
            try:
                candle_signal = fetch_signal(now_ms=now_ms)
                expected_close = expected_latest_close(now_ms)
                log_event(
                    "signal_evaluated",
                    candle_close_time=candle_signal.bar_close_time,
                    expected_latest_close=expected_close,
                    signal="long" if candle_signal.direction == 1 else "short",
                    close_price=str(candle_signal.price),
                )
                if expected_close - candle_signal.bar_close_time > MAX_CANDLE_STALENESS_MS:
                    raise BotError("Latest completed candle is stale; waiting for fresh market data.")

                if state.pending_attempt():
                    if not recover_pending_attempt(state, api):
                        log_event(
                            "order_reconciliation_required",
                            candle_close_time=candle_signal.bar_close_time,
                            action="paused_without_resubmitting",
                        )
                        failures += 1
                        wait(
                            stop_event,
                            min(2**(failures - 1), MAX_RETRY_SECONDS),
                        )
                        continue

                reservation = state.reserve(
                    candle_signal.bar_close_time,
                    candle_signal.direction,
                )
                if reservation == "blocked":
                    log_event(
                        "candle_blocked",
                        candle_close_time=candle_signal.bar_close_time,
                        reason="unresolved_prior_order_attempt",
                    )
                    failures += 1
                    wait(stop_event, min(2**(failures - 1), MAX_RETRY_SECONDS))
                    continue
                if reservation == "duplicate":
                    log_event(
                        "duplicate_candle_skipped",
                        candle_close_time=candle_signal.bar_close_time,
                    )
                    failures = 0
                    wait(stop_event, seconds_until_next_candle(int(clock() * 1000)))
                    continue

                if dry_run:
                    state.complete(candle_signal.bar_close_time)
                    log_event(
                        "dry_run_complete",
                        candle_close_time=candle_signal.bar_close_time,
                    )
                else:
                    def before_order(action_key: str) -> None:
                        state.mark_attempted(
                            candle_signal.bar_close_time,
                            candle_signal.direction,
                            action_key,
                        )
                        log_event(
                            "order_attempt_recorded",
                            candle_close_time=candle_signal.bar_close_time,
                            action_key=action_key,
                        )

                    def emit(event: str, **fields: object) -> None:
                        log_event(
                            event,
                            candle_close_time=candle_signal.bar_close_time,
                            signal="long" if candle_signal.direction == 1 else "short",
                            **fields,
                        )

                    result = trade_signal(
                        api,
                        candle_signal,
                        before_order=before_order,
                        on_event=emit,
                    )
                    state.complete(candle_signal.bar_close_time)
                    log_event(
                        "candle_processed",
                        candle_close_time=candle_signal.bar_close_time,
                        signal="long" if candle_signal.direction == 1 else "short",
                        result=result,
                    )
                failures = 0
                wait(stop_event, seconds_until_next_candle(int(clock() * 1000)))
            except BotError as exc:
                failures += 1
                log_event(
                    "worker_error",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    retry_in_seconds=min(2**(failures - 1), MAX_RETRY_SECONDS),
                )
                wait(
                    stop_event,
                    min(
                        2**(failures - 1),
                        MAX_RETRY_SECONDS,
                        seconds_until_next_candle(int(clock() * 1000)),
                    ),
                )
    finally:
        state.close()
        log_event("worker_stopped")


def main() -> int:
    stop_event = threading.Event()

    def request_shutdown(signum: int, _frame: object) -> None:
        log_event("shutdown_requested", signal=signum)
        stop_event.set()

    os_signal.signal(os_signal.SIGTERM, request_shutdown)
    os_signal.signal(os_signal.SIGINT, request_shutdown)
    state_path = os.environ.get("BOT_STATE_PATH", "")
    try:
        if not state_path:
            raise BotError("BOT_STATE_PATH must point to a persistent SQLite file.")
        with acquire_worker_lock(state_path):
            run_worker(stop_event)
        return 0
    except BotError as exc:
        log_event("worker_fatal", error_type=type(exc).__name__, message=str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
