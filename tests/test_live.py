import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from live import LiveRate, WRAP  # noqa: E402


class LiveRateTests(unittest.TestCase):
    def feed(self, lr, key, rate_fn, t0, t1, step=5.0, start_total=0.0):
        """Simulate bzminer: total work grows by rate_fn(t) per second; it reports avg = total/uptime."""
        total, out, t = start_total, None, t0
        while t <= t1:
            out = lr.update(key, t, total / t if t else 0)
            total += rate_fn(t) * step
            t += step
        return out

    def test_steady_rate(self):
        lr = LiveRate()
        live = self.feed(lr, "a", lambda t: 130e12, 5, 600)
        self.assertAlmostEqual(live / 1e12, 130, delta=0.5)

    def test_reacts_to_a_drop_that_the_average_hides(self):
        lr = LiveRate()
        live = self.feed(lr, "a", lambda t: 130e12 if t < 3600 else 117e12, 5, 3600 + 300)
        self.assertAlmostEqual(live / 1e12, 117, delta=0.5)  # the since-start average would still say ~129

    def test_needs_enough_data(self):
        lr = LiveRate()
        self.assertIsNone(lr.update("a", 5, 1e12))
        self.assertIsNone(lr.update("a", 10, 1e12))

    def test_restart_resets(self):
        lr = LiveRate()
        self.feed(lr, "a", lambda t: 130e12, 5, 300)
        self.assertIsNone(lr.update("a", 5, 50e12))   # uptime went backwards

    def test_counter_wrap(self):
        lr = LiveRate()
        rate = 130e12
        t, total, out = 100.0, WRAP - rate * 40, None
        for _ in range(30):
            out = lr.update("a", t, (total % WRAP) / t)
            total += rate * 5
            t += 5
        self.assertAlmostEqual(out / 1e12, 130, delta=0.5)

    def test_bad_input(self):
        lr = LiveRate()
        self.assertIsNone(lr.update("a", None, 5))
        self.assertIsNone(lr.update("a", "x", 5))


if __name__ == "__main__":
    unittest.main()
