"""Run a predeclared batch against the live Java/Kafka paper profile."""

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
DEFAULT_PROTOCOL = HERE / "paper_protocol.json"
TARGET_DOMAINS = {
    "normal": set(),
    "transport-congestion": {"transport"},
    "edge-overload": {"edge"},
    "both-domains": {"transport", "edge"},
    "capacity-limit": {"edge"},
    "missing-observation": {"edge"},
    "local-budget-only": set(),
}


def encode(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(encode(obj) + b"\n")
    tmp.replace(path)


def read_protocol(path=DEFAULT_PROTOCOL):
    path = Path(path)
    protocol = json.loads(path.read_text())
    if (
        protocol["confirmation_ticks"] != 3
        or protocol["rules"]["max_changes_per_tick"] != 1
    ):
        raise ValueError(
            "profile v1 uses three confirmation ticks and at most one change per tick"
        )
    protocol["workload_spec"] = json.loads(
        (path.parent / protocol["workload"]).read_text()
    )
    return protocol


def planned_rows(p):
    return [
        (s, m, seed)
        for seed in range(p["seed_first"], p["seed_last"] + 1)
        for s in p["scenarios"]
        for m in p["modes"]
    ]


def inputs_for(p, scenario, seed):
    """Paired exogenous inputs; the policy and run identifier do not enter the generator."""
    rng = random.Random(seed)
    w = p["workload_spec"]
    transport, edge = [], []
    for tick in range(p["ticks"]):
        active = tick >= p["onset"]
        base = rng.uniform(*w["transport_base_ms"])
        congested = rng.uniform(*w["congested_penalty_ms"])
        mild = rng.uniform(*w["budget_penalty_ms"])
        service = rng.uniform(*w["service_ms"])
        normal = rng.randint(*w["normal_arrivals"])
        heavy = rng.randint(*w["overload_arrivals"])
        extreme = rng.randint(*w["capacity_arrivals"])
        penalty = 0
        if active and scenario in ("transport-congestion", "both-domains"):
            penalty = congested
        elif active and scenario == "local-budget-only":
            penalty = mild
        arrivals = normal
        if active and scenario in (
            "edge-overload",
            "both-domains",
            "missing-observation",
        ):
            arrivals = heavy
        elif active and scenario == "capacity-limit":
            arrivals = extreme
        transport.append(
            {
                "base_ms": round(base, 3),
                "link_penalty_ms": {w["link"]: round(penalty, 3)},
            }
        )
        edge.append(
            {
                "arrivals": arrivals,
                "service_ms": round(service, 3),
                "missing": scenario == "missing-observation"
                and tick in w["missing_ticks"],
            }
        )
    return {"transport": transport, "edge": edge}


def classify(trace, target, onset, scenario):
    first = recovered = None
    streak = changes = off_target = unknown = relapses = 0
    recovering = False
    for expected_tick, event in enumerate(trace):
        tick = event["tick"]
        if tick != expected_tick:
            raise ValueError(f"out-of-order tick {tick}, expected {expected_tick}")
        receipt = event.get("receipt") or {}
        action = event.get("action") or {}
        if receipt.get("changed") is True:
            changes += 1
            if tick < onset or action.get("domain") not in TARGET_DOMAINS[scenario]:
                off_target += 1
        if tick < onset:
            continue
        ms = event.get("e2e_ms")
        if event.get("status") != "ok" or ms is None:
            streak = 0
            unknown += 1
            continue
        if ms > target:
            if recovered is not None and not recovering:
                relapses += 1
            if first is None:
                first = tick
            streak = 0
            recovering = True
        elif recovering:
            streak += 1
            if streak == 3:
                recovering = False
                if recovered is None:
                    recovered = tick
    if recovered is not None:
        outcome = "recovered"
    elif unknown:
        outcome = "insufficient"
    elif first is None:
        outcome = "healthy"
    else:
        outcome = "timeout"
    return {
        "outcome": outcome,
        "ttr": None if recovered is None else recovered - first,
        "first_violation": first,
        "recovery_tick": recovered,
        "changed": changes,
        "off_target_changes": off_target,
        "unknown_ticks": unknown,
        "relapses": relapses,
        "observed_ticks": len(trace),
    }


def request(url, payload=None):
    body = None if payload is None else encode(payload)
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"HTTP {exc.code} at {url}: {exc.read(350).decode(errors='replace')}"
        ) from exc


def source_manifest():
    paths = [
        DEFAULT_PROTOCOL,
        HERE / "paper_experiment.py",
        HERE / "paper_report.py",
        HERE / "paper_scenarios/workload.json",
        PROJECT / "ai-engine/paper_api.py",
        PROJECT / "ai-engine/topology.py",
        PROJECT / "simulation/paper_resource.py",
        PROJECT / "simulation/paper_http.py",
        PROJECT / "simulation/metric_generator.py",
        PROJECT / "docker-compose.paper.yml",
    ]
    for module in ("orchestrator-service", "collector-service"):
        paths.extend((PROJECT / module / "src").rglob("*.java"))
        paths.extend((PROJECT / module / "src/main").rglob("*.yml"))
        paths.append(PROJECT / module / "pom.xml")
    for folder in ("contracts/paper", "deploy/paper"):
        paths.extend(
            p
            for p in (PROJECT / folder).rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
    return {
        str(p.relative_to(PROJECT)): digest(p.read_bytes())
        for p in sorted(set(paths))
        if p.is_file()
    }


def start_stack(directory):
    log = directory / "startup.log"
    try:
        with log.open("wb") as f:
            subprocess.run(
                [PROJECT / "deploy/paper/stack.sh", "up"],
                stdout=f,
                stderr=subprocess.STDOUT,
                check=True,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"stack startup failed ({exc}); see startup.log"
    return None


def verify_intent(intent, protocol):
    for domain, share in zip(
        ("transport", "edge"), protocol["rules"]["budget_split"], strict=True
    ):
        expected = protocol["target_ms"] * share
        if not math.isclose(
            intent["budgets"][domain], expected, abs_tol=1e-9, rel_tol=0
        ):
            raise ValueError(f"registered and deployed {domain} budgets differ")


def run_episode(
    directory, row, p, urls, protocol_hash, batch_id, feed, startup_error=None
):
    scenario, mode, seed = row
    slug = f"{scenario}.{mode}.{seed}"
    out = directory / slug
    out.mkdir()
    # The controller/ENI must never receive a scenario label or seed in a correlation ID.
    run_id = uuid.uuid5(uuid.NAMESPACE_URL, batch_id + "/" + slug).hex
    manifest = {
        "run_id": run_id,
        "service_id": "svc",
        "scenario": scenario,
        "mode": mode,
        "seed": seed,
        "input_sha256": digest(encode(feed)),
        "protocol_sha256": protocol_hash,
        "ticks": p["ticks"],
        "target_ms": p["target_ms"],
        "onset": p["onset"],
    }
    write_json(out / "manifest.json", manifest)
    trace = []
    try:
        if startup_error:
            raise RuntimeError(startup_error)
        for domain, samples in feed.items():
            request(urls[domain] + "/setup", {"run_id": run_id, "samples": samples})
        intent = request(
            urls["coord"] + "/paper/intents",
            {
                "run_id": run_id,
                "service_id": "svc",
                "mode": mode,
                "max_latency_ms": p["target_ms"],
            },
        )
        write_json(out / "intent.json", intent)
        verify_intent(intent, p)
        with gzip.open(out / "trace.jsonl.gz", "wb", compresslevel=3) as f:
            for tick in range(p["ticks"]):
                event = request(
                    urls["coord"] + "/paper/step", {"run_id": run_id, "tick": tick}
                )
                if event["run_id"] != run_id or event["tick"] != tick:
                    raise ValueError("step identity mismatch")
                f.write(encode(event) + b"\n")
                trace.append(event)
        result = classify(trace, p["target_ms"], p["onset"], scenario)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        result = {
            "outcome": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "observed_ticks": len(trace),
            "ttr": None,
            "changed": None,
            "off_target_changes": None,
        }
    write_json(out / "summary.json", result)
    return slug, result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", type=Path, default=DEFAULT_PROTOCOL)
    parser.add_argument("--scenario", choices=list(TARGET_DOMAINS))
    parser.add_argument(
        "--mode", choices=["observe", "local", "coordinated"], default="coordinated"
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument(
        "--start-stack",
        action="store_true",
        help="Start the local stack after registering the planned runs. Logs stay in the batch directory.",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    p = read_protocol(args.protocol)
    if args.scenario and args.pilot:
        parser.error("--scenario and --pilot are mutually exclusive")
    if args.scenario:
        rows = [(args.scenario, args.mode, args.seed)]
    elif args.pilot:
        rows = [
            (s, m, seed)
            for seed in p["pilot_seeds"]
            for s in p["scenarios"]
            for m in p["modes"]
        ]
    else:
        rows = planned_rows(p)
    directory = args.out or HERE / "results" / "paper" / uuid.uuid4().hex[:14]
    directory.mkdir(parents=True, exist_ok=False)
    batch_id = uuid.uuid4().hex[:12]
    urls = {
        name: os.getenv(url_env, "http://127.0.0.1:" + os.getenv(port_env, port))
        for name, url_env, port_env, port in (
            ("coord", "PAPER_COORD_URL", "PAPER_COORDINATOR_PORT", "18082"),
            ("transport", "PAPER_TRANSPORT_URL", "PAPER_TRANSPORT_PORT", "15011"),
            ("edge", "PAPER_EDGE_URL", "PAPER_EDGE_PORT", "15012"),
        )
    }
    sources = source_manifest()
    protocol_hash = digest(encode(p))
    index = {
        "batch_id": batch_id,
        "protocol": p,
        "protocol_sha256": protocol_hash,
        "sources": sources,
        "source_sha256": digest(encode(sources)),
        "python": platform.python_version(),
        "system": platform.platform(),
        "jobs": args.jobs,
        "git_head": subprocess.check_output(
            ["git", "-C", str(PROJECT), "rev-parse", "HEAD"], text=True
        ).strip(),
        "planned": [f"{s}.{m}.{seed}" for s, m, seed in rows],
        "input_directory": "inputs",
        "endpoints": urls,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    write_json(directory / "index.json", index)
    input_dir = directory / index["input_directory"]
    input_dir.mkdir()
    feeds = {}
    for scenario, seed in dict.fromkeys((s, seed) for s, _, seed in rows):
        feed = inputs_for(p, scenario, seed)
        write_json(input_dir / f"{scenario}.{seed}.json", feed)
        feeds[scenario, seed] = feed
    startup_error = start_stack(directory) if args.start_stack else None
    failures = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [
            pool.submit(
                run_episode,
                directory,
                row,
                p,
                urls,
                protocol_hash,
                batch_id,
                feeds[row[0], row[2]],
                startup_error,
            )
            for row in rows
        ]
        for i, f in enumerate(concurrent.futures.as_completed(futures), 1):
            slug, result = f.result()
            failures += result["outcome"] == "failed"
            if i <= 3 or i % 20 == 0 or result["outcome"] == "failed":
                print(f"{i}/{len(rows)} {slug} {result}", flush=True)
    write_json(
        directory / "finished.json",
        {
            "episodes": len(rows),
            "failed": failures,
            "finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )
    print(f"{directory} complete. episodes={len(rows)} failed={failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
