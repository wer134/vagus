import unittest
import json
from pathlib import Path

import paper_api


class RecommendationTests(unittest.TestCase):
    def test_shared_coordinator_and_eni_examples(self):
        path = Path(__file__).resolve().parents[1] / "contracts/paper/v1/examples.json"
        for case in json.loads(path.read_text())["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(case["candidate"], paper_api.recommend(case["input"])["candidate"])

    def setUp(self):
        self.transport = {"latency_ms": 72, "link": "r1-r4", "cost": 10}
        self.edge = {"latency_ms": 48, "workers": 1, "max_workers": 4}
        self.budgets = {"transport": 60, "edge": 40}

    def recommend(self, transport=None, edge=None, **metadata):
        return paper_api.recommend({"observations": {"transport": transport, "edge": edge},
                                    "budgets": self.budgets, **metadata})

    def test_equal_relative_excess_prefers_transport_using_its_observed_link(self):
        self.assertEqual(self.recommend(self.transport, self.edge)["candidate"],
                         {"domain": "transport", "operation": "set_link_cost",
                          "target": "r1-r4", "value": 100})

    def test_largest_actionable_relative_excess_increases_pool_by_one(self):
        result = self.recommend(self.transport, {**self.edge, "latency_ms": 49, "workers": 2})
        self.assertEqual(result["candidate"], {"domain": "edge", "operation": "set_worker_count",
                                               "target": "pool", "value": 3})
        capped = self.recommend(self.transport, {**self.edge, "latency_ms": 180, "workers": 4})
        self.assertEqual(capped["candidate"]["domain"], "transport")

    def test_advises_wait_when_within_dynamic_budgets_or_all_resources_at_limit(self):
        self.budgets = {"transport": 90, "edge": 60}
        within = self.recommend(self.transport, self.edge)
        self.assertIsNone(within["candidate"])
        limits = self.recommend({**self.transport, "latency_ms": 100, "cost": 100},
                                {**self.edge, "latency_ms": 70, "workers": 4})
        self.assertIsNone(limits["candidate"])
        self.assertNotEqual(within["reason"], limits["reason"])

    def test_only_supplied_measurements_drive_advice(self):
        result = self.recommend({"missing": True}, self.edge,
                                scenario="transport", future={"edge": {"latency_ms": 0}})
        self.assertEqual(result["candidate"]["domain"], "edge")
        self.assertIsNone(self.recommend(None, {"missing": True})["candidate"])

    def test_fails_closed_for_invalid_evidence_and_mixed_probe_context(self):
        for t_data, e_data in [({**self.transport, "cost": 13}, self.edge),
                               ({**self.transport, "link": "r1-r10"}, self.edge),
                               (self.transport, {**self.edge, "latency_ms": float("nan")}),
                               ({**self.transport, "tick": 5}, {**self.edge, "tick": 6}),
                               ({**self.transport, "probe_id": "a"}, {**self.edge, "probe_id": "b"})]:
            with self.subTest(t_data=t_data, e_data=e_data):
                with self.assertRaises(paper_api.ApiError):
                    self.recommend(t_data, e_data)
        self.budgets["edge"] = 0
        with self.assertRaises(paper_api.ApiError):
            self.recommend(self.transport, self.edge)


if __name__ == "__main__":
    unittest.main()
