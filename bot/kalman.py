"""Pine-compatible Kalman trend calculation for confirmed OHLC candles."""

from dataclasses import dataclass
from math import sqrt
from typing import Iterable


@dataclass(frozen=True)
class Candle:
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class KalmanPoint:
    level: float
    direction: int
    atr: float | None


def _gains(responsiveness: float) -> tuple[float, float]:
    r = (4 + responsiveness - sqrt(8 * responsiveness + responsiveness**2)) / 4
    alpha = 1 - r**2
    beta = 2 * (2 - alpha) - 4 * sqrt(1 - alpha)
    return alpha, beta


def calculate(
    candles: Iterable[Candle],
    responsiveness: float = 0.015,
    atr_length: int = 14,
    dead_band: float = 0.10,
) -> list[KalmanPoint]:
    """Return the Kalman level, direction and ATR for each candle in order.

    Candles must be supplied chronologically and should represent closed bars.
    Direction starts long, as in the Pine Script, and changes only when the
    filtered velocity crosses the ATR-scaled dead band.
    """
    if not 0.005 <= responsiveness <= 2.0:
        raise ValueError("responsiveness must be between 0.005 and 2.0")
    if atr_length < 1:
        raise ValueError("atr_length must be at least 1")
    if dead_band < 0:
        raise ValueError("dead_band cannot be negative")

    alpha, beta = _gains(responsiveness)
    results: list[KalmanPoint] = []
    true_ranges: list[float] = []
    previous_close: float | None = None
    atr: float | None = None
    level: float | None = None
    velocity = 0.0
    direction = 1

    for candle in candles:
        if candle.high < candle.low:
            raise ValueError("candle high cannot be below its low")

        if previous_close is None:
            true_range = candle.high - candle.low
        else:
            true_range = max(
                candle.high - candle.low,
                abs(candle.high - previous_close),
                abs(candle.low - previous_close),
            )
        previous_close = candle.close

        if atr is None:
            true_ranges.append(true_range)
            if len(true_ranges) == atr_length:
                atr = sum(true_ranges) / atr_length
        else:
            atr = (atr * (atr_length - 1) + true_range) / atr_length

        if level is None:
            level = candle.close
        else:
            prediction = level + velocity
            residual = candle.close - prediction
            level = prediction + alpha * residual
            velocity += beta * residual

        if atr is not None:
            if direction == 1 and velocity < -dead_band * atr:
                direction = -1
            elif direction == -1 and velocity > dead_band * atr:
                direction = 1

        results.append(KalmanPoint(level, direction, atr))

    return results
