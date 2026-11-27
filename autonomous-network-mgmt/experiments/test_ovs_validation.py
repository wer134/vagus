import unittest

from ovs_validation import summarize


class Evidence(unittest.TestCase):
    def test_late_or_duplicate_datagrams_do_not_improve_success(self):
        sent = [
            {"id": "a", "t_ns": 1_000_000, "bytes": 80},
            {"id": "b", "t_ns": 20_000_000, "bytes": 80},
        ]
        rx = [
            {"id": "a", "t_ns": 2_000_000},
            {"id": "a", "t_ns": 3_000_000},
            {"id": "b", "t_ns": 900_000_000},
        ]
        row = summarize(sent, rx)
        self.assertEqual((row["received_in_deadline"], row["late"], row["duplicates"]), (1, 1, 1))
        self.assertEqual(row["p95_ms"], 1.0)
        self.assertEqual(row["missing"], 0)
