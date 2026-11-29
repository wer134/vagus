"""Paired observation/restoration experiment on two FRR routers in disposable netns."""

import argparse
import hashlib
import json
import math
import os
import subprocess
import time
import uuid
from pathlib import Path

from ospf_validation import evaluate, restore_evidence, route_state, service_state

IMAGE = (
    "quay.io/frrouting/frr@sha256:e47e67bd612030cb1bedee2bde85b73913f2ea021573b749deb21d94940f03c1"
)
PREFIX = "198.18.0.11/32"
PEER = "10.0.0.2"
AREA = "0.0.0.0"
ADVERTISEMENT = "ip ospf area 0"
ROOT = Path(__file__).resolve().parent / "results/paper/network-validation/ospf"
SETUP = """
set -eu
for n in 1 2; do
 r=r$n
 ip netns add $r
 ip -n $r link set lo up
 install -d -o frr -g frr /etc/frr/$r /run/frr/$r /var/lib/frr/$r
 touch /etc/frr/$r/vtysh.conf /etc/frr/$r/frr.conf
 ip netns exec $r /usr/lib/frr/zebra -d -N $r -f /dev/null --limit-fds 1024
 ip netns exec $r /usr/lib/frr/ospfd -d -N $r -f /dev/null --limit-fds 1024
done
ip link add p1 netns r1 type veth peer p2 netns r2
for n in 1 2; do
 r=r$n
 ip -n $r addr add 192.0.2.$n/30 dev p$n
 ip -n $r link set p$n up
 ip netns exec $r vtysh -N $r -c 'configure terminal' -c 'router ospf' \
    -c "ospf router-id 10.0.0.$n" -c exit -c "interface p$n" \
    -c 'ip ospf network point-to-point' -c 'ip ospf hello-interval 1' \
    -c 'ip ospf dead-interval 4' -c 'ip ospf area 0'
done
ip -n r2 addr add 198.18.0.11/32 dev lo
ip netns exec r2 vtysh -N r2 -c 'configure terminal' -c 'interface lo' -c 'ip ospf area 0'
"""
SERVER = """
import socket, json, time
s = socket.socket()
s.bind(("198.18.0.11",18080))
s.listen(4)
while True:
    c, peer = s.accept()
    with c:
        rid = c.makefile("rb").readline(256)
        print(json.dumps({"requestId":rid.decode().strip(),"receivedNs":time.monotonic_ns()}),flush=True)
        c.sendall(rid)
"""
# The client and both routing processes share the kernel monotonic clock.
COLLECT = """
import json, socket, subprocess, sys, time
base = int(sys.argv[1])
rid = sys.argv[2]
now = lambda: round((time.monotonic_ns()-base)/1e6,3)
def show(cmd):
    p = subprocess.run(["vtysh","-N","r1","-c",cmd],text=True,capture_output=True)
    if p.returncode:
        raise RuntimeError((cmd,p.stdout,p.stderr))
    return json.loads(p.stdout)
neighbor=show("show ip ospf neighbor json")
database=show("show ip ospf database json")
lsa_ms=now()
route=show("show ip route 198.18.0.11/32 json")
route_ms=now()
start=now()
req=(rid+"\\n").encode()
s=socket.socket()
s.settimeout(0.25)
error=None
try:
    s.connect(("198.18.0.11",18080))
    s.sendall(req)
    data=s.makefile("rb").readline(256)
    if data != req:
        raise RuntimeError("unexpected response identity")
    status="response"
except OSError as exc:
    error=str(exc)
    time.sleep(max(0,(start+250-now())/1000))
    status="deadline"
finally:
    s.close()
done=now()
print(json.dumps(dict(rawRoute=route,rawNeighbor=neighbor,rawLsdb=database,routeMs=route_ms,lsaMs=lsa_ms,
    probe=dict(requestId=rid,issuedMs=start,completedMs=done,status=status,error=error,
    latencyMs=round(done-start,3) if status=="response" else None))))
"""


def installed_hops(routes, prefix):
    if routes is None:
        return None
    return sorted(
        {
            hop["ip"]
            for route in routes.get(prefix, [])
            if route.get("selected") and route.get("installed")
            for hop in route["nexthops"]
            if hop.get("fib") and hop.get("active") and "ip" in hop
        }
    )


def read_neighbor(raw, router):
    if raw is None:
        return None
    return any(row.get("converged") == "Full" for row in raw["neighbors"].get(router, []))


def changed_lsas(raw, prior, run_id, sample_id, event_ms, collected_ms):
    """This topology only originates area-scoped type-1 LSAs on a point-to-point link."""
    current = {}
    events = []
    for area, tables in raw.get("areas", {}).items():
        for row in tables.get("routerLinkStates", []):
            identity = (raw["routerId"], area, 1, row["lsId"], row["advertisedRouter"])
            version = (row["sequenceNumber"], row["checksum"])
            current[identity] = version
            if prior.get(identity) != version:
                events.append(
                    dict(
                        zip(
                            ("router", "area", "lsaType", "linkStateId", "advertisingRouter"),
                            identity,
                        ),
                        sequence=int(version[0], 16),
                        checksum=version[1],
                        runId=run_id,
                        eventId=f"{sample_id}-lsa-{len(events)}",
                        eventMs=event_ms,
                        collectedMs=collected_ms,
                        disposition="observed",
                        source="LSDB-first-seen",
                    )
                )
    prior.clear()
    prior.update(current)
    return events


def save(directory, name, value):
    path = directory / (name + ".json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def docker(*args):
    p = subprocess.run(["docker", *map(str, args)], capture_output=True, text=True, timeout=45)
    if p.returncode:
        raise RuntimeError(f"docker {args[:2]}: {p.stderr} {p.stdout}")
    return p.stdout.strip()


def source_hashes():
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (Path(__file__), Path(__file__).with_name("ospf_validation.py"))
    }


def registered_configs(baseline):
    stanza = "!\ninterface lo\n ip ospf area 0\nexit\n"
    if baseline.count(stanza) != 1:
        raise ValueError("cannot register the single fixed restoration target")
    return {"approved": baseline, "withdrawn": baseline.replace(stanza, "")}


def run_arm(mode, output_dir, apply_approved=None, observe=None, protocol=None):
    if mode not in {"pilot", "observe", "restore"}:
        raise ValueError("unknown OSPF arm")
    if mode != "pilot" and protocol is None:
        raise ValueError("a frozen pilot protocol is required")
    if protocol and protocol["sourceHashes"] != source_hashes():
        raise ValueError("runner or scoring code differs from frozen pilot")
    out = Path(output_dir)
    out.mkdir(exist_ok=False, parents=True)
    run_id = "ospf-" + mode + "-" + uuid.uuid4().hex[:10]
    container = run_id
    origin = time.monotonic_ns()
    now = lambda: round((time.monotonic_ns() - origin) / 1e6, 3)
    inv = dict(
        runId=run_id,
        site="single-disposable-host",
        routers=["10.0.0.1", PEER],
        areas=[AREA],
        target="service-loopback",
        prefix=PREFIX,
        approvedNextHopSets=[["192.0.2.2"]],
        version=1,
        effectiveMs=0,
        graceMs=(protocol or {}).get("graceMs", 4000),
        maxPollGapMs=1800,
        image=IMAGE,
    )
    manifest = dict(
        runId=run_id,
        mode=mode,
        host=os.uname().release,
        startedUtc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        sourceHashes=source_hashes(),
        protocol=protocol,
        clock="Linux CLOCK_MONOTONIC elapsed ms",
        routeSource="r1 FRR selected+installed route",
        serviceSource="r1 TCP request and tagged echo from r2",
        lsaEventClock="First seen in r1 LSDB polling. Origination timestamps unavailable.",
        safety="Docker --network none; two private child netns; no mounts, published ports or host networking",
    )
    save(out, "manifest", manifest)
    save(out, "inventory", inv)
    events, samples, receipts, incidents, audit, transport = [], [], [], [], [], []
    previous = {}
    decisions = []
    handled_gate = False

    def inside(*args):
        return docker("exec", container, *args)

    def vty(*commands):
        args = [x for cmd in commands for x in ("-c", cmd)]
        return inside("ip", "netns", "exec", "r2", "vtysh", "-N", "r2", *args)

    def config():
        return vty("show running-config")

    def configure(target, value, label):
        before = config()
        vty("configure terminal", f"interface {target}", value)
        applied = now()
        after = config()
        audit.append(
            dict(
                changeId=f"{run_id}-{label}",
                source="approved-test-maintenance-script",
                label=label,
                target=target,
                setting=value,
                appliedMs=applied,
                before=before,
                after=after,
            )
        )
        save(out, "maintenance", audit)
        return applied

    def snapshot():
        i = len(samples)
        sid = f"{run_id}-{i:03}"
        raw = json.loads(
            inside(
                "ip", "netns", "exec", "r1", "python3", "-c", COLLECT, str(origin), sid + "-request"
            )
        )
        collected = now()
        row = dict(
            sampleId=sid,
            sequence=i,
            runId=run_id,
            target=inv["target"],
            prefix=PREFIX,
            version=inv["version"],
            nextHops=installed_hops(raw["rawRoute"], PREFIX),
            neighborFull=read_neighbor(raw["rawNeighbor"], PEER),
            collectedMs=collected,
            **raw,
        )
        samples.append(row)
        events.extend(changed_lsas(raw["rawLsdb"], previous, run_id, sid, raw["lsaMs"], collected))
        save(out, "samples", samples)
        save(out, "events", events)
        return row

    def pause(scheduled):
        time.sleep(max(0, (scheduled - now()) / 1000))

    def label(kind, start, end, change_id):
        incidents.append(
            dict(
                incidentId=f"{run_id}-{kind}",
                runId=run_id,
                site=inv["site"],
                evidence=f"maintenance.json#{change_id}",
                cause="approved",
                kind=kind,
                startMs=start,
                endMs=end,
                collectionComplete=True,
            )
        )
        save(out, "incidents", incidents)

    def observe_only(row):
        if observe:
            obs = dict(
                runId=run_id,
                observationId=row["sampleId"] + "-observation",
                target=inv["target"],
                version=inv["version"],
                action="observe",
                sampleIds=[row["sampleId"]],
                requestIds=[row["probe"]["requestId"]],
            )
            transport.append(observe(obs))
            save(out, "transport", transport)

    def poll_changes(start_ms, count, period_ms, registered):
        nonlocal handled_gate
        for i in range(count):
            pause(start_ms + i * period_ms)
            row = snapshot()
            current = json.loads((out / "inventory.json").read_text())
            gate = restore_evidence(samples, inv, start_ms, current["version"])
            decisions.append(
                dict(
                    sampleId=row["sampleId"],
                    decisionMs=now(),
                    changedMs=start_ms,
                    qualified=gate is not None,
                )
            )
            save(out, "decisions", decisions)
            if not gate or handled_gate:
                continue
            save(out, "gate", gate)
            if mode != "restore":
                observe_only(row)
            else:

                def fixed_restore():
                    if receipts:
                        return receipts[0]
                    if (
                        json.loads((out / "inventory.json").read_text()) != inv
                        or config() != registered["withdrawn"]
                    ):
                        raise RuntimeError(
                            "inventory or running config differs from the pre-registered target"
                        )
                    t = configure("lo", ADVERTISEMENT, "fixed-baseline-restore")
                    if config() != registered["approved"]:
                        raise RuntimeError("restored running config failed baseline readback")
                    receipt = dict(
                        runId=run_id,
                        observationId=gate["observationId"],
                        applied=True,
                        appliedMs=t,
                        configReadbackMs=now(),
                        operation=ADVERTISEMENT,
                        target="r2.interface.lo",
                        version=inv["version"],
                    )
                    receipts.append(receipt)
                    save(out, "receipts", receipts)
                    return receipt

                if apply_approved:
                    transport.append(apply_approved(gate, fixed_restore))
                    save(out, "transport", transport)
                else:
                    fixed_restore()
            handled_gate = True

    launched = False
    try:
        docker(
            "run",
            "-d",
            "--network",
            "none",
            "--cap-add",
            "NET_ADMIN",
            "--cap-add",
            "SYS_ADMIN",
            "--pids-limit",
            "128",
            "--name",
            container,
            "--entrypoint",
            "sleep",
            IMAGE,
            "300",
        )
        launched = True
        inside("sh", "-ec", SETUP)
        inside(
            "sh",
            "-ec",
            'ip netns exec r2 python3 -u -c "$1" >/tmp/service-rx.jsonl 2>&1 </dev/null &',
            "sh",
            SERVER,
        )
        manifest["frrVersion"] = vty("show version").splitlines()[0]
        manifest["dockerVersion"] = docker("version", "--format", "{{.Server.Version}}")
        manifest["imageId"] = docker("inspect", "--format", "{{.Image}}", container)
        save(out, "manifest", manifest)
        healthy = 0
        while healthy < 3:
            if now() > 40000:
                raise RuntimeError("baseline adjacency, route and service did not converge")
            next_poll = now() + 1000
            row = snapshot()
            healthy = (
                healthy + 1
                if (row["neighborFull"] and route_state(row, inv) and service_state(row))
                else 0
            )
            pause(next_poll)
        baseline = config()
        save(
            out,
            "baseline",
            dict(
                config=baseline,
                version=1,
                authorizedTarget="r2.interface.lo",
                prefix=PREFIX,
                fixedOperation=ADVERTISEMENT,
            ),
        )
        start = configure("p2", "ip ospf cost 11", "normal-cost-update")
        # Both arms register the exact allowed substitution before the first scored poll.
        registered = registered_configs(audit[-1]["after"])
        save(out, "registered-configs", registered)
        poll_changes(start, 10, 1000, registered)
        end = now()
        label("normal_convergence", start, end, run_id + "-normal-cost-update")
        normal_healthy = [
            row
            for row in samples
            if row["routeMs"] >= start and route_state(row, inv) and service_state(row)
        ]
        new_lsa = next(
            (e for e in events if e["eventMs"] >= start and e["advertisingRouter"] == PEER), None
        )
        if not normal_healthy or not new_lsa:
            raise RuntimeError("normal cost update did not produce an observable peer LSDB change")
        observe_only(normal_healthy[-1])
        if mode == "pilot":
            converge = next((r for r in normal_healthy if r["routeMs"] >= new_lsa["eventMs"]), None)
            if not converge:
                raise RuntimeError("no healthy readback after the normal LSDB change")
            settle = converge["probe"]["completedMs"] - start
            protocol = dict(
                pilotRun=run_id,
                normalReadbackMs=round(settle, 3),
                deadIntervalMs=4000,
                helloIntervalMs=1000,
                pollMs=1000,
                graceMs=max(4000, math.ceil(settle / 1000) * 1000 + 1000),
                postChangePolls=24,
                deadlineMs=250,
                targetMs=100,
                sourceHashes=source_hashes(),
                normalPolicy="allow p2 cost 11; approved next hop and service retained",
                driftPolicy="withdraw r2 loopback from OSPF; preapproved restore advertises only r2 lo",
            )
            save(out, "protocol", protocol)
        else:
            change = configure("lo", "no " + ADVERTISEMENT, "approved-loopback-withdrawal")
            if audit[-1]["after"] != registered["withdrawn"]:
                raise RuntimeError("approved withdrawal differs from the registered target")
            poll_changes(change, protocol["postChangePolls"], protocol["pollMs"], registered)
            label("approved_drift", change, now(), run_id + "-approved-loopback-withdrawal")
        save(out, "receipts", receipts)
        save(out, "transport", transport)
        report = evaluate(inv, events, incidents, samples, receipts)
        save(out, "score", report)
        return report
    except BaseException as exc:
        save(out, "failure", dict(error=repr(exc), elapsedMs=now()))
        raise
    finally:
        if launched:
            try:
                received = inside("cat", "/tmp/service-rx.jsonl")
                (out / "service-rx.jsonl").write_text(received + "\n")
            finally:
                docker("rm", "-f", container)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["pilot", "observe", "restore"])
    p.add_argument("--output", type=Path)
    p.add_argument("--protocol", type=Path, default=ROOT / "pilot/protocol.json")
    p.add_argument("--coordinator", nargs="?", const="http://127.0.0.1:28082")
    p.add_argument("--bridge-port", type=int, default=25121)
    args = p.parse_args()
    protocol = None if args.mode == "pilot" else json.loads(args.protocol.read_text())
    if args.coordinator:
        from network_security_bridge import SecurityBridge

        with SecurityBridge(
            "ospf", coordinator_url=args.coordinator, port=args.bridge_port
        ) as bridge:
            report = run_arm(
                args.mode, args.output or ROOT / args.mode, bridge.apply, bridge.observe, protocol
            )
    else:
        report = run_arm(args.mode, args.output or ROOT / args.mode, protocol=protocol)
    for row in report["incidents"]:
        print(row["incidentId"], row["route"], row["service"], "writes", row["writes"])


if __name__ == "__main__":
    main()
