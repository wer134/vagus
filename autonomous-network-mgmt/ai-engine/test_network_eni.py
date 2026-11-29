import unittest
from paper_api import dispatch
from simulation.paper_http import ApiError

class NetworkEniTest(unittest.TestCase):
    def request(self, **extra):
        body = dict(run_id='r', tick=3, probe_id='r/A/2', flow_id='A', link='r1-r4', cost=10,
                    links=['r1-r4'], budget_ms=60, transport_ms=75)
        return dispatch('/v2/recommend', body | extra)

    def test_recommends_only_the_registered_link_of_the_managed_probe(self):
        self.assertEqual(self.request()['candidate'], {'link':'r1-r4', 'cost':100})
        self.assertIsNone(self.request(transport_ms=60)['candidate'])
        with self.assertRaises(ApiError):
            self.request(links=['r2-r3'])
        with self.assertRaises(ApiError):
            self.request(flow_id='B')
        with self.assertRaises(ApiError):
            self.request(load='bottleneck')
