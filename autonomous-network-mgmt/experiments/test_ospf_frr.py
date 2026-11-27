import unittest
from ospf_frr import installed_hops, changed_lsas, read_neighbor


class FrrReadback(unittest.TestCase):
    def test_only_installed_active_hops_for_exact_prefix(self):
        good = {
            "installed": True,
            "selected": True,
            "nexthops": [
                {"active": True, "fib": True, "ip": "r2"},
                {"active": False, "ip": "other"},
            ],
        }
        self.assertEqual(installed_hops({"dst": [good]}, "dst"), ["r2"])
        self.assertEqual(installed_hops({"0.0.0.0/0": [good]}, "dst"), [])
        self.assertIsNone(installed_hops(None, "dst"))

    def test_full_peer_and_snapshot_age_is_not_a_new_event(self):
        prior = {}
        raw = {
            "areas": {
                "a": {
                    "routerLinkStates": [
                        {
                            "lsId": "r2",
                            "advertisedRouter": "r2",
                            "sequenceNumber": "80000001",
                            "checksum": "7",
                            "lsaAge": 3,
                        }
                    ]
                }
            },
            "routerId": "r1",
        }
        a = changed_lsas(raw, prior, "run", "sample1", 1, 2)
        self.assertEqual(a[0]["sequence"], 0x80000001)
        raw["areas"]["a"]["routerLinkStates"][0]["lsaAge"] += 1
        self.assertEqual(changed_lsas(raw, prior, "run", "sample2", 2, 3), [])
        self.assertTrue(read_neighbor({"neighbors": {"r2": [{"converged": "Full"}]}}, "r2"))
        self.assertFalse(read_neighbor({"neighbors": {}}, "r2"))
        self.assertIsNone(read_neighbor(None, "r2"))


class ReceiverEvidence(unittest.TestCase):
    def test_receiver_and_sender_must_agree_on_request_id(self):
        from ospf_verify import verify_receiver

        sent = [
            {"probe": {"requestId": "once", "status": "response"}},
            {"probe": {"requestId": "timeout", "status": "deadline"}},
        ]
        self.assertEqual(
            verify_receiver(sent, [{"requestId": "once"}]),
            {"issued": 2, "received": 1, "deadlines": 1, "receivedWithoutAck": 0},
        )
        with self.assertRaises(ValueError):
            verify_receiver(sent, [{"requestId": "timeout"}])
        with self.assertRaises(ValueError):
            verify_receiver(sent, [{"requestId": "once"}, {"requestId": "once"}])


class BrokerEvidence(unittest.TestCase):
    def test_command_and_reply_must_refer_to_same_request(self):
        from ospf_verify import verify_transport

        body = dict(run_id="run", event_key="key", command_id="ospf/key", operation="observe")
        events = [
            dict(type=t, request_id=rid, ok=True, kafka=dict(topic=topic, partition=0, offset=0))
            for t, rid, topic in [
                ("net_security", "a", "paper.commands.v2"),
                ("receipt", "b", "paper.events.v2"),
            ]
        ]
        data = dict(
            body, events=events, receipt=dict(body, recorded=True, evidence=dict(sampleIds=["s"]))
        )
        with self.assertRaises(ValueError):
            verify_transport([data], "run", {"s"}, [])
        events[1]["request_id"] = "a"
        self.assertEqual(verify_transport([data], "run", {"s"}, []), [[0, 0]])


class AuthorizedConfig(unittest.TestCase):
    def test_registered_config_permits_only_missing_loopback_area(self):
        from ospf_frr import registered_configs

        area = "!\ninterface lo\n ip ospf area 0\nexit\n"
        baseline = "head\n" + area + "!\ninterface p2\n ip ospf area 0\nexit\n"
        self.assertEqual(
            registered_configs(baseline)["withdrawn"],
            "head\n!\ninterface p2\n ip ospf area 0\nexit\n",
        )
        with self.assertRaises(ValueError):
            registered_configs(baseline.replace("interface lo", "interface p9"))
