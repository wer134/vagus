import unittest

import pandas as pd

from ddos_benign_control import select_seconds


class BenignControlSelection(unittest.TestCase):
    def test_missing_seconds_are_zero_and_prior_minute_excludes_current_second(self):
        origin = pd.Timestamp("2017-07-03 09:00:00")
        counts = {0: 5, 59: 20, 60: 10, 61: 100, 62: 10}
        counts.update({i: 1 for i in range(100, 220)})
        data = pd.DataFrame(
            {
                "sec": [origin + pd.Timedelta(seconds=i) for i in counts],
                "flow_count": list(counts.values()),
            }
        )
        rows, cutoffs = select_seconds(data, pd.Series([10] * 10 + [20] * 10))
        self.assertFalse(rows.loc[origin + pd.Timedelta(seconds=59), "high_demand"])
        self.assertTrue(rows.loc[origin + pd.Timedelta(seconds=60), "matched"])
        self.assertEqual(rows.loc[origin + pd.Timedelta(seconds=60), "prior_median"], 0)
        self.assertFalse(rows.loc[origin + pd.Timedelta(seconds=61), "matched"])
        self.assertFalse(rows.loc[origin + pd.Timedelta(seconds=160), "high_demand"])
        self.assertEqual(cutoffs["training_q10_q90"], [10, 20])
