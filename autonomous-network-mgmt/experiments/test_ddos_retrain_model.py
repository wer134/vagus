import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from ddos_retrain_model import (
    ARMS,
    FEATURES,
    fit,
    flag,
    score_frame,
    training_weights,
    tune,
)


class ModelTests(unittest.TestCase):
    def test_dual_cap_and_tied_scores(self):
        cohort = np.repeat([0, 1, 2], [2, 20, 19])
        groups = [cohort == k for k in range(3)]
        values = np.zeros(len(cohort))
        values[[0, 1, 2, -1]] = [1, 0.8, 1, 0.8]
        result = tune(values, groups)
        self.assertEqual(
            (
                result["threshold"],
                result["nov_tp"],
                result["nov_fp"],
                result["monday_fp"],
            ),
            (1, 1, 1, 0),
        )

    def test_no_alert_threshold(self):
        groups = [np.arange(3) == i for i in range(3)]
        self.assertEqual(
            tune(np.ones(3), groups)["threshold"], np.nextafter(1.0, np.inf)
        )

    def test_offline_fit_roundtrip(self):
        root = Path(__file__).parent
        provenance = root / "results/paper"
        # Exercise the public API on synthetic data and the original audited comparator.
        protocol = provenance / "ddos-retraining-v1/protocol.json"
        archive = provenance / "network-validation/ddos/windows.csv"
        if not protocol.exists() or not archive.exists():
            self.skipTest("Local historical validation artifacts unavailable")
        rows = []
        for cohort in ["nov", "monday"]:
            for split in ["train", "tune"]:
                for j in range(60):
                    positive = cohort == "nov" and j % 2 == 0
                    row = dict.fromkeys(FEATURES, 20.0 if positive else 2.0)
                    rows.append(
                        dict(
                            row,
                            sec=f"{split}-{j}",
                            cohort=cohort,
                            split=split,
                            positive=positive,
                            eligible=True,
                            matched=cohort == "monday",
                            legacy_rate_sum=3.0,
                        )
                    )
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            data = out / "development.csv"
            frame = pd.DataFrame(rows)
            frame.to_csv(data, index=False)
            args = Namespace(
                protocol=protocol,
                historical=archive,
                development=data,
                windows_source=Path(__file__),
                output=out,
            )
            with redirect_stdout(StringIO()):
                fit(args)
            sample = frame.iloc[[7, 1, 3]]
            scored = score_frame(joblib.load(out / "detector.joblib"), sample)
            self.assertEqual(scored.index.tolist(), sample.index.tolist())
            self.assertEqual(
                set(scored),
                set(ARMS) | {"legacy_rules", "legacy_forest", "legacy_combined"},
            )
            self.assertTrue(scored.dtypes.eq(bool).all())
            with self.assertRaises(FileExistsError):
                fit(args)

    def test_weights_and_flags(self):
        f = pd.DataFrame(
            {
                "positive": flag(pd.Series(["true", "false", "0", "False"])),
                "cohort": ["nov", "nov", "monday", "monday"],
            }
        )
        np.testing.assert_equal(training_weights(f), [2.0, 1.0, 0.5, 0.5])
        with self.assertRaises(ValueError):
            flag(pd.Series(["unknown"]))


if __name__ == "__main__":
    unittest.main()
