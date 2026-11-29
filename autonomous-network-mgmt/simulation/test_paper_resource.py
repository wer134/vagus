import concurrent.futures
import contextlib
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import paper_resource


class ResourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name, "resources.db")

    def resource(self, domain, samples, run="trial"):
        resource = paper_resource.Resource(domain, self.db)
        self.addCleanup(resource.close)
        resource.request("/setup", {"run_id": run, "samples": samples})
        return resource

    def observe(self, resource, tick, run="trial", probe=None, **extra):
        resource.request("/advance", {"run_id": run, "tick": tick})
        return resource.request("/observe", {
            "run_id": run, "tick": tick, "probe_id": probe or f"{run}/{tick}", **extra,
        })

    @staticmethod
    def command(tick, operation, target, value, command_id="cmd"):
        return {"run_id": "trial", "tick": tick, "command_id": command_id,
                "operation": operation, "target": target, "value": value}

    def test_probe_follows_one_cheapest_path_and_measures_only_its_hops(self):
        profile = {"base_ms": 15, "link_penalty_ms": {"r1-r4": 89, "r1-r2": 7}}
        resource = self.resource("transport", [profile] * 4)
        direct = self.observe(resource, 0)
        self.assertEqual((direct["path"], direct["delay_ms"], direct["link"], direct["cost"]),
                         (["r1-r4"], 104, "r1-r4", 10))
        self.assertEqual(direct["exit_ms"] - direct["ingress_ms"], 104)
        resource.request("/apply", self.command(0, "set_link_cost", "r1-r4", 100))
        self.assertEqual(self.observe(resource, 0), direct)
        detours = [self.observe(resource, tick) for tick in [1, 2]]
        by_path = {tuple(probe["path"]): probe for probe in detours}
        via_r2 = by_path[("r1-r2", "r2-r4")]
        self.assertEqual((via_r2["link"], via_r2["delay_ms"]), ("r1-r2", 37))
        self.assertEqual(via_r2["hop_delays_ms"], {"r1-r2": 22, "r2-r4": 15})
        self.assertEqual(by_path[("r1-r3", "r3-r4")]["delay_ms"], 30)

    def test_ecmp_selection_is_stable_across_independent_run_and_probe_ids(self):
        samples = [{"base_ms": 9.625, "link_penalty_ms": {}}] * 3
        routes = []
        for run in ["independent-a", "independent-b"]:
            resource = self.resource("transport", samples, run)
            self.observe(resource, 0, run)
            command = self.command(0, "set_link_cost", "r1-r4", 100)
            resource.request("/apply", {**command, "run_id": run})
            routes.append([self.observe(resource, tick, run)["path"] for tick in (1, 2)])
        self.assertEqual(routes[0], routes[1])
        self.assertNotEqual(routes[0][0], routes[0][1])

    def test_transport_egress_preserves_fifo_for_overtaking_delay_spike(self):
        samples = [{"base_ms": 20, "link_penalty_ms": {"r1-r4": 185}},
                   {"base_ms": 20, "link_penalty_ms": {}}]
        resource = self.resource("transport", samples)
        self.assertEqual(self.observe(resource, 0)["exit_ms"], 205)
        later = self.observe(resource, 1)
        self.assertEqual((later["ingress_ms"], later["exit_ms"], later["egress_wait_ms"]),
                         (100, 205, 85))

    def test_fcfs_service_waits_behind_arrivals_and_scale_out_reserves_real_completion(self):
        samples = [{"arrivals": 10, "service_ms": 10, "missing": False}] * 4
        resource = self.resource("edge", samples)
        first = self.observe(resource, 0, arrival_ms=18.5)
        self.assertEqual((first["delay_us"], first["wait_us"], first["exit_ms"]),
                         (110000, 100000, 128.5))
        self.assertEqual(first["ingress_ms"], 18.5)
        resource.request("/apply", self.command(0, "set_worker_count", "pool", 2))
        self.assertEqual(self.observe(resource, 0, arrival_ms=18.5), first)
        second = self.observe(resource, 1, arrival_ms=118.5)
        self.assertEqual((second["delay_us"], second["workers"]), (60000, 2))
        resource.request("/apply", self.command(1, "set_worker_count", "pool", 3, "cmd2"))
        third = self.observe(resource, 2, arrival_ms=218.5)
        self.assertEqual((third["delay_us"], third["workers"], third["max_workers"]),
                         (40000, 3, 4))

    def test_missing_telemetry_keeps_background_jobs_and_reserved_work(self):
        samples = [{"arrivals": 14, "service_ms": 10, "missing": True},
                   {"arrivals": 0, "service_ms": 10, "missing": False}]
        resource = self.resource("edge", samples)
        missing = self.observe(resource, 0, arrival_ms=12)
        self.assertTrue(missing["missing"])
        self.assertNotIn("delay_us", missing)
        self.assertEqual(self.observe(resource, 0, arrival_ms=12), missing)
        later = self.observe(resource, 1, arrival_ms=112)
        self.assertEqual((later["delay_us"], later["wait_us"], later["exit_ms"]),
                         (60000, 50000, 172))

    def test_atomic_receipt_survives_reopen_and_concurrent_retries(self):
        samples = [{"arrivals": 0, "service_ms": 20, "missing": False}] * 2
        first = self.resource("edge", samples)
        self.observe(first, 0)
        command = self.command(0, "set_worker_count", "pool", 2)
        second = self.resource("edge", samples)
        with concurrent.futures.ThreadPoolExecutor(2) as executor:
            receipts = list(executor.map(lambda db: db.request("/apply", command), [first, second]))
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual((receipts[0]["previous_value"], receipts[0]["applied"],
                          receipts[0]["changed"]), (1, True, True))
        restarted = self.resource("edge", samples)
        self.assertEqual(self.observe(restarted, 1)["workers"], 2)
        self.assertEqual(restarted.request("/apply", command), receipts[0])
        noop = restarted.request("/apply", self.command(1, "set_worker_count", "pool", 2, "noop"))
        self.assertFalse(noop["changed"])
        for stale in [{**command, "value": 3}, {**command, "command_id": "late"}]:
            with self.assertRaises(paper_resource.ApiError) as error:
                restarted.request("/apply", stale)
            self.assertEqual(error.exception.status, 409)

    def test_out_of_order_queries_and_input_conflicts_cannot_modify_a_run(self):
        samples = [{"arrivals": 2, "service_ms": 11, "missing": False}] * 3
        resource = self.resource("edge", samples)
        for path, body, status in [
            ("/advance", {"run_id": "trial", "tick": 1}, 409),
            ("/observe", {"run_id": "trial", "tick": 0, "probe_id": "p"}, 409),
            ("/setup", {"run_id": "trial", "samples": samples[:1]}, 409),
            ("/setup", {"run_id": "label", "samples": [{**samples[0], "fault": "edge"}]}, 400),
            ("/setup", {"run_id": "invalid", "samples": [{**samples[0], "arrivals": -1}]}, 400),
        ]:
            with self.subTest(path=path), self.assertRaises(paper_resource.ApiError) as error:
                resource.request(path, body)
            self.assertEqual(error.exception.status, status)
        original = self.observe(resource, 0, arrival_ms=7.5)
        for different in [dict(probe_id="second", arrival_ms=7.5),
                          dict(probe_id="trial/0", arrival_ms=8)]:
            with self.assertRaises(paper_resource.ApiError) as error:
                resource.request("/observe", {"run_id": "trial", "tick": 0, **different})
            self.assertEqual(error.exception.status, 409)
        self.observe(resource, 1)
        self.assertEqual(self.observe(resource, 0, arrival_ms=7.5), original)

    def test_resource_rejects_out_of_range_writes_without_changing_next_snapshot(self):
        resource = self.resource("edge", [{"arrivals": 0, "service_ms": 10, "missing": False}] * 2)
        self.observe(resource, 0)
        for operation, target, value in [("set_worker_count", "pool", 5),
                                         ("set_worker_count", "another", 2),
                                         ("set_link_cost", "r1-r4", 100),
                                         ("set_worker_count", "pool", True)]:
            with self.subTest(operation=operation, target=target, value=value):
                with self.assertRaises(paper_resource.ApiError) as error:
                    resource.request("/apply", self.command(0, operation, target, value))
                self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.observe(resource, 1)["workers"], 1)


class EdgeProcessTests(unittest.TestCase):
    @contextlib.contextmanager
    def edge_process(self, database):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        environment = {**os.environ, "PAPER_DOMAIN": "edge", "PAPER_DB": str(database),
                       "PAPER_PORT": str(port), "PAPER_HOST": "127.0.0.1"}
        with subprocess.Popen([sys.executable, paper_resource.__file__], env=environment) as process:
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    self.assertIsNone(process.poll(), "resource exited at startup")
                    try:
                        self.assertEqual(self.call(port, "/health")["status"], "ok")
                        break
                    except (URLError, OSError):
                        time.sleep(.01)
                else:
                    self.fail("resource health endpoint timed out")
                yield port
            finally:
                process.terminate()
                process.wait(timeout=5)

    @staticmethod
    def call(port, path, payload=None):
        body = None if payload is None else json.dumps(payload).encode()
        request = Request(f"http://127.0.0.1:{port}{path}", body, {"Content-Type": "application/json"})
        with urlopen(request, timeout=3) as response:
            return json.load(response)

    def test_lost_http_receipt_replays_once_after_process_restart(self):
        request = {"run_id": "wire-check", "tick": 0}
        command = {**request, "command_id": "lost-ack", "operation": "set_worker_count",
                   "target": "pool", "value": 2}
        samples = [{"arrivals": 1, "service_ms": 20}] * 2
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory, "edge.sqlite3")
            with self.edge_process(database) as port:
                self.call(port, "/setup", {"run_id": "wire-check", "samples": samples})
                self.call(port, "/advance", request)
                initial = self.call(port, "/observe", {**request, "probe_id": "p0", "arrival_ms": 55})
                self.assertEqual((initial["delay_us"], initial["exit_ms"]), (40000, 95))
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                connection.request("POST", "/apply", json.dumps(command), {"Content-Type": "application/json"})
                connection.close()  # The domain manager never reads the acknowledgement.
                with contextlib.closing(sqlite3.connect(database)) as db:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        row = db.execute("SELECT receipt FROM receipts").fetchone()
                        if row:
                            persisted = json.loads(row[0])
                            break
                        time.sleep(.01)
                    else:
                        self.fail("first command did not commit before restart")
            with self.edge_process(database) as port:
                self.assertEqual(self.call(port, "/apply", command), persisted)
                self.assertEqual((persisted["previous_value"], persisted["changed"]), (1, True))
                next_tick = {**request, "tick": 1}
                self.call(port, "/advance", next_tick)
                after = self.call(port, "/observe", {**next_tick, "probe_id": "p1", "arrival_ms": 155})
                self.assertEqual((after["workers"], after["delay_us"]), (2, 20000))
                with self.assertRaises(HTTPError) as conflict:
                    self.call(port, "/apply", {**command, "value": 3})
                with conflict.exception as response:
                    self.assertEqual(response.code, 409)
            with contextlib.closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
