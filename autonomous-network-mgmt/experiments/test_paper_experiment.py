import unittest
from pathlib import Path
import json
import tempfile
from unittest.mock import patch

from paper_experiment import classify, inputs_for, read_protocol, planned_rows, main
from paper_report import load_rows
from paper_experiment import verify_intent


def step(tick, latency, changed=False):
    return {
        "tick": tick,
        "status": "unknown" if latency is None else "ok",
        "e2e_ms": latency,
        "action": {"domain": "edge"} if changed else None,
        "receipt": {"changed": True} if changed else None,
    }


class ExperimentProtocolTests(unittest.TestCase):
    def test_deployed_budget_must_match_registered_budgets(self):
        p = read_protocol()
        with self.assertRaises(ValueError):
            verify_intent({"budgets": {"transport": 55, "edge": 45}}, p)
        verify_intent({"budgets": {"transport": 60, "edge": 40}}, p)

    def test_new_relapse_starts_only_after_another_confirmed_recovery(self):
        times = [110, 80, 80, 80, 111, 80, 111, 80, 80, 80, 110]
        result = classify(
            [step(i, x) for i, x in enumerate(times)], 100, 0, "both-domains"
        )
        self.assertEqual((3, 2), (result["recovery_tick"], result["relapses"]))

    def test_recovery_requires_three_fresh_ticks_after_a_breach(self):
        trace = [step(i, x) for i, x in enumerate([125, 91, None, 90, 90, 90])]
        result = classify(trace, 100, 0, "both-domains")
        self.assertEqual(("recovered", 5), (result["outcome"], result["ttr"]))

    def test_terminal_states_and_missing_clock(self):
        for values, expected in [
            ([90, 90], "healthy"),
            ([105, 99], "timeout"),
            ([105, None, 99], "insufficient"),
        ]:
            with self.subTest(values=values):
                self.assertEqual(
                    expected,
                    classify(
                        [step(i, x) for i, x in enumerate(values)],
                        100,
                        0,
                        "both-domains",
                    )["outcome"],
                )
        with self.assertRaises(ValueError):
            classify([step(0, 100), step(0, 90)], 100, 0, "normal")

    def test_false_action_and_paired_input(self):
        self.assertEqual(
            1, classify([step(0, 90, True)], 100, 0, "normal")["off_target_changes"]
        )
        p = read_protocol()
        self.assertEqual(420, len(planned_rows(p)))
        self.assertEqual(
            inputs_for(p, "both-domains", 42), inputs_for(p, "both-domains", 42)
        )
        self.assertNotEqual(
            inputs_for(p, "both-domains", 42), inputs_for(p, "both-domains", 43)
        )

    def test_stack_failure_keeps_the_registered_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = Path(directory) / "batch"

            def unavailable(_):
                self.assertTrue((batch / "index.json").is_file())
                return "controlled startup failure"

            with patch("paper_experiment.start_stack", side_effect=unavailable):
                status = main(
                    [
                        "--scenario",
                        "normal",
                        "--seed",
                        "8",
                        "--start-stack",
                        "--out",
                        str(batch),
                    ]
                )
            self.assertEqual(1, status)
            planned = json.loads((batch / "index.json").read_text())["planned"]
            self.assertEqual(["normal.coordinated.8"], planned)
            inputs = json.loads((batch / "inputs" / "normal.8.json").read_text())
            self.assertEqual(inputs_for(read_protocol(), "normal", 8), inputs)
            summary = json.loads((batch / planned[0] / "summary.json").read_text())
            self.assertEqual(
                ("failed", 0), (summary["outcome"], summary["observed_ticks"])
            )
            self.assertIn("startup", summary["error"])
            # Simulate an interrupted writer, between roster creation and its first manifest.
            (batch / "finished.json").unlink()
            for name in ("summary.json", "manifest.json"):
                (batch / planned[0] / name).unlink()
            _, records = load_rows(batch / "index.json")
            self.assertEqual(("failed", 8), (records[0]["outcome"], records[0]["seed"]))


if __name__ == "__main__":
    unittest.main()
