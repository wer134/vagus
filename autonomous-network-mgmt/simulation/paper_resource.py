"""Persistent transport and edge service-probe simulators for the paper profile.

Only /advance selects an input tick. The single tagged probe admits that tick's
workload once. Integer microseconds keep the two logical clocks comparable.
SQLite commits each sample or command together with its replayable response.
"""

import hashlib
import heapq
import json
import os
import sqlite3
import threading

if __package__:
    from .metric_generator import LINKS_LIST, OSPF_COSTS, shortest_paths
    from .paper_http import ApiError, identifier, integer, json_text, make_server, mapping, number
else:
    from metric_generator import LINKS_LIST, OSPF_COSTS, shortest_paths
    from paper_http import ApiError, identifier, integer, json_text, make_server, mapping, number


TICK_US = 100_000
MAX_WORKERS = 4


def microseconds(value, name):
    millis = number(value, name)
    # IEEE-754 can represent every integral microsecond up to this boundary.
    if millis >= 2 ** 53 / 1000:
        raise ApiError(f"{name} exceeds the logical clock range")
    return round(millis * 1000)


def normalize_sample(domain, sample):
    mapping(sample, "sample")
    if domain == "transport":
        if sample.keys() - {"base_ms", "link_penalty_ms"}:
            raise ApiError("unexpected transport input field")
        penalties = mapping(sample.get("link_penalty_ms", {}), "link_penalty_ms")
        if penalties.keys() - set(LINKS_LIST):
            raise ApiError("unknown link in input")
        return {"base_us": microseconds(sample.get("base_ms"), "base_ms"),
                "penalty_us": {key: microseconds(val, key) for key, val in penalties.items()}}
    if sample.keys() - {"arrivals", "service_ms", "missing"}:
        raise ApiError("unexpected edge input field")
    arrivals = integer(sample.get("arrivals"), "arrivals")
    service_us = microseconds(sample.get("service_ms"), "service_ms")
    missing = sample.get("missing", False)
    if service_us == 0 or type(missing) is not bool:
        raise ApiError("service must be at least one microsecond and missing must be boolean")
    return {"arrivals": arrivals, "service_us": service_us, "missing": missing}


def transport_probe(sample, state, tick):
    costs = state["costs"]
    paths = shortest_paths(("r1", "r4"), costs)
    # The probe sequence number is common to all policy arms and all independent replays.
    path = paths[tick % len(paths)]
    hops = {link: sample["base_us"] + sample["penalty_us"].get(link, 0) for link in path}
    link = max(hops, key=hops.get)
    ingress_us = tick * TICK_US
    propagation_end = ingress_us + sum(hops.values())
    # This one ordered service stream has a FIFO resequencer at the transport exit.
    exit_us = max(propagation_end, state["exit_us"])
    state["exit_us"] = exit_us
    return {"path": path, "hop_delays_ms": {name: us / 1000 for name, us in hops.items()},
            "link": link, "cost": costs[link], "allowed_costs": OSPF_COSTS,
            "ingress_ms": ingress_us / 1000, "exit_ms": exit_us / 1000,
            "egress_wait_ms": (exit_us - propagation_end) / 1000,
            "delay_ms": (exit_us - ingress_us) / 1000}


def edge_probe(sample, state, arrival_us):
    """Dispatch the input burst followed by the probe to least-work FCFS workers."""
    if arrival_us < state["arrival_us"]:
        raise ApiError("edge arrivals must follow service probe order", 409)
    workers = state["workers"]
    free = state["free_us"]
    ready = [(max(free[i], arrival_us), i) for i in range(workers)]
    heapq.heapify(ready)
    service_us = sample["service_us"]
    for _ in range(sample["arrivals"] + 1):
        start_us, worker = ready[0]
        finish_us = start_us + service_us
        heapq.heapreplace(ready, (finish_us, worker))
    for available_us, worker_index in ready:
        free[worker_index] = available_us
    state["arrival_us"] = arrival_us
    if sample["missing"]:
        return {"missing": True}
    return {"pool": "pool", "workers": workers, "max_workers": MAX_WORKERS,
            "worker_index": worker,
            "arrivals": sample["arrivals"], "service_us": service_us,
            "wait_us": start_us - arrival_us, "delay_us": finish_us - arrival_us,
            "ingress_ms": arrival_us / 1000, "exit_ms": finish_us / 1000}


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    domain TEXT, run_id TEXT, input_hash TEXT NOT NULL, tick INTEGER NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY(domain, run_id)
);
CREATE TABLE IF NOT EXISTS inputs (
    domain TEXT, run_id TEXT, tick INTEGER, sample TEXT NOT NULL,
    probe_id TEXT, arrival_us INTEGER, observation TEXT,
    PRIMARY KEY(domain, run_id, tick)
);
CREATE TABLE IF NOT EXISTS receipts (
    domain TEXT, run_id TEXT, command_id TEXT, command TEXT NOT NULL,
    receipt TEXT NOT NULL, PRIMARY KEY(domain, run_id, command_id)
);
"""


class Resource:
    def __init__(self, domain, database):
        if domain not in ("transport", "edge"):
            raise ValueError("PAPER_DOMAIN must be transport or edge")
        self.domain = domain
        self.db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def close(self):
        self.db.close()

    def request(self, path, body):
        handlers = {"/setup": self.setup, "/advance": self.advance,
                    "/observe": self.observe, "/apply": self.apply}
        if path not in handlers:
            raise ApiError("unknown endpoint", 404)
        mapping(body, "request")
        run_id = identifier(body.get("run_id"), "run_id")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return handlers[path](run_id, body)

    def setup(self, run_id, body):
        samples = body.get("samples")
        if not isinstance(samples, list) or not samples:
            raise ApiError("samples must be a nonempty array")
        normalized = [normalize_sample(self.domain, sample) for sample in samples]
        digest = hashlib.sha256(json_text(normalized).encode()).hexdigest()
        key = (self.domain, run_id)
        old = self.db.execute("SELECT input_hash FROM runs WHERE domain=? AND run_id=?", key).fetchone()
        if old is None:
            if self.domain == "transport":
                state = {"costs": dict.fromkeys(LINKS_LIST, 10), "exit_us": 0}
            else:
                state = {"workers": 1, "free_us": [0] * MAX_WORKERS, "arrival_us": 0}
            self.db.execute("INSERT INTO runs VALUES(?, ?, ?, -1, ?)", (*key, digest, json_text(state)))
            self.db.executemany(
                "INSERT INTO inputs(domain, run_id, tick, sample) VALUES(?, ?, ?, ?)",
                ((*key, tick, json_text(sample)) for tick, sample in enumerate(normalized)))
        elif old["input_hash"] != digest:
            raise ApiError("run already configured with different inputs", 409)
        return {"run_id": run_id, "domain": self.domain, "sample_count": len(samples)}

    def current(self, run_id):
        row = self.db.execute("SELECT tick, state FROM runs WHERE domain=? AND run_id=?",
                              (self.domain, run_id)).fetchone()
        if row is None:
            raise ApiError("unknown run", 404)
        return row["tick"], json.loads(row["state"])

    def input_at(self, run_id, tick):
        row = self.db.execute("SELECT * FROM inputs WHERE domain=? AND run_id=? AND tick=?",
                              (self.domain, run_id, tick)).fetchone()
        if row is None:
            raise ApiError("no input for requested tick", 409)
        return row

    def save(self, run_id, tick, state):
        self.db.execute("UPDATE runs SET tick=?, state=? WHERE domain=? AND run_id=?",
                        (tick, json_text(state), self.domain, run_id))

    def measure(self, row, state, tick, arrival_us):
        sample = json.loads(row["sample"])
        if self.domain == "transport":
            return transport_probe(sample, state, tick)
        if arrival_us is None:
            arrival_us = max(tick * TICK_US, state["arrival_us"])
        return edge_probe(sample, state, arrival_us)

    def advance(self, run_id, body):
        tick = integer(body.get("tick"), "tick")
        current, state = self.current(run_id)
        if tick > current:
            if tick != current + 1:
                raise ApiError("advance requires the next absolute tick", 409)
            self.input_at(run_id, tick)
            if current >= 0:
                previous = self.input_at(run_id, current)
                if previous["observation"] is None:
                    # The previous probe was never collected. Preserve its offered
                    # workload at nominal ingress without fabricating a measurement.
                    self.measure(previous, state, current, None)
            self.save(run_id, tick, state)
        return {"run_id": run_id, "domain": self.domain, "tick": tick}

    def observe(self, run_id, body):
        tick = integer(body.get("tick"), "tick")
        probe_id = identifier(body.get("probe_id"), "probe_id")
        arrival_us = None
        if self.domain == "edge" and "arrival_ms" in body:
            arrival_us = microseconds(body["arrival_ms"], "arrival_ms")
        current, state = self.current(run_id)
        if tick > current:
            raise ApiError("tick has not advanced", 409)
        row = self.input_at(run_id, tick)
        if row["observation"] is not None:
            if row["probe_id"] != probe_id or (arrival_us is not None and arrival_us != row["arrival_us"]):
                raise ApiError("different probe or arrival already recorded for tick", 409)
            return json.loads(row["observation"])
        if tick != current:
            raise ApiError("no recorded probe for past tick", 409)
        native = self.measure(row, state, tick, arrival_us)
        observation = {"run_id": run_id, "domain": self.domain, "tick": tick,
                       "probe_id": probe_id, **native}
        observed = json_text(observation)
        self.db.execute(
            "UPDATE inputs SET observation=?, probe_id=?, arrival_us=? WHERE domain=? AND run_id=? AND tick=?",
            (observed, probe_id, state.get("arrival_us"), self.domain, run_id, tick))
        self.save(run_id, tick, state)
        return json.loads(observed)

    def apply(self, run_id, body):
        tick = integer(body.get("tick"), "tick")
        command_id = identifier(body.get("command_id"), "command_id")
        operation = identifier(body.get("operation"), "operation")
        target = identifier(body.get("target"), "target")
        value = integer(body.get("value"), "value", 1)
        command = {"run_id": run_id, "tick": tick, "command_id": command_id,
                   "operation": operation, "target": target, "value": value}
        packed = json_text(command)
        key = (self.domain, run_id, command_id)
        previous = self.db.execute("SELECT command, receipt FROM receipts WHERE domain=? AND run_id=? "
                                   "AND command_id=?", key).fetchone()
        if previous is not None:
            if packed != previous["command"]:
                raise ApiError("command ID already used with different arguments", 409)
            return json.loads(previous["receipt"])
        current, state = self.current(run_id)
        if tick != current:
            raise ApiError("command must target the current tick", 409)
        if self.input_at(run_id, tick)["observation"] is None:
            raise ApiError("command must follow the tick's observation", 409)
        if self.domain == "transport":
            if operation != "set_link_cost" or target not in LINKS_LIST or value not in OSPF_COSTS:
                raise ApiError("unsupported transport command, link or cost")
            old = state["costs"][target]
            state["costs"][target] = value
        else:
            if operation != "set_worker_count" or target != "pool" or value > MAX_WORKERS:
                raise ApiError("unsupported edge command, pool or worker count")
            old = state["workers"]
            state["workers"] = value
        receipt = {**command, "domain": self.domain, "applied": True,
                   "changed": old != value, "previous_value": old}
        self.save(run_id, tick, state)
        self.db.execute("INSERT INTO receipts VALUES(?, ?, ?, ?, ?)", (*key, packed, json_text(receipt)))
        return receipt


def main():
    domain = os.environ["PAPER_DOMAIN"]
    port = int(os.environ.get("PAPER_PORT", "15011" if domain == "transport" else "15012"))
    host = os.environ.get("PAPER_HOST", "127.0.0.1")
    resource = Resource(domain, os.environ.get("PAPER_DB", f"paper-{domain}.sqlite3"))
    try:
        with make_server(host, port, {"status": "ok", "domain": domain}, resource.request) as server:
            server.serve_forever()
    finally:
        resource.close()


if __name__ == "__main__":
    main()
