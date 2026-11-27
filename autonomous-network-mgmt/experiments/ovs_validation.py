"""Acceptance test of a scoped, expiring OVS rule using eight ordinary UDP messages per phase."""

import argparse
import contextlib
import json
import math
import re
import selectors
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

REQUESTS = 4
INTERVAL = 0.1
DEADLINE = 0.35
PHASE_SECONDS = 1
EXPIRY = 6
COOKIE = "0xa110"
RULE = (
    f"cookie={COOKIE},priority=100,hard_timeout={EXPIRY},in_port=1,udp,"
    "nw_src=10.77.0.1,nw_dst=10.77.0.2,tp_src=32101,tp_dst=32001,actions=drop"
)
FLOWS = {"designated": (32101, 32001), "bystander": (32102, 32002)}


def run(*cmd):
    return subprocess.check_output(list(map(str, cmd)), text=True, timeout=25).strip()


def setup():
    """All interfaces live in the container's disconnected namespace or its two children."""
    Path("/run/openvswitch").mkdir(exist_ok=True)
    run("ovsdb-tool", "create", "/tmp/validation.db", "/usr/share/openvswitch/vswitch.ovsschema")
    run(
        "ovsdb-server",
        "--remote=punix:/run/openvswitch/db.sock",
        "--pidfile",
        "--detach",
        "/tmp/validation.db",
    )
    run("ovs-vsctl", "--no-wait", "init")
    run("ovs-vswitchd", "--pidfile", "--detach")
    run(
        "ovs-vsctl",
        "add-br",
        "br0",
        "--",
        "set",
        "Bridge",
        "br0",
        "datapath_type=netdev",
        "fail_mode=secure",
    )
    for i, (name, ip, mac) in enumerate(
        [("source", "10.77.0.1", "02:00:00:00:00:01"), ("sink", "10.77.0.2", "02:00:00:00:00:02")], 1
    ):
        p = subprocess.Popen(
            ["unshare", "--net", "sleep", "infinity"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            if Path(f"/proc/{p.pid}/ns/net").readlink() != Path("/proc/self/ns/net").readlink():
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("endpoint namespace failed")
        Path("/tmp/" + name + ".pid").write_text(str(p.pid))
        port = "port" + str(i)
        run("ip", "link", "add", port, "type", "veth", "peer", "name", name)
        run("ip", "link", "set", "dev", name, "netns", p.pid)
        run("ip", "link", "set", "dev", port, "up")
        run(
            "ovs-vsctl",
            "add-port",
            "br0",
            port,
            "--",
            "set",
            "Interface",
            port,
            "ofport_request=" + str(i),
        )
        prefix = ["nsenter", "-n", "-t", p.pid]
        run(*prefix, "ip", "link", "set", "dev", name, "address", mac, "up")
        run(*prefix, "ip", "addr", "add", ip + "/24", "dev", name)
        # The AF_PACKET userspace datapath needs completed checksums from each veth.
        run(*prefix, "ethtool", "-K", name, "tx", "off")
    run("ovs-ofctl", "add-flow", "br0", "priority=1,in_port=1,actions=output:2")
    run("ovs-ofctl", "add-flow", "br0", "priority=1,in_port=2,actions=output:1")
    source = Path("/tmp/source.pid").read_text()
    run(
        "nsenter",
        "-n",
        "-t",
        source,
        "ip",
        "neigh",
        "replace",
        "10.77.0.2",
        "lladdr",
        "02:00:00:00:00:02",
        "dev",
        "source",
    )
    sink = Path("/tmp/sink.pid").read_text()
    subprocess.Popen(
        ["nsenter", "-n", "-t", sink, "python3", __file__, "receive"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        if Path("/tmp/ready").exists():
            return
        time.sleep(0.02)
    raise RuntimeError("receiver failed to bind")


def receive():
    selector = selectors.DefaultSelector()
    for _, dst_port in FLOWS.values():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("10.77.0.2", dst_port))
        selector.register(s, selectors.EVENT_READ)
    with open("/tmp/received.jsonl", "w", buffering=1) as handle:
        Path("/tmp/ready").touch()
        while True:
            for key, _ in selector.select():
                data, _ = key.fileobj.recvfrom(100)
                t = time.monotonic_ns()
                handle.write(
                    json.dumps({"id": data.decode("ascii").rstrip(), "t_ns": t, "bytes": len(data)})
                    + "\n"
                )


def send(phase):
    sockets = {}
    sent = []
    for name, (src_port, _) in FLOWS.items():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("10.77.0.1", src_port))
        sockets[name] = s
    start = time.monotonic()
    for n in range(REQUESTS):
        time.sleep(max(0, start + n * INTERVAL - time.monotonic()))
        for name, (_, dst_port) in FLOWS.items():
            identifier = f"{phase}/{name}/{n}"
            payload = identifier.ljust(80).encode("ascii")
            t = time.monotonic_ns()
            sockets[name].sendto(payload, ("10.77.0.2", dst_port))
            sent.append({"id": identifier, "flow": name, "bytes": len(payload), "t_ns": t})
    time.sleep(max(0, start + PHASE_SECONDS - time.monotonic()))
    print(json.dumps(sent))


def summarize(sent, received):
    delays = []
    missing = late = duplicates = good_bytes = 0
    for msg in sent:
        matches = sorted(x["t_ns"] for x in received if x["id"] == msg["id"])
        if not matches:
            missing += 1
            continue
        duplicates += len(matches) - 1
        latency = (matches[0] - msg["t_ns"]) / 1e6
        if 0 <= latency <= DEADLINE * 1000:
            delays.append(latency)
            good_bytes += msg["bytes"]
        else:
            late += 1
    return {
        "sent": len(sent),
        "received_in_deadline": len(delays),
        "missing": missing,
        "late": late,
        "duplicates": duplicates,
        "success_rate": len(delays) / len(sent),
        "goodput_payload_bytes_s": good_bytes / PHASE_SECONDS,
        "p95_ms": sorted(delays)[math.ceil(0.95 * len(delays)) - 1] if delays else None,
    }


def trial(out, policy, image, bridge):
    run_id = f"ovs-{policy}-{uuid.uuid4().hex[:12]}"
    name = run_id

    def ex(*cmd):
        return run("docker", "exec", name, *cmd)

    def flows():
        return ex("ovs-ofctl", "dump-flows", "br0")

    phase_data = {}
    event = {
        "runId": run_id,
        "observationId": run_id + "-policy",
        "scope": "ovs-tagged-flow",
        "action": "temporary-drop",
        "version": 1,
        "hardTimeoutSeconds": EXPIRY,
    }
    evidence = {
        "runId": run_id,
        "arm": policy,
        "bridge": bool(bridge),
        "phases": phase_data,
        "spec": {
            "n_per_flow": REQUESTS,
            "interval_s": INTERVAL,
            "phase_s": PHASE_SECONDS,
            "receiver_deadline_s": DEADLINE,
            "hard_timeout_s": EXPIRY,
            "target": RULE,
        },
    }
    started = False
    try:
        run(
            "docker",
            "run",
            "-d",
            "--rm",
            "--network=none",
            "--cap-add",
            "NET_ADMIN",
            "--cap-add",
            "SYS_ADMIN",
            "--device",
            "/dev/net/tun",
            "--name",
            name,
            image,
            "sleep",
            "240",
        )
        started = True
        run("docker", "cp", __file__, name + ":/tmp/experiment.py")
        ex("python3", "/tmp/experiment.py", "setup")
        evidence["switch_version"] = ex("ovs-vswitchd", "--version")
        evidence["image_id"] = run("docker", "inspect", "--format", "{{.Image}}", name)
        src_pid = ex("cat", "/tmp/source.pid")

        def phase(key):
            sent = json.loads(
                ex("nsenter", "-t", src_pid, "-n", "python3", "/tmp/experiment.py", "send", key)
            )
            text = ex("cat", "/tmp/received.jsonl")
            received = [json.loads(row) for row in text.splitlines()]
            phase_data[key] = {
                "sent": sent,
                "received": [r for r in received if r["id"].startswith(key + "/")],
                "flows": {k: summarize([s for s in sent if s["flow"] == k], received) for k in FLOWS},
            }

        phase("before")
        evidence["before"] = flows()
        writes = []

        def fixed_install():
            if writes:
                return writes[0]
            begin = time.monotonic_ns()
            ex("ovs-ofctl", "add-flow", "unix:/run/openvswitch/br0.mgmt", RULE)
            readback = flows()
            if COOKIE not in readback:
                raise RuntimeError("switch did not return the approved cookie")
            receipt = {
                "applied": True,
                "installed_ns": begin,
                "readback_ns": time.monotonic_ns(),
                "readback": readback,
                "scope": "ovs-tagged-flow",
            }
            writes.append(receipt)
            return receipt

        pivot = time.monotonic()
        if policy == "enforce":
            evidence["install"] = bridge.apply(event, fixed_install) if bridge else fixed_install()
        elif bridge:
            evidence["observation"] = bridge.observe(event)
        phase("during")
        evidence["during"] = flows()
        if policy == "enforce":
            evidence["duplicate"] = bridge.apply(event, fixed_install) if bridge else fixed_install()
        time.sleep(max(0, pivot + EXPIRY - time.monotonic()))
        for _ in range(40):
            evidence["post_expiry"] = flows()
            if COOKIE not in evidence["post_expiry"]:
                break
            time.sleep(0.1)
        phase("after")
        evidence["writes"] = len(writes)
        if bridge:
            evidence["final_observation"] = bridge.observe(
                {
                    "runId": run_id,
                    "observationId": run_id + "-outcome",
                    "flowReadback": evidence["post_expiry"],
                    "receiver": {key: row["flows"] for key, row in phase_data.items()},
                }
            )
        if policy == "enforce":
            # Interrupt only this disposable switch's management socket; the packet path stays live.
            endpoint = "/run/openvswitch/br0.mgmt"
            ex("mv", endpoint, endpoint + ".offline")
            invoked = []

            def unavailable_install():
                invoked.append(time.monotonic_ns())
                ex("ovs-ofctl", "add-flow", "unix:" + endpoint, RULE)
                raise AssertionError("management endpoint unexpectedly accepted a write")

            try:
                err_event = dict(event, observationId=run_id + "-unavailable")
                if bridge:
                    bridge.apply(err_event, unavailable_install)
                else:
                    unavailable_install()
            except (RuntimeError, subprocess.CalledProcessError) as err:
                evidence["failed_apply"] = {"error": str(err), "invocations": len(invoked)}
            finally:
                ex("mv", endpoint + ".offline", endpoint)
            evidence["failed_apply"]["readback_after_reconnect"] = flows()

        counts = re.search(r"cookie=0xa110,.*?n_packets=(\d+)", evidence["during"])
        evidence["matched_target_packets"] = int(counts.group(1)) if counts else 0
        evidence["accepted"] = (
            len(writes) == int(policy == "enforce")
            and COOKIE not in evidence["before"]
            and (
                policy == "observe"
                or (
                    evidence["failed_apply"]["invocations"] == 1
                    and COOKIE not in evidence["failed_apply"]["readback_after_reconnect"]
                )
            )
            and COOKIE not in evidence["post_expiry"]
            and evidence["matched_target_packets"] == (REQUESTS if policy == "enforce" else 0)
            and all(
                row["flows"][f]["received_in_deadline"]
                == (0 if key == "during" and f == "designated" and policy == "enforce" else REQUESTS)
                and row["flows"][f]["duplicates"] == 0
                and row["flows"][f]["late"] == 0
                for key, row in phase_data.items()
                for f in FLOWS
            )
        )
    except Exception as exc:
        evidence.update(accepted=False, error=repr(exc))
        raise
    finally:
        if started:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        (out / (run_id + ".json")).write_text(json.dumps(evidence, indent=2) + "\n")
    return evidence


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        return setup()
    if len(sys.argv) > 1 and sys.argv[1] == "receive":
        return receive()
    if len(sys.argv) > 1 and sys.argv[1] == "send":
        return send(sys.argv[2])
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--image", default="vagus-ovs-validation:local")
    p.add_argument("--coordinator")
    args = p.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    ctx = contextlib.nullcontext()
    if args.coordinator:
        from network_security_bridge import SecurityBridge

        ctx = SecurityBridge("ovs", coordinator_url=args.coordinator, port=25122)
    with ctx as bridge:
        results = [trial(args.out, arm, args.image, bridge) for arm in ["observe", "enforce"]]
    print([(r["runId"], r["accepted"]) for r in results])
    return 0 if all(r["accepted"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
