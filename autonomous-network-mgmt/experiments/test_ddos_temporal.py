import csv
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from ddos_temporal import aggregate, scores


class TemporalIsolation(unittest.TestCase):
    def test_deduplication_late_rows_purge_and_mixed_labels(self):
        with tempfile.TemporaryDirectory() as root:
            files = []
            for day, order in [
                ("2018-11-03", [5, 7, 0, 2, 4, 6, 8, 9, 1, 3, 1]),
                ("2018-12-01", [2, 1, 0]),
            ]:
                p = Path(root) / (day + ".csv")
                files.append(p)
                with p.open("w") as handle:
                    w = csv.writer(handle)
                    w.writerow(
                        [
                            "Flow ID",
                            " Source IP",
                            " Timestamp",
                            " Flow Duration",
                            " Total Fwd Packets",
                            " Total Backward Packets",
                            " SYN Flag Count",
                            " Flow Packets/s",
                            " Label",
                        ]
                    )
                    for n in order:
                        t = datetime.fromisoformat(day) + timedelta(seconds=n)
                        w.writerow(
                            [
                                f"key{n}",
                                "a",
                                t,
                                2_000_000 if n == 6 else 0,
                                1,
                                0,
                                0,
                                "Infinity",
                                "BENIGN",
                            ]
                        )
                        if n == 2:
                            w.writerow(["other", "b", t, 0, 2, 0, 1, "Infinity", "Syn"])
            frame, audit = aggregate(files)
            self.assertEqual(audit["removed_duplicates"], 1)
            self.assertEqual(audit["purged_boundary_flows"], 1)
            self.assertEqual(
                frame.groupby("split").size().to_dict(), {"train": 6, "tune": 3, "holdout": 3}
            )
            mixed = frame[(frame.split == "holdout") & (frame.flow_count == 2)].iloc[0]
            self.assertEqual(mixed.pkt_rate, 3)
            self.assertEqual(list(mixed.labels), ["Syn"])
            self.assertEqual(scores([True, False], [True, True])["fp"], 1)


if __name__ == "__main__":
    unittest.main()
