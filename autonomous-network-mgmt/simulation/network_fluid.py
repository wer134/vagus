"""Continuous, work-conserving FIFO fluid queues. Times are ms, volumes are Mbit.

One propagation interval is a causal computation window: any departures created
in it arrive at their next queue no earlier than the next window. Within each
window service changes at every flow boundary, probe, FIFO mixture change, or
queue emptying. Finite windows do not discretize the arrival or service times.
"""

from collections import defaultdict, deque
from functools import lru_cache

TICK_MS = 100
PROP_MS = 15
MASS_EPS = 1e-13
TIME_EPS = 1e-9


def canonical_link(a, b):
    return "-".join(sorted((a, b)))


@lru_cache(maxsize=256)
def next_hop(route, direction):
    nodes = route.split(":")[1].split("-")
    dest = direction.split("->")[1]
    i = nodes.index(dest)
    return f"{dest}->{nodes[i + 1]}" if i < len(nodes) - 1 else "exit"


class FluidModel:
    def __init__(self, state=None):
        self.state = state if state is not None else {
            "queues": {}, "flight": {}, "offered": 0.0, "delivered": 0.0}

    def advance(self, run_id, tick, demand, paths, capacities, costs, version):
        self.flight = defaultdict(list, self.state["flight"])
        self.queues = {name: deque(q) for name, q in self.state["queues"].items()}
        self.links = {}
        self.completed = []
        start = tick * TICK_MS
        end = start + TICK_MS
        path_audit = {}
        delivered_paths = {flow: defaultdict(float) for flow in paths}
        for flow, routes in paths.items():
            route_share = demand[flow] / len(routes)
            path_audit[flow] = {}
            for i, path in enumerate(routes):
                name = "-".join(path)
                route = f"{flow}:{name}"
                direction = f"{path[0]}->{path[1]}"
                path_audit[flow][name] = route_share * TICK_MS / 1000
                if route_share:
                    self.flight[direction].append([start, end, route, route_share, None])
                if i == tick % len(routes):
                    probe = {"probe_id": f"{run_id}/{flow}/{tick}", "flow_id": flow,
                             "issue_tick": tick, "version": version, "ingress_ms": start,
                             "path": path, "hop_delays_ms": {},
                             "issue_costs": {k: costs[k] for k in
                                             (canonical_link(a, b) for a, b in zip(path, path[1:]))}}
                    self.flight[direction].append([start, start, route, 0, probe])
            self.state["offered"] += demand[flow] * TICK_MS / 1000

        for direction, cap in capacities.items():
            queue = self.queues.setdefault(direction, deque())
            backlog = sum(item[0] for item in queue)
            self.links[direction] = {"capacity_mbps": cap, "arrived_mbit": 0.0,
                                     "served_mbit": 0.0, "queue_mbit": backlog,
                                     "max_queue_mbit": backlog}
        for left in range(start, end, PROP_MS):
            right = min(end, left + PROP_MS)
            pending = self.flight
            self.flight = defaultdict(list)
            for direction in sorted(pending.keys() | capacities.keys()):
                events = self._take_window(pending[direction], direction, right)
                if direction == "exit":
                    for a, b, route, rate, probe in events:
                        if probe is None:
                            mass = (b - a) * rate / 1000
                            flow, path_name = route.split(":")
                            delivered_paths[flow][path_name] += mass
                            self.state["delivered"] += mass
                        else:
                            self._finish(probe, a)
                elif events or self.queues[direction]:
                    self._process_link(direction, events, left, right)
        # Markers exactly at cutoff may have been scheduled by the final window.
        exits = self.flight.get("exit", [])
        for event in list(exits):
            a, _, _, _, probe = event
            if probe is not None and a <= end + TIME_EPS:
                self._finish(probe, min(a, end))
                exits.remove(event)

        self.state["queues"] = {k: list(q) for k, q in self.queues.items() if q}
        self.state["flight"] = {k: v for k, v in self.flight.items() if v}
        queued = sum(link["queue_mbit"] for link in self.links.values())
        in_flight = sum((b - a) * rate / 1000 for events in self.flight.values()
                        for a, b, _, rate, _ in events)
        residual = self.state["offered"] - queued - in_flight - self.state["delivered"]
        if abs(residual) > 1e-8 * max(1, self.state["offered"]):
            raise ArithmeticError(f"fluid mass imbalance {residual}")
        outstanding = [entry[2]["probe_id"] for queue in self.queues.values() for entry in queue
                       if entry[2] is not None]
        outstanding.extend(probe["probe_id"] for entries in self.flight.values()
                           for _, _, _, _, probe in entries if probe is not None)
        return {"run_id": run_id, "tick": tick, "version": version, "outstanding": sorted(outstanding),
                "completed": sorted(self.completed, key=lambda p: (p["transport_exit_ms"], p["probe_id"])),
                "accounting": {"offered_mbit": self.state["offered"], "queued_mbit": queued,
                               "in_flight_mbit": in_flight, "delivered_mbit": self.state["delivered"],
                               "residual_mbit": residual},
                "audit": {"max_queue_mbit": max(link["max_queue_mbit"] for link in self.links.values()),
                          "links": self.links, "paths": path_audit, "delivered_paths_mbit": delivered_paths}}

    def _finish(self, probe, time):
        # Express logical times to one picosecond so an integral cutoff or
        # budget remains inclusive after repeated floating-point operations.
        probe["transport_exit_ms"] = round(time, 9)
        path = probe["path"]
        # Break ties in traversal order, including probes resumed from a checkpoint.
        edges = [canonical_link(a, b) for a, b in zip(path, path[1:])]
        probe["link"] = max(edges, key=probe["hop_delays_ms"].get)
        probe["cost"] = probe.pop("issue_costs")[probe["link"]]
        self.completed.append(probe)

    def _take_window(self, events, direction, right):
        admitted = []
        for a, b, route, rate, probe in events:
            if probe is not None:
                if a < right or direction == "exit" and a <= right:
                    admitted.append([a, b, route, rate, probe])
                else:
                    self.flight[direction].append([a, b, route, rate, probe])
            else:
                if a < right:
                    admitted.append([a, min(b, right), route, rate, None])
                if b > right:
                    self.flight[direction].append([max(a, right), b, route, rate, None])
        return admitted

    def _process_link(self, direction, events, left, right):
        changes = defaultdict(list)
        markers = defaultdict(list)
        for a, b, route, rate, probe in events:
            if probe is not None:
                markers[a].append((route, probe))
            else:
                changes[a].append((route, rate))
                changes[b].append((route, -rate))
        times = sorted(changes.keys() | markers.keys() | {left, right})
        rates = defaultdict(float)
        q = self.queues[direction]
        stats = self.links[direction]
        for t, until in zip(times, times[1:]):
            for route, delta in changes[t]:
                rates[route] += delta
            for route, probe in markers[t]:
                q.append([0, {route: 1}, probe, t])
            dt = until - t
            mix = {route: rate for route, rate in rates.items() if rate > MASS_EPS}
            rate = sum(mix.values())
            incoming = rate * dt / 1000
            if incoming:
                shares = {route: val / rate for route, val in mix.items()}
                if q and q[-1][2] is None and q[-1][1] == shares:
                    q[-1][0] += incoming
                else:
                    q.append([incoming, shares, None, None])
            cap = stats["capacity_mbps"]
            backlog = stats["queue_mbit"]
            # A nonempty FIFO runs at capacity until the newly arriving stream
            # catches up to its head. Thereafter it emits at the arrival rate.
            if rate >= cap:
                saturated = dt
            else:
                saturated = min(dt, 1000 * backlog / (cap - rate))
            self._serve(direction, t, saturated, cap)
            if saturated < dt:
                self._serve(direction, t + saturated, dt - saturated, rate)
            stats["arrived_mbit"] += incoming
            remaining = max(0.0, backlog + incoming - (cap * saturated + rate * (dt - saturated)) / 1000)
            stats["queue_mbit"] = remaining if remaining > MASS_EPS else 0.0
            stats["max_queue_mbit"] = max(stats["max_queue_mbit"], remaining)

    def _serve(self, direction, start, duration, rate):
        q = self.queues[direction]
        available = rate * duration / 1000
        t = start
        while q:
            mass, shares, probe, arrival = q[0]
            if probe is not None:
                route = next(iter(shares))
                link = canonical_link(*direction.split("->"))
                probe["hop_delays_ms"][link] = round(PROP_MS + max(0, t - arrival), 9)
                self.flight[next_hop(route, direction)].append([t + PROP_MS, t + PROP_MS, route, 0, probe])
                q.popleft()
                continue
            if available <= MASS_EPS:
                break
            take = min(available, mass)
            finish = min(start + duration, t + 1000 * take / rate)
            for route, share in shares.items():
                self.flight[next_hop(route, direction)].append([t + PROP_MS, finish + PROP_MS,
                                                                route, rate * share, None])
            self.links[direction]["served_mbit"] += take
            available -= take
            if mass - take <= MASS_EPS:
                q.popleft()
            else:
                q[0][0] -= take
            t = finish
