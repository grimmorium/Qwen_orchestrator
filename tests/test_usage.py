import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from orchestrator import fmt_rate, new_usage_totals


class TestFmtRate(unittest.TestCase):
    def test_two_decimal_format(self):
        self.assertEqual(fmt_rate(1234, 10), "123.40")

    def test_zero_seconds_returns_zero(self):
        self.assertEqual(fmt_rate(5, 0), "0.00")

    def test_negative_seconds_returns_zero(self):
        self.assertEqual(fmt_rate(5, -1), "0.00")

    def test_rounds_to_two_decimals(self):
        self.assertEqual(fmt_rate(1, 3), "0.33")


class TestNewUsageTotals(unittest.TestCase):
    def test_keys_and_initial_values(self):
        totals = new_usage_totals()
        self.assertEqual(set(totals), {"prompt", "gen", "seconds"})
        self.assertEqual(totals["prompt"], 0)
        self.assertEqual(totals["gen"], 0)
        self.assertEqual(totals["seconds"], 0.0)

    def test_returns_fresh_dict(self):
        first = new_usage_totals()
        second = new_usage_totals()
        self.assertIsNot(first, second)


if __name__ == "__main__":
    unittest.main()