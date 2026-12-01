"""One Gemini price list per model (1.110.2): a check moved to another model is counted at that model's price."""
import datetime as dt
import unittest
from unittest import mock

import resource_meter as rm

DEC, NOV, JAN = dt.date(2026, 12, 1), dt.date(2026, 11, 1), dt.date(2027, 1, 1)


class RatesTests(unittest.TestCase):
    def test_each_model(self):
        self.assertEqual(rm.model_rates("gemini-3.8-flash", DEC), (0.75, 3.75))
        self.assertEqual(rm.model_rates("gemini-3.8-flash", JAN), (1.5, 7.5))
        self.assertEqual(rm.model_rates("gemini-4-argon", NOV), (2.0, 10.0))
        self.assertEqual(rm.model_rates("gemini-4-argon", DEC), (4.0, 20.0))
        self.assertEqual(rm.model_rates("gemini-4-neon", DEC), (3.0, 15.0))
        self.assertEqual(rm.model_rates("gemini-4-hydrogen-preview", DEC), (1.5, 7.5))
        self.assertEqual(rm.model_rates("gemini-4-carbon", DEC), (4.0, 20.0))

    def test_unknown_model_never_undercounted(self):
        self.assertEqual(rm.model_rates("gemini-5-something", DEC), (4.0, 20.0))

    def test_peak(self):
        self.assertEqual(rm.peak_rates("gemini-3.8-flash", DEC), (1.5, 7.5))
        self.assertEqual(rm.peak_rates("gemini-4-argon", NOV), (4.0, 20.0))
        self.assertEqual(rm.peak_rates("gemini-4-hydrogen", DEC), (1.5, 7.5))
        self.assertTrue(rm.is_flash("") and rm.is_flash("gemini-flash-latest") and not rm.is_flash("gemini-4-neon"))

    def test_gemini_usd_uses_the_answering_model(self):
        data = lambda m: {"modelVersion": m, "usageMetadata": {"promptTokenCount": 1_000_000, "candidatesTokenCount": 100_000,
                                                               "thoughtsTokenCount": 100_000}}
        with mock.patch.object(rm._dt, "date", wraps=dt.date) as fake:
            fake.today.return_value = DEC
            self.assertAlmostEqual(rm.gemini_usd(data("gemini-4-neon")), 3.0 + 0.2 * 15.0)
            self.assertAlmostEqual(rm.gemini_usd(data("gemini-4-hydrogen")), 1.5 + 0.2 * 7.5)
            self.assertAlmostEqual(rm.gemini_usd(data("gemini-4-argon")), 4.0 + 0.2 * 20.0)
            self.assertAlmostEqual(rm.gemini_usd(data("gemini-3.8-flash")), 0.75 + 0.2 * 3.75)


if __name__ == "__main__":
    unittest.main()
