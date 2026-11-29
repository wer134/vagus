import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from network_resource import Resource
from network_fluid import FluidModel

from paper_http import ApiError


def setup(topology="k4", layout=1, load="normal", a=6, b=5):
    return {"run_id": "t", "topology": topology, "layout": layout, "load": load,
            "demands": [{"A": a, "B": b} for _ in range(45)]}


class FluidTests(unittest.TestCase):
    def test_two_hop_actual_departures_and_virtual_fifo_marker(self):
        m = FluidModel()
        paths = {"A": [["r1", "r2", "r3"]]}
        caps = {"r1->r2": 10, "r2->r3": 15}
        first = m.advance("t", 0, {"A": 12}, paths, caps, {"r1-r2": 10, "r2-r3": 10}, 0)
        links = first["audit"]["links"]
        self.assertAlmostEqual(links["r1->r2"]["queue_mbit"], .2)
        self.assertAlmostEqual(links["r2->r3"]["arrived_mbit"], .85)
        self.assertAlmostEqual(links["r2->r3"]["queue_mbit"], 0)
        self.assertAlmostEqual(first["accounting"]["in_flight_mbit"], .3)
        self.assertAlmostEqual(first["accounting"]["delivered_mbit"], .7)
        self.assertEqual(first["completed"][0]["transport_exit_ms"], 30)
        second = m.advance("t", 1, {"A": 0}, paths, caps, {"r1-r2": 10, "r2-r3": 10}, 0)
        p = second["completed"][0]
        self.assertAlmostEqual(p["hop_delays_ms"]["r1-r2"], 35)
        self.assertAlmostEqual(p["transport_exit_ms"], 150)
        self.assertAlmostEqual(second["audit"]["max_queue_mbit"], .2)
        self.assertAlmostEqual(second["accounting"]["residual_mbit"], 0)

    def test_fifo_mixture_catches_up_inside_interval(self):
        m = FluidModel()
        paths = {"A": [["r1", "r2", "r3"]], "B": [["r1", "r2", "r4"]]}
        caps = {"r1->r2": 10, "r2->r3": 10, "r2->r4": 10}
        costs = {"r1-r2": 10, "r2-r3": 10, "r2-r4": 10}
        m.advance("t", 0, {"A": 12, "B": 0}, paths, caps, costs, 0)
        result = m.advance("t", 1, {"A": 0, "B": 5}, paths, caps, costs, 0)
        # Last 15ms B is still on the first wire (5 Mb/s); its remaining
        # 0.425 Mbit has reached hop 2. Old A departs before all new B.
        self.assertAlmostEqual(result["audit"]["links"]["r2->r4"]["arrived_mbit"], .425)
        self.assertAlmostEqual(result["audit"]["links"]["r2->r3"]["arrived_mbit"], .35)
        self.assertAlmostEqual(result["accounting"]["residual_mbit"], 0)

    def test_pinned_path_measured_at_destination_when_new_route_overtakes(self):
        m = FluidModel()
        direct = {"A": [["r1", "r4"]]}
        detour = {"A": [["r1", "r2", "r4"]]}
        caps = {"r1->r4": 4, "r1->r2": 10, "r2->r4": 10}
        costs = {"r1-r4": 10, "r1-r2": 10, "r2-r4": 10}
        m.advance("t", 0, {"A": 16}, direct, caps, costs, 0)
        first = m.advance("t", 1, {"A": 0}, direct, caps, costs, 0)
        self.assertEqual(first["completed"], [])
        self.assertEqual(first["outstanding"], ["t/A/1"])
        second = m.advance("t", 2, {"A": 2}, detour, caps, dict(costs, **{"r1-r4": 100}), 1)
        amounts = second["audit"]["delivered_paths_mbit"]["A"]
        self.assertAlmostEqual(amounts["r1-r4"], .4)
        self.assertAlmostEqual(amounts["r1-r2-r4"], .14)
        self.assertEqual([p["issue_tick"] for p in second["completed"]], [2])
        m.advance("t", 3, {"A": 0}, detour, caps, costs, 1)
        fourth = m.advance("t", 4, {"A": 0}, detour, caps, costs, 1)
        old = next(p for p in fourth["completed"] if p["issue_tick"] == 1)
        self.assertEqual((old["transport_exit_ms"], old["cost"], old["version"]), (415, 10, 0))


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name, "v2.db")

    def open(self, domain):
        resource = Resource(domain, self.db)
        self.addCleanup(resource.close)
        return resource

    @staticmethod
    def advance(r, t, **extra):
        return r.request("/v2/advance", {"run_id": "t", "tick": t, **extra})

    def test_atomic_replay_restart_stale_commands_and_ecmp(self):
        tr = self.open("transport")
        params = setup(a=20, b=0)
        self.assertEqual(len(tr.request("/v2/setup", params)["links"]), 6)
        first = self.advance(tr, 0)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertTrue(all(x == first for x in pool.map(lambda _: self.advance(tr, 0), range(4))))
        with self.assertRaises(ApiError):
            self.advance(tr, 2)
        command = {"run_id": "t", "tick": 0, "command_id": "c", "expected_version": 0,
                   "link": "r1-r4", "cost": 100, "observation_id":"t/A/0", "recommendation_id":"t/A/0/advice/0"}
        with self.assertRaises(ApiError):
            tr.request("/v2/apply", dict(command, observation_id="t/B/0"))
        receipt = tr.request("/v2/apply", command)
        self.assertEqual(receipt["recommendation_id"], "t/A/0/advice/0")
        self.assertEqual(receipt["version"], 1)
        cap = tr.request("/v2/capabilities", {"run_id": "t"})
        self.assertEqual(cap, {"run_id": "t", "version": 1, "target_costs":[100],
                              "links": ["r1-r2", "r1-r3", "r1-r4", "r2-r3", "r2-r4", "r3-r4"]})
        tr = self.open("transport")
        self.assertEqual(tr.request("/v2/apply", command), receipt)
        self.assertEqual(tr.request("/v2/setup", params)["version"], 0)
        self.assertEqual(self.advance(tr, 0), first)
        with self.assertRaises(ApiError):
            tr.request("/v2/apply", dict(command, link="r1-r2"))
        with self.assertRaises(ApiError):
            tr.request("/v2/apply", dict(command, command_id="d", expected_version=1))
        with self.assertRaises(ApiError):
            tr.request("/v2/setup", setup(topology="ring"))
        self.assertEqual(tr.request("/v2/readback", {k: command[k] for k in ["run_id", "tick", "link"]})["cost"], 100)
        next_tick = self.advance(tr, 1)
        self.assertEqual(next_tick["audit"]["paths"]["A"], {"r1-r2-r4": 1, "r1-r3-r4": 1})
        self.assertAlmostEqual(next_tick["audit"]["links"]["r1->r4"]["served_mbit"], 1)
        self.assertAlmostEqual(next_tick["accounting"]["residual_mbit"], 0)
        with self.assertRaises(ApiError):
            tr.request("/v2/apply", dict(command, tick=1, command_id="new"))
        with self.assertRaises(ApiError):
            tr.request("/v2/apply", dict(command, command_id="stale", expected_version=1))

    def test_edge_cutoff_and_arrival_replay(self):
        edge = self.open("edge")
        edge.request("/v2/setup", setup())
        probes = [{"flow_id": f, "issue_tick": 0, "probe_id": "t/" + f + "/0",
                   "version": 0, "path": ["r1", "r4"], "link": "r1-r4", "cost": 10,
                   "ingress_ms": 0, "transport_exit_ms": t} for f, t in [("A", 90), ("B", 95)]]
        first = self.advance(edge, 0, arrivals=probes)
        self.assertEqual([(p["flow_id"], p["exit_ms"]) for p in first["completed"]], [("A", 100)])
        self.assertEqual(self.advance(edge, 0, arrivals=[probes[1], *probes]), first)
        replay = [dict(p, ingress_ms=0.0, transport_exit_ms=float(p["transport_exit_ms"])) for p in probes]
        self.assertEqual(self.advance(edge, 0, arrivals=replay), first)
        with self.assertRaises(ApiError):
            self.advance(edge, 0, arrivals=probes[:1])
        with self.assertRaises(ApiError):
            self.advance(edge, 1, arrivals=[dict(probes[0], transport_exit_ms=92)])
        edge = self.open("edge")
        self.assertEqual([p["exit_ms"] for p in self.advance(edge, 1, arrivals=probes)["completed"]], [105])
        with self.assertRaises(ApiError):
            self.advance(edge, 2, arrivals=[dict(probes[0], issue_tick=2, probe_id="t/A/2",
                                                 ingress_ms=200, transport_exit_ms=309)])
