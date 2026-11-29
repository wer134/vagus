"""Paired two-flow trials against the running Java/Kafka network-v2 profile."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gzip
import itertools
import json
import math
import os
from pathlib import Path
import random
import statistics
import subprocess
import time
import uuid

from paper_experiment import PROJECT, HERE, digest, encode, request, write_json

MODES = ("observe", "local", "coordinated")
HORIZON = 45
ONSET = 5
POLICY = {"topologies":["k4","ring"], "layouts":[1,2], "loads":["normal","bottleneck"],
          "modes":MODES, "ticks":HORIZON, "onset":ONSET, "tick_ms":100, "target_ms":100,
          "confirmation":3, "pilot_seeds":list(range(50,53)), "main_seeds":list(range(2000,2020)),
          "A_mbps":6, "B_mbps":5, "variation":0.05}


def matrix(phase):
    if phase == "smoke":
        return [("ring", 1, "bottleneck", "coordinated", 50)]
    if phase == "independent":
        return [("k4", 1, "normal", "observe", 50), ("ring", 1, "bottleneck", "coordinated", 50),
                ("k4", 2, "bottleneck", "local", 52)]
    return list(itertools.product(POLICY["topologies"], POLICY["layouts"], POLICY["loads"],
                                  MODES, POLICY[phase + "_seeds"]))


def workloads(seed):
    rng = random.Random(seed)
    return [{flow: round(rate * (1 + rng.uniform(-0.05, 0.05)), 8) for flow, rate in (("A",6),("B",5))}
            for _ in range(HORIZON)]


def percentile95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1] if values else None


def score(trace, horizon=HORIZON):
    if [row["tick"] for row in trace] != list(range(horizon)):
        raise ValueError("incomplete episode")
    results = {}
    for flow in ("A", "B"):
        completions, receipt_boundary, observed_breaches = {}, {}, {}
        missing = set()
        for row in trace:
            for name, issue in row.get("missing_probes", []):
                if name == flow:
                    missing.add(issue)
            boundary = (row["tick"] + 1) * 100
            for marker in row.get("outstanding", []):
                _, ident_flow, issued = marker.rsplit("/", 2)
                issue = int(issued)
                if ident_flow == flow and boundary - issue * 100 >= 100:
                    observed_breaches.setdefault(issue, boundary)
            for probe in row["completed"]:
                if probe["flow_id"] != flow:
                    continue
                issue = probe["issue_tick"]
                end = probe["exit_ms"]
                if issue in completions or probe["ingress_ms"] != issue * 100 or not (
                        issue <= row["tick"] and issue * 100 <= end <= (row["tick"] + 1) * 100 + 1e-7):
                    raise ValueError("duplicate, inconsistent or future completion")
                completions[issue] = end
                receipt_boundary[issue] = boundary
                if end - issue * 100 > 100:
                    observed_breaches.setdefault(issue, boundary)
        outstanding = {int(pid.rsplit("/", 1)[1]) for pid in trace[-1].get("outstanding", [])
                       if pid.rsplit("/", 2)[-2] == flow}
        if outstanding.intersection(completions):
            raise ValueError("completed probe also recorded outstanding")
        for issue in range(ONSET, horizon):
            if issue not in completions and issue not in outstanding:
                missing.add(issue)
        states, delays, bounds = {}, [], []
        censored = 0
        for tick in range(ONSET, horizon):
            if tick in missing:
                states[tick] = "breach" if tick in observed_breaches else "unknown"
                continue
            if tick in completions:
                latency = completions[tick] - 100 * tick
                delays.append(latency)
                states[tick] = "good" if latency <= 100 else "breach"
            else:
                latency = (horizon - tick) * 100
                censored += 1
                # Outstanding after an inclusive cutoff excludes completion at the deadline itself.
                states[tick] = "breach" if latency >= 100 else "unknown"
            bounds.append(latency)
        breaches = [t for t, state in states.items() if state == "breach"]
        first = breaches[0] if breaches else None
        first_observed = min((observed_breaches[t] for t in breaches), default=None)
        recovered, recovery_clock, recovery_boundary, possible = None, None, None, False
        if first is not None:
            for end in range(first+3, horizon):
                group = range(end-2, end+1)
                if all(states[t] == "good" for t in group):
                    recovered = end
                    recovery_clock = max(completions[t] for t in group)
                    recovery_boundary = max(receipt_boundary[t] for t in group)
                    if recovery_boundary >= first_observed:
                        break
                    recovered, recovery_clock, recovery_boundary = None, None, None
                if all(states[t] != "breach" for t in group):
                    possible = True
        unknown = sum(s == "unknown" for s in states.values())
        if recovered is not None:
            outcome = "recovered"
        elif first is None:
            outcome = "insufficient" if unknown else "healthy"
        else:
            outcome = "insufficient" if possible else "timeout"
        results[flow] = dict(outcome=outcome, scheduled=len(states), valid=len(states)-unknown, unknown=unknown,
                             violations=len(breaches), censored=censored, missing=len(set(states) & missing),
                             first_breach_tick=first, recovery_issue_tick=recovered,
                             first_observed_breach_ms=first_observed, recovery_observed_ms=recovery_boundary,
                             recovery_ms_observed=None if recovered is None else recovery_boundary-first_observed,
                             subsequent_breaches=sum(t > recovered for t in breaches) if recovered is not None else None,
                             recovery_ms_from_deadline=None if recovered is None else recovery_clock-(first+1)*100,
                             p95_ms=percentile95(delays) if len(delays)==len(states) else None,
                             p95_completed_ms=percentile95(delays), p95_lower_bound_ms=percentile95(bounds) if not missing else None)
    results["actions"] = sum(bool(r.get("receipt", {}) and r["receipt"].get("changed")) for r in trace)
    results["max_queue_mbit"] = max((r.get("transport", {}).get("audit", {}).get("max_queue_mbit",0) for r in trace), default=0)
    results["max_mass_residual_mbit"] = max((abs(r.get("transport", {}).get("accounting", {}).get("residual_mbit",0)) for r in trace),default=0)
    return results


def sources():
    paths = {Path(__file__).resolve(), HERE/"paper_experiment.py", PROJECT/"simulation/paper_http.py",
             PROJECT/"ai-engine/paper_api.py", PROJECT/"ai-engine/topology.py"}
    paths.update((PROJECT/"simulation").glob("network*.py"))
    for module in ("collector-service","orchestrator-service"):
        paths.add(PROJECT/module/"pom.xml")
        for subtree in ("paper", "paper-common"):
            paths.update((PROJECT/module/"src"/subtree).rglob("*.java"))
    paths.update((PROJECT/"deploy/paper").glob("*.sh"))
    paths.add(PROJECT/"deploy/paper/local_stack.py")
    return {str(p.relative_to(PROJECT)):digest(p.read_bytes()) for p in sorted(paths)}


def run_episode(directory, row, batch, ports):
    topology, layout, load, mode, seed = row
    name = ".".join(map(str,row))
    run = uuid.uuid5(uuid.NAMESPACE_OID, batch + "/" + name).hex
    output = directory / name
    output.mkdir()
    trace = []
    result = dict(zip(("topology","layout","load","mode","seed"), row))
    result.update(run_id=run, episode=name, attempt=1)
    setup = dict(run_id=run,topology=topology,layout=layout,load=load,demands=workloads(seed))
    try:
        for domain in ("transport","edge"):
            request(ports[domain]+"/v2/setup",setup)
        intent = request(ports["coordinator"]+"/v2/intents",dict(run_id=run,mode=mode))
        write_json(output/"intent.json",intent)
        with gzip.open(output/"trace.jsonl.gz","wb",compresslevel=3) as stream:
            for tick in range(HORIZON):
                step = request(ports["coordinator"]+"/v2/step",dict(run_id=run,tick=tick))
                if step.get("tick") != tick or step.get("run_id") != run:
                    raise ValueError("mismatched run/tick")
                accounting = step["transport"]["accounting"]
                if abs(accounting["residual_mbit"]) > 1e-8:
                    raise ValueError("unbalanced mass")
                if step["receipt"]:
                    receipt, readback = step["receipt"],step["readback"]
                    if any(receipt[key]!=readback[key] for key in ("version","cost","link")):
                        raise ValueError("unconfirmed readback")
                stream.write(encode(step)+b"\n")
                trace.append(step)
        result.update(score(trace), status="ok")
    except Exception as error:
        result.update(status="failed", error=str(error), recorded_ticks=len(trace))
    write_json(output/"outcome.json",result)
    return result


def summary(rows):
    cells = []
    for condition, group in itertools.groupby(sorted(rows,key=cell_key),key=cell_key):
        all_rows=list(group)
        ok=[r for r in all_rows if r["status"]=="ok"]
        outcomes=Counter(r["A"]["outcome"] for r in ok)
        valid=sum(r["B"]["valid"] for r in ok)
        breaches=sum(r["B"]["violations"] for r in ok)
        recovery=[r["A"]["recovery_ms_observed"] for r in ok if r["A"]["outcome"]=="recovered"]
        cells.append(dict(zip(("topology","layout","load","mode"),condition)) |
                     dict(scheduled=len(all_rows),failed=len(all_rows)-len(ok), outcomes=dict(outcomes),
                          recoveries=outcomes["recovered"],recovery_fraction=outcomes["recovered"]/len(all_rows),
                          median_recovery_ms=statistics.median(recovery) if recovery else None,
                          B_violations=breaches,B_valid=valid,B_violation_rate=breaches/valid if valid else None,
                          B_scheduled=len(all_rows)*(HORIZON-ONSET),B_unobserved_failed=(len(all_rows)-len(ok))*(HORIZON-ONSET),
                          B_unknown=sum(r["B"]["unknown"] for r in ok),
                          actions=sum(r["actions"] for r in ok)))
    return cells


def cell_key(row):
    return tuple(row[key] for key in ("topology","layout","load","mode"))


def pilot_gate(rows):
    ok = [r for r in rows if r["status"] == "ok"]
    return (len(ok)==72 and len(rows)==72 and
            all(r["A"]["outcome"]=="healthy" and r["B"]["violations"]==0 for r in ok if r["load"]=="normal")
            and all(r["max_mass_residual_mbit"]<=1e-8 and r["B"]["scheduled"]==40 for r in ok)
            and all(r["max_queue_mbit"]>0 for r in ok if r["load"]=="bottleneck")
            and any(r["actions"] for r in ok))


def live_runtime(directory):
    """Bind the frozen trials to the running local processes, JARs and startup fingerprints."""
    directory = directory.resolve()
    names = ("transport","edge","eni","transport-manager","edge-manager","coordinator")
    fingerprints = {}
    for name in names:
        pid = int((directory/f"{name}.pid").read_text())
        owner = os.fsencode("PAPER_STACK_OWNER=" + str(directory/name))
        if owner not in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
            raise ValueError(f"runtime process owner mismatch for {name}")
        fingerprints[name] = (directory/f"{name}.sha256").read_text().strip()
    jars = {name:digest((directory/f"{name}.jar").read_bytes())
            for name in ("transport-manager","edge-manager","coordinator")}
    return {"startup_fingerprints":fingerprints,"running_jars":jars}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase",choices=("smoke","pilot","main","independent"))
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--freeze",type=Path)
    native_dir = Path(os.environ.get("XDG_STATE_HOME", Path.home()/".local/state"))/"anm-paper"
    checkout = digest(os.fsencode(PROJECT))[:12]
    parser.add_argument("--stack-dir",type=Path,default=Path(os.environ.get("PAPER_RUN_DIR",native_dir/(checkout+"-network-v2"))))
    parser.add_argument("--jobs",type=int,default=6)
    parser.add_argument("--coordinator",default="http://127.0.0.1:28082")
    parser.add_argument("--transport",default="http://127.0.0.1:25011")
    parser.add_argument("--edge",default="http://127.0.0.1:25012")
    args=parser.parse_args()
    if not 1 <= args.jobs <= 16: parser.error("jobs must be 1..16")
    ports={k:getattr(args,k) for k in ("coordinator","transport","edge")}
    manifest=sources()
    runtime=live_runtime(args.stack_dir)
    frozen=dict(sources=manifest,protocol=POLICY,runtime=runtime)
    fingerprint=digest(encode(frozen))
    if args.phase=="main":
        if not args.freeze: parser.error("main requires the passing pilot's --freeze")
        gate=json.loads(args.freeze.read_text())
        if not gate.get("passed") or gate["sha256"]!=fingerprint:
            parser.error("source/protocol does not match the passed pilot freeze")
    rows=matrix(args.phase)
    args.out.mkdir(parents=True,exist_ok=False)
    batch=uuid.uuid4().hex[:16]
    version=subprocess.check_output(["git","rev-parse","HEAD"],cwd=PROJECT,text=True).strip()
    write_json(args.out/"index.json",dict(batch=batch,phase=args.phase,planned=rows,sources=manifest,
               endpoints=ports,protocol=POLICY,runtime=runtime,fingerprint=fingerprint,commit=version,created_unix_s=time.time()))
    inputs=args.out/"inputs"
    inputs.mkdir()
    for seed in sorted({r[-1] for r in rows}): write_json(inputs/f"{seed}.json",workloads(seed))
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        out=list(pool.map(lambda row:run_episode(args.out,row,batch,ports),rows))
    write_json(args.out/"episodes.json",out)
    write_json(args.out/"cells.json",summary(out))
    if args.phase=="pilot":
        write_json(args.out/"freeze.json",dict(passed=pilot_gate(out),sha256=fingerprint,batch=batch,
                   protocol_sha256=digest(encode(POLICY)),sources_sha256=digest(encode(manifest))))
    failures=[r for r in out if r["status"]!="ok"]
    print(f"{args.phase} scheduled={len(out)} failed={len(failures)} batch={batch}",flush=True)
    if failures: print(failures[0],flush=True)
    return int(bool(failures) or (args.phase=="pilot" and not pilot_gate(out)))


if __name__=="__main__":
    raise SystemExit(main())
