import unittest

from bot.kalman import Candle, calculate


def candle(close: float, width: float = 1.0) -> Candle:
    return Candle(high=close + width, low=close - width, close=close)


class KalmanTests(unittest.TestCase):
    def test_initial_direction_and_atr_warmup(self) -> None:
        points = calculate([candle(100 + i) for i in range(14)])

        self.assertEqual(points[0].level, 100)
        self.assertEqual(points[0].direction, 1)
        self.assertIsNone(points[12].atr)
        self.assertEqual(points[13].atr, 2)

    def test_direction_reverses_after_sustained_price_reversal(self) -> None:
        closes = list(range(100, 141)) + list(range(139, 89, -1)) + list(range(91, 141))
        points = calculate([candle(float(close)) for close in closes])

        transitions = [
            point.direction
            for index, point in enumerate(points)
            if index == 0 or point.direction != points[index - 1].direction
        ]
        self.assertEqual(transitions, [1, -1, 1])

    def test_invalid_candle_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "high"):
            calculate([Candle(high=1, low=2, close=1)])


if __name__ == "__main__":
    unittest.main()
