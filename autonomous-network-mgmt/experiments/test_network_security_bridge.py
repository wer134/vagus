import unittest
from network_security_bridge import SecurityBridge, event_key

class ScopedAdapterTest(unittest.TestCase):
    def test_requires_registered_ticket_and_replays_one_device_receipt(self):
        bridge = SecurityBridge('ovs')
        evidence = {'runId':'run', 'observationId':'sample'}
        count = []
        key = event_key('ovs', 'apply_fixed', evidence)
        def install():
            count.append(True)
            return {'count':len(count)}
        ticket = bridge.arm(evidence, install)
        command = dict(run_id='run', kind='ovs', operation='apply_fixed',
                       event_key=key, command_id='ovs/'+key, evidence=evidence, ticket=ticket)
        with self.assertRaises(ValueError):
            bridge.device('/apply', command | {'ticket':'wrong'})
        first = bridge.device('/apply', command)
        self.assertTrue(first['applied'])
        self.assertEqual(first, bridge.device('/apply', command))
        self.assertEqual(count, [True])
        with self.assertRaises(ValueError):
            bridge.arm(evidence | {'changed':True}, install)
