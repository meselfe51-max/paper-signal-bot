import unittest

import bot
import strategy


def series(prices):
    return [{"t": i * 86400, "c": p} for i, p in enumerate(prices)]


class StrategyTests(unittest.TestCase):
    def test_uptrend_is_bought_and_downtrend_is_not(self):
        up = strategy.analyze(series([100 * 1.01 ** i for i in range(400)]))
        down = strategy.analyze(series([100 * 0.99 ** i for i in range(400)]))
        self.assertGreater(up["score"], 0.9)
        self.assertEqual(down["score"], 0)

    def test_btc_filter_blocks_all_buys(self):
        a = {"score": 1.0, "vol": 0.5}
        self.assertEqual(strategy.target_weights({"X": a}, False)["X"], 0)
        self.assertLessEqual(strategy.target_weights({"X": a}, True)["X"], strategy.MAX_WEIGHT)

    def test_short_history_is_safe(self):
        self.assertIsNone(strategy.analyze(series([1] * 20)))


class WalletTests(unittest.TestCase):
    def test_round_trip_costs_fees_and_is_recorded(self):
        st = bot.new_state()
        bot.buy(st, "ETH/USD", 100, 2000, 0)
        _, _, rec = bot.sell(st, "ETH/USD", 0, 2000, 1, "x", close_all=True)
        self.assertLess(st["balance"], bot.START_BALANCE)
        self.assertAlmostEqual(st["balance"] - bot.START_BALANCE, rec["net"])
        self.assertFalse(st["open"])

    def test_old_position_is_converted(self):
        st = bot.new_state()
        st["open"] = {"ETH/USD": {"size": 100.0, "entry": 1600.0, "opened": 0, "sl": 1500}}
        st = bot.fill_defaults(st)
        self.assertAlmostEqual(st["open"]["ETH/USD"]["qty"], 100 / 1600)


if __name__ == "__main__":
    unittest.main()
