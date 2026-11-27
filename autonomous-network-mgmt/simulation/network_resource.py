"""SQLite-backed transport and edge resources for the v2 congestion experiment."""

import argparse
import hashlib
import itertools
import json
import sqlite3
import threading
import zlib
from functools import lru_cache

if __package__:
    from .network_fluid import FluidModel, TICK_MS, canonical_link
    from .paper_http import ApiError, identifier, integer, json_text, make_server, mapping, number
else:
    from network_fluid import FluidModel, TICK_MS, canonical_link
    from paper_http import ApiError, identifier, integer, json_text, make_server, mapping, number

NODES = ("r1", "r2", "r3", "r4")
TOPOLOGIES = {"k4": [canonical_link(a, b) for a, b in itertools.combinations(NODES, 2)],
              "ring": ["r1-r2", "r1-r4", "r2-r3", "r3-r4"]}
FLOWS = {1: {"A": ("r1", "r4"), "B": ("r1", "r2")},
         2: {"A": ("r2", "r3"), "B": ("r1", "r4")}}

SCHEMA = """
CREATE TABLE IF NOT EXISTS v2_runs(
 domain TEXT, run TEXT, config TEXT NOT NULL, tick INTEGER NOT NULL, state BLOB NOT NULL,
 PRIMARY KEY(domain, run));
CREATE TABLE IF NOT EXISTS v2_ticks(
 domain TEXT, run TEXT, tick INTEGER, request_hash BLOB NOT NULL, response BLOB NOT NULL,
 PRIMARY KEY(domain, run, tick));
CREATE TABLE IF NOT EXISTS v2_commands(
 run TEXT, command_id TEXT, tick INTEGER NOT NULL, command TEXT NOT NULL, receipt TEXT NOT NULL,
 PRIMARY KEY(run, command_id), UNIQUE(run, tick));
CREATE TABLE IF NOT EXISTS v2_arrivals(
 run TEXT, probe_id TEXT, digest BLOB NOT NULL, PRIMARY KEY(run, probe_id));
"""


def packed(value):
    return zlib.compress(json_text(value).encode(), level=1)


def unpacked(blob):
    return json.loads(zlib.decompress(blob))


def digest(value):
    return hashlib.sha256(json_text(value).encode()).digest()


def configuration(body):
    topology = body.get("topology")
    layout = integer(body.get("layout"), "layout")
    load = body.get("load")
    if topology not in ("k4", "ring") or layout not in FLOWS or load not in ("normal", "bottleneck"):
        raise ApiError("unknown topology, layout or load")
    demands = body.get("demands")
    if not isinstance(demands, list) or len(demands) != 45:
        raise ApiError("expected 45 demand pairs")
    values = []
    for demand in demands:
        if set(mapping(demand, "demand")) != {"A", "B"}:
            raise ApiError("expected demands for A and B")
        values.append({k: float(number(demand[k], k)) for k in ("A", "B")})
    return {"topology": topology, "layout": layout, "load": load, "demands": values}


@lru_cache(maxsize=128)
def routes(layout, costs):
    weights = dict(costs)
    result = {}
    for flow, (src, dst) in FLOWS[layout].items():
        candidates = []
        via = sorted(set(NODES) - {src, dst})
        for n in range(len(via) + 1):
            for hops in itertools.permutations(via, n):
                nodes = (src, *hops, dst)
                edges = [canonical_link(a, b) for a, b in zip(nodes, nodes[1:])]
                if all(edge in weights for edge in edges):
                    candidates.append((sum(weights[e] for e in edges), nodes))
        best = min(w for w, _ in candidates)
        result[flow] = sorted([list(nodes) for w, nodes in candidates if w == best])
    return result


def transport_tick(run, tick, config, state):
    cost = state["costs"]
    paths = routes(config["layout"], tuple(sorted(cost.items())))
    capacities = {}
    for edge in cost:
        a, b = edge.split("-")
        capacities[f"{a}->{b}"] = capacities[f"{b}->{a}"] = 10
    if config["load"] == "bottleneck" and tick >= 5:
        a, b = FLOWS[config["layout"]]["A"]
        capacities[f"{a}->{b}"] = 4
    model = FluidModel(state["fluid"])
    return model.advance(run, tick, config["demands"][tick], paths, capacities, cost, state["version"])


def arrivals_by_id(run, tick, body):
    items = body.get("arrivals")
    if not isinstance(items, list):
        raise ApiError("arrivals must be an array")
    arrivals = {}
    for item in items:
        mapping(item, "arrival")
        flow = item.get("flow_id")
        issue = integer(item.get("issue_tick"), "issue_tick")
        pid = identifier(item.get("probe_id"), "probe_id")
        if flow not in ("A", "B") or issue > tick or pid != f"{run}/{flow}/{issue}":
            raise ApiError("inconsistent probe identity")
        integer(item.get("version"), "version")
        ingress = number(item.get("ingress_ms"), "ingress_ms")
        exit_time = number(item.get("transport_exit_ms"), "transport_exit_ms")
        if ingress != issue * TICK_MS or not ingress <= exit_time <= (tick + 1) * TICK_MS:
            raise ApiError("probe lies outside the observable time window")
        path = item.get("path")
        if not isinstance(path, list) or len(path) < 2 or any(n not in NODES for n in path):
            raise ApiError("invalid probe path")
        if item.get("link") not in [canonical_link(a, b) for a, b in zip(path, path[1:])]:
            raise ApiError("measured link absent from path")
        integer(item.get("cost"), "cost", 1)
        item = {**item, "ingress_ms": float(ingress), "transport_exit_ms": float(exit_time)}
        if "hop_delays_ms" in item:
            delays = mapping(item["hop_delays_ms"], "hop_delays_ms")
            item["hop_delays_ms"] = {k: float(number(v, "hop delay")) for k, v in delays.items()}
        if pid in arrivals and arrivals[pid] != item:
            raise ApiError("conflicting duplicate probe", 409)
        arrivals[pid] = item
    return arrivals


class Resource:
    def __init__(self, domain, db):
        if domain not in ("edge", "transport"):
            raise ValueError("invalid domain")
        self.domain = domain
        self.db = sqlite3.connect(db, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def close(self):
        self.db.close()

    def request(self, path, body):
        mapping(body, "request")
        run = identifier(body.get("run_id"), "run_id")
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM v2_runs WHERE domain=? AND run=?",
                                  (self.domain, run)).fetchone()
            if path == "/v2/setup":
                return self.setup(run, row, body)
            if row is None:
                raise ApiError("unknown run", 404)
            if path == "/v2/advance":
                return self.advance(run, row, body)
            if self.domain == "transport":
                state = unpacked(row["state"])
                if path == "/v2/capabilities":
                    return {"run_id": run, "version": state["version"], "links": sorted(state["costs"]), "target_costs": [100]}
                if path == "/v2/apply":
                    return self.apply(run, row, body, state)
                if path == "/v2/readback":
                    return self.readback(run, row, body, state)
            raise ApiError("unknown endpoint", 404)

    def setup(self, run, row, body):
        config = configuration(body)
        serialized = json_text(config)
        links = TOPOLOGIES[config["topology"]]
        if row is None:
            state = ({"costs": dict.fromkeys(links, 10), "version": 0, "fluid": FluidModel().state}
                     if self.domain == "transport" else {"pending": []})
            self.db.execute("INSERT INTO v2_runs VALUES(?,?,?,-1,?)",
                            (self.domain, run, serialized, packed(state)))
        elif row["config"] != serialized:
            raise ApiError("run already configured with different input", 409)
        return {"run_id": run, "domain": self.domain, "version": 0, "links": links}

    def advance(self, run, row, body):
        tick = integer(body.get("tick"), "tick")
        arrivals = arrivals_by_id(run, tick, body) if self.domain == "edge" else {}
        inbound_hash = digest(arrivals) if self.domain == "edge" else b""
        if tick <= row["tick"]:
            old = self.db.execute("SELECT * FROM v2_ticks WHERE domain=? AND run=? AND tick=?",
                                  (self.domain, run, tick)).fetchone()
            if old["request_hash"] != inbound_hash:
                raise ApiError("different arrivals on advance replay", 409)
            return unpacked(old["response"])
        if tick != row["tick"] + 1 or tick >= 45:
            raise ApiError("advance requires the next configured tick", 409)
        state = unpacked(row["state"])
        if self.domain == "transport":
            reply = transport_tick(run, tick, json.loads(row["config"]), state)
        else:
            reply = self.edge_tick(run, tick, state, arrivals)
        self.db.execute("UPDATE v2_runs SET tick=?, state=? WHERE domain=? AND run=?",
                        (tick, packed(state), self.domain, run))
        self.db.execute("INSERT INTO v2_ticks VALUES(?,?,?,?,?)",
                        (self.domain, run, tick, inbound_hash, packed(reply)))
        return reply

    def edge_tick(self, run, tick, state, arrivals):
        pending = state["pending"]
        for pid, arrival in sorted(arrivals.items()):
            checksum = digest(arrival)
            old = self.db.execute("SELECT digest FROM v2_arrivals WHERE run=? AND probe_id=?",
                                  (run, pid)).fetchone()
            if old is not None:
                if old["digest"] != checksum:
                    raise ApiError("conflicting arrival for previously seen probe", 409)
                continue
            if tick and arrival["transport_exit_ms"] <= tick * TICK_MS:
                raise ApiError("first arrival belongs to an earlier boundary", 409)
            pending.append({**arrival, "exit_ms": arrival["transport_exit_ms"] + 10})
            self.db.execute("INSERT INTO v2_arrivals VALUES(?,?,?)", (run, pid, checksum))
        cutoff = (tick + 1) * TICK_MS
        completed = [p for p in pending if p["exit_ms"] <= cutoff]
        state["pending"] = [p for p in pending if p["exit_ms"] > cutoff]
        return {"run_id": run, "tick": tick, "outstanding": sorted(p["probe_id"] for p in state["pending"]),
                "completed": sorted(completed, key=lambda p: (p["exit_ms"], p["probe_id"]))}

    def apply(self, run, row, body, state):
        tick = integer(body.get("tick"), "tick")
        cid = identifier(body.get("command_id"), "command_id")
        expected = integer(body.get("expected_version"), "expected_version")
        link = identifier(body.get("link"), "link")
        cost = integer(body.get("cost"), "cost")
        if link not in state["costs"] or cost != 100:
            raise ApiError("link or cost outside registered capability")
        observation = identifier(body.get("observation_id"), "observation_id")
        advice = identifier(body.get("recommendation_id"), "recommendation_id")
        parts = observation.rsplit("/", 2)
        if (len(parts) != 3 or parts[:2] != [run, "A"] or not parts[2].isascii()
                or not parts[2].isdigit() or int(parts[2]) > tick or advice != f"{observation}/advice/{tick}"):
            raise ApiError("invalid action provenance")
        command = {"run_id": run, "tick": tick, "command_id": cid, "expected_version": expected,
                   "observation_id": observation, "recommendation_id": advice,
                   "link": link, "cost": cost}
        serialized = json_text(command)
        old = self.db.execute("SELECT * FROM v2_commands WHERE run=? AND command_id=?",
                              (run, cid)).fetchone()
        if old is not None:
            if old["command"] != serialized:
                raise ApiError("conflicting replay of command", 409)
            return json.loads(old["receipt"])
        if tick != row["tick"] or expected != state["version"]:
            raise ApiError("stale tick or version", 409)
        already = self.db.execute("SELECT 1 FROM v2_commands WHERE run=? AND tick=?", (run, tick)).fetchone()
        if already:
            raise ApiError("one command already applied at this boundary", 409)
        changed = state["costs"][link] != cost
        state["costs"][link] = cost
        state["version"] += int(changed)
        receipt = {"run_id": run, "tick": tick, "command_id": cid, "link": link, "cost": cost,
                   "changed": changed, "version": state["version"],
                   "observation_id": observation, "recommendation_id": advice}
        self.db.execute("INSERT INTO v2_commands VALUES(?,?,?,?,?)",
                        (run, cid, tick, serialized, json_text(receipt)))
        self.db.execute("UPDATE v2_runs SET state=? WHERE domain=? AND run=?",
                        (packed(state), self.domain, run))
        return receipt

    def readback(self, run, row, body, state):
        tick = integer(body.get("tick"), "tick")
        link = identifier(body.get("link"), "link")
        if link not in state["costs"] or tick > row["tick"]:
            raise ApiError("unknown link or unadvanced boundary", 409)
        cost, version = state["costs"][link], state["version"]
        if tick < row["tick"]:
            cost, version = 10, 0
            for row in self.db.execute("SELECT receipt FROM v2_commands WHERE run=? AND tick<=? ORDER BY tick",
                                       (run, tick)):
                receipt = json.loads(row["receipt"])
                version = receipt["version"]
                if receipt["link"] == link:
                    cost = receipt["cost"]
        return {"run_id": run, "tick": tick, "link": link, "cost": cost, "version": version}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", required=True, choices=("edge", "transport"))
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    resource = Resource(args.domain, args.db)
    with make_server(args.host, args.port, {"status": "ok", "domain": args.domain},
                     resource.request) as server:
        try:
            server.serve_forever()
        finally:
            resource.close()
