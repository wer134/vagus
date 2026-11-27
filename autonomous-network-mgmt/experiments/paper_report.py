"""Recalculate paper figures and tables from the planned roster, trace and failure evidence."""

import argparse
import csv
import gzip
import json
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from paper_experiment import classify, digest, encode, inputs_for, write_json


def load_rows(index_path):
    index = json.loads(index_path.read_text())
    root = index_path.parent
    if len(set(index["planned"])) != len(index["planned"]):
        raise ValueError("duplicate planned episode")
    hashes = {}
    records = []
    for episode in index["planned"]:
        out = root / episode
        scenario, mode, seed_str = episode.split(".")
        seed = int(seed_str)
        pair = scenario, seed
        if pair not in hashes:
            expected = inputs_for(index["protocol"], scenario, seed)
            if "input_directory" in index:
                archived = root / index["input_directory"] / f"{scenario}.{seed}.json"
                if archived.is_file() and json.loads(archived.read_text()) != expected:
                    raise ValueError(
                        f"archived exogenous input differs from protocol for {pair}"
                    )
                if not archived.is_file() and (root / "finished.json").is_file():
                    raise ValueError(f"missing exogenous input for {pair}")
            hashes[pair] = digest(encode(expected))
        workload = hashes[pair]
        if (
            not (out / "summary.json").exists()
            and not (root / "finished.json").exists()
        ):
            records.append(
                {
                    "episode": episode,
                    "scenario": scenario,
                    "mode": mode,
                    "seed": seed,
                    "input_sha256": workload,
                    "outcome": "failed",
                    "changed": None,
                    "ttr": None,
                    "off_target_changes": None,
                    "error": "batch interrupted before final episode summary",
                }
            )
            continue
        manifest = json.loads((out / "manifest.json").read_text())
        saved = json.loads((out / "summary.json").read_text())
        if (
            manifest["protocol_sha256"] != index["protocol_sha256"]
            or manifest["input_sha256"] != workload
            or (manifest["scenario"], manifest["mode"], manifest["seed"])
            != (scenario, mode, seed)
        ):
            raise ValueError(
                f"manifest disagrees with the registered protocol or inputs in {episode}"
            )
        if saved["outcome"] != "failed":
            with gzip.open(out / "trace.jsonl.gz", "rt") as f:
                trace = [json.loads(line) for line in f]
            if len(trace) != manifest["ticks"] or any(
                e["run_id"] != manifest["run_id"] for e in trace
            ):
                raise ValueError(f"incomplete or mixed trace in {episode}")
            result = classify(
                trace, manifest["target_ms"], manifest["onset"], manifest["scenario"]
            )
            if result != saved:
                raise ValueError(f"saved summary disagrees with trace for {episode}")
        else:
            result = saved
        records.append(
            {
                "episode": episode,
                "scenario": manifest["scenario"],
                "mode": manifest["mode"],
                "seed": manifest["seed"],
                "input_sha256": workload,
                **result,
            }
        )
    return index, records


def dump_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields)
        w.writeheader()
        w.writerows(rows)


def wall_clock(index, root):
    elapsed = []
    for episode in index["planned"]:
        path = root / episode / "trace.jsonl.gz"
        if not path.is_file():
            continue
        try:
            with gzip.open(path, "rt") as f:
                for line in f:
                    elapsed.append(json.loads(line)["wall_ms"])
        except (EOFError, ValueError):
            if (root / "finished.json").is_file():
                raise
    return {
        "n_ticks": len(elapsed),
        "median": statistics.median(elapsed) if elapsed else None,
        "p95": statistics.quantiles(elapsed, n=100, method="inclusive")[94]
        if len(elapsed) > 1
        else next(iter(elapsed), None),
    }


def grouped_tables(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["scenario"], row["mode"]].append(row)
    cells = []
    for (scenario, mode), rs in groups.items():
        counts = Counter(r["outcome"] for r in rs)
        times = [r["ttr"] for r in rs if r["ttr"] is not None]
        q = (
            statistics.quantiles(times, n=4, method="inclusive")
            if len(times) > 1
            else times * 3
        )
        cells.append(
            {
                "scenario": scenario,
                "mode": mode,
                "planned": len(rs),
                **{
                    k: counts[k]
                    for k in (
                        "recovered",
                        "healthy",
                        "timeout",
                        "insufficient",
                        "failed",
                    )
                },
                "ttr_n": len(times),
                "ttr_median": statistics.median(times) if times else None,
                "ttr_q1": q[0] if q else None,
                "ttr_q3": q[2] if q else None,
                "changes": sum(r["changed"] or 0 for r in rs),
                "changes_n": sum(r["changed"] is not None for r in rs),
                "off_target_changes": sum(r["off_target_changes"] or 0 for r in rs),
                "relapses": sum(r.get("relapses", 0) for r in rs),
            }
        )
    return cells


def interval(diffs, rng):
    if not diffs:
        return (None, None, None)
    samples = sorted(
        statistics.mean(rng.choices(diffs, k=len(diffs))) for _ in range(2000)
    )
    return tuple(
        round(v, 5) for v in (statistics.mean(diffs), samples[49], samples[1949])
    )


def contrasts(rows):
    lookup = {(r["scenario"], r["seed"], r["mode"]): r for r in rows}
    rng = random.Random(20261127)
    output = []
    for scenario in sorted({r["scenario"] for r in rows}):
        seeds = sorted({r["seed"] for r in rows if r["scenario"] == scenario})
        for base in ("observe", "local"):
            pairs = [
                (
                    lookup.get((scenario, s, base)),
                    lookup.get((scenario, s, "coordinated")),
                )
                for s in seeds
            ]
            pairs = [(a, b) for a, b in pairs if a and b]
            if not pairs:
                continue
            for name in ("confirmed_recovery", "off_target_changes"):
                if name == "confirmed_recovery":
                    diffs = [
                        int(b["outcome"] == "recovered")
                        - int(a["outcome"] == "recovered")
                        for a, b in pairs
                    ]
                else:
                    diffs = [
                        b[name] - a[name]
                        for a, b in pairs
                        if a[name] is not None and b[name] is not None
                    ]
                mean, lo, hi = interval(diffs, rng)
                output.append(
                    {
                        "scenario": scenario,
                        "contrast": "coordinated-" + base,
                        "metric": name,
                        "planned_pairs": len(pairs),
                        "usable_pairs": len(diffs),
                        "mean_difference": mean,
                        "ci_025": lo,
                        "ci_975": hi,
                    }
                )
    return output


def plot_trace(index_path, out):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    episode = index_path.parent / "both-domains.coordinated.42"
    with gzip.open(episode / "trace.jsonl.gz", "rt") as f:
        events = [json.loads(line) for line in f]
    manifest = json.loads((episode / "manifest.json").read_text())
    summary = json.loads((episode / "summary.json").read_text())
    ticks = [e["tick"] for e in events]
    fig, ax = plt.subplots(figsize=(9, 4.3), layout="constrained")
    for domain, color in (("transport", "#2563a6"), ("edge", "#28745c")):
        ax.plot(
            ticks,
            [(e["observations"].get(domain) or {}).get("latency_ms") for e in events],
            label=domain.title(),
            color=color,
        )
    ax.plot(
        ticks,
        [e["e2e_ms"] for e in events],
        label="Service",
        color="#27272a",
        linewidth=2,
    )
    ax.axhline(
        manifest["target_ms"], color="#a64e2b", ls="--", label="Service objective"
    )
    for e in events:
        if (e.get("receipt") or {}).get("changed"):
            ax.plot(
                e["tick"],
                e["e2e_ms"],
                marker="v",
                color="#723a83",
                label="Applied action"
                if "Applied action" not in ax.get_legend_handles_labels()[1]
                else None,
            )
    if summary["recovery_tick"] is not None:
        ax.axvline(
            summary["recovery_tick"], color="#777", ls=":", label="Confirmed recovery"
        )
    ax.set(
        xlabel="Logical tick", ylabel="Simulated request latency (ms)", ylim=(0, None)
    )
    ax.legend(ncol=3, frameon=False, fontsize=8)
    fig.savefig(out / "dual-fault-trace.png", dpi=160)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pilot-index", type=Path)
    args = parser.parse_args()
    index, rows = load_rows(args.index)
    args.out.mkdir(parents=True, exist_ok=True)
    cells = grouped_tables(rows)
    dump_csv(args.out / "episodes.csv", rows)
    dump_csv(args.out / "outcomes.csv", cells)
    dump_csv(args.out / "paired-contrasts.csv", contrasts(rows))
    totals = Counter(r["outcome"] for r in rows)
    write_json(
        args.out / "report.json",
        {
            "batch_id": index["batch_id"],
            "protocol_sha256": index["protocol_sha256"],
            "source_sha256": index["source_sha256"],
            "planned": len(rows),
            "outcomes": dict(totals),
            "cells": cells,
            "control_step_wall_ms": wall_clock(index, args.index.parent),
        },
    )
    if args.pilot_index:
        plot_trace(args.pilot_index, args.out)
    print(f"Audited {len(rows)} episodes in {len(cells)} cells: {dict(totals)}")


if __name__ == "__main__":
    main()
