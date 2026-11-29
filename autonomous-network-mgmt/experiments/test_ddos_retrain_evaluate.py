import unittest

import pandas as pd
from ddos_retrain_evaluate import endpoints, validate_blind


class BlindEndpointsTest(unittest.TestCase):
    def frame(self):
        groups = []
        for cohort, day, count in (
            ("ldap", "2018-12-01", 40),
            ("friday", "2017-07-07", 40),
            ("tuesday", "2017-07-04", 40),
        ):
            groups.append(
                pd.DataFrame(
                    {
                        "cohort": cohort,
                        "split": "blind",
                        "sec": pd.date_range(day, periods=count, freq="s"),
                        "positive": cohort != "tuesday",
                        "eligible": True,
                        "matched": cohort == "tuesday",
                        "alarm": [
                            i < (2 if cohort == "tuesday" else 30) for i in range(count)
                        ],
                    }
                )
            )
        return pd.concat(groups, ignore_index=True)

    def test_applies_separate_inclusive_gates(self):
        data = self.frame()
        limits = {
            "ldap_recall_min": 0.75,
            "friday_ddos_recall_min": 0.75,
            "tuesday_matched_benign_fpr_max": 0.05,
            "min_seconds_each": 30,
        }
        result = endpoints(data, "alarm", limits)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(
            result["measures"]["tuesday_matched_benign_fpr"]["numerator"], 2
        )
        data.loc[40, "alarm"] = False
        self.assertEqual(endpoints(data, "alarm", limits)["status"], "fail")
        data.loc[40:60, "eligible"] = False
        result = endpoints(data, "alarm", limits)
        self.assertEqual(
            result["measures"]["friday_ddos_recall"]["status"], "insufficient"
        )
        self.assertEqual(result["status"], "insufficient")

    def test_duplicate_or_development_input_is_rejected(self):
        data = self.frame()
        validate_blind(data)
        with self.assertRaises(ValueError):
            validate_blind(pd.concat([data, data.iloc[:1]]))
        data.loc[0, "cohort"] = "nov"
        with self.assertRaises(ValueError):
            validate_blind(data)

    def test_exclusions_do_not_leak_into_denominator(self):
        data = self.frame()
        data.loc[80, "eligible"] = False
        data.loc[81, "matched"] = False
        result = endpoints(
            data,
            "alarm",
            {
                "ldap_recall_min": 0.75,
                "friday_ddos_recall_min": 0.75,
                "tuesday_matched_benign_fpr_max": 0.05,
                "min_seconds_each": 30,
            },
        )
        m = result["measures"]["tuesday_matched_benign_fpr"]
        self.assertEqual((m["numerator"], m["denominator"]), (0, 38))
