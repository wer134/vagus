import unittest
from network_experiment import score, workloads, matrix

class ScoringTest(unittest.TestCase):
    def test_recovery_uses_consecutive_issue_order_and_clock_at_last_completion(self):
        rows = []
        for tick, delay in enumerate([25, 25, 25, 25, 25, 164, 25, 25, 25, 25]):
            for flow in ('A', 'B'):
                value = delay if flow == 'A' else 25
                end = tick * 100 + value
                rows.append((flow, tick, end))
        trace = [{'tick': t, 'completed': [], 'receipt': None} for t in range(10)]
        for flow, tick, end in rows:
            trace[int((end - 1) // 100)]['completed'].append({
                'flow_id': flow, 'issue_tick': tick, 'ingress_ms': tick * 100, 'exit_ms': end})
        result = score(trace, horizon=10)
        self.assertEqual(result['A']['outcome'], 'recovered')
        self.assertEqual(result['A']['first_breach_tick'], 5)
        self.assertEqual(result['A']['recovery_issue_tick'], 8)
        self.assertEqual(result['A']['first_observed_breach_ms'], 700)
        self.assertEqual(result['A']['recovery_ms_observed'], 200)
        self.assertEqual(result['B']['violations'], 0)
        self.assertEqual(result['B']['scheduled'], 5)

    def test_right_censoring_is_not_a_healthy_request(self):
        trace = [{'tick': i, 'completed': [], 'receipt': None} for i in range(9)]
        trace[-1]['outstanding'] = [f"run/{f}/{t}" for f in ("A","B") for t in range(9)]
        result = score(trace, horizon=9)['B']
        self.assertEqual(result['violations'], 4)
        self.assertEqual(result['censored'], 4)
        self.assertEqual(result['unknown'], 0)
        self.assertIsNone(result['p95_ms'])

    def test_unreported_completion_is_missing_without_a_resource_censor_witness(self):
        trace = [{'tick':i, 'completed':[], 'receipt':None, 'outstanding':[]} for i in range(9)]
        outcome = score(trace, horizon=9)['A']
        self.assertEqual(outcome['missing'], 4)
        self.assertEqual(outcome['violations'], 0)
        self.assertEqual(outcome['outcome'], 'insufficient')

    def test_missing_final_latency_preserves_witnessed_breach(self):
        trace = [{'tick': t, 'completed':[], 'outstanding':[]} for t in range(9)]
        trace[5]['outstanding'] = ['run/A/5']
        for t in (6,7,8):
            trace[t]['completed'].append(dict(flow_id='A', issue_tick=t, ingress_ms=t*100, exit_ms=t*100+25))
        a = score(trace,horizon=9)['A']
        self.assertEqual((a['missing'], a['violations'], a['outcome']), (1,1,'recovered'))

    def test_inputs_are_paired_across_modes_and_seeds_are_disjoint(self):
        self.assertEqual(len(matrix('pilot')), 72)
        self.assertEqual(len(matrix('main')), 480)
        self.assertEqual(workloads(50), workloads(50))
        self.assertNotEqual(workloads(50), workloads(2000))
