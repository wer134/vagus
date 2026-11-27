"""Score independent CICIDS2017 Monday high-demand seconds with the frozen 2019 experiment."""

import argparse
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from cicddos_loader import (
    PLACEHOLDER_BANDWIDTH,
    PLACEHOLDER_LATENCY,
    PLACEHOLDER_PACKET_LOSS,
)
from ddos_temporal import evaluate

FIELDS = {
    "Timestamp": "start",
    "Flow ID": "flow_id",
    "Src IP": "source",
    "Flow Duration": "duration_us",
    "Total Fwd Packet": "fwd",
    "Total Bwd packets": "bwd",
    "SYN Flag Count": "syn",
    "Flow Packets/s": "rate",
    "Label": "label",
}
POLICIES = ["all_positive", "rules", "combined"]


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def monday_windows(file):
    raw = pd.read_csv(file, usecols=list(FIELDS), float_precision="round_trip").rename(columns=FIELDS)
    raw["start"] = pd.to_datetime(raw.start, format="ISO8601", errors="raise")
    if set(raw.label.drop_duplicates()) != {"BENIGN"}:
        raise ValueError("Monday member contains missing or nonbenign labels")
    if set(raw.start.dt.strftime("%Y-%m-%d")) != {"2017-07-03"}:
        raise ValueError("Monday data must lie within the documented capture day")
    subsecond = int((raw.start.dt.microsecond > 0).sum())
    if not subsecond:
        raise ValueError("Regenerated timestamp precision cannot be verified")
    if (
        raw.drop(columns=["rate"]).isna().any().any()
        or (raw[["duration_us", "fwd", "bwd", "syn"]] < 0).any().any()
    ):
        raise ValueError("Missing identifiers or invalid statistics in the Monday member")

    identities = ["flow_id", "start"]
    unique = raw.drop_duplicates()
    conflict_keys = unique.loc[unique.duplicated(identities, keep=False), identities].drop_duplicates()
    marked = raw.merge(conflict_keys.assign(conflict=True), how="left", on=identities)
    conflicting = int(marked.conflict.notna().sum())
    retained = marked.loc[marked.conflict.isna()].drop_duplicates(identities).copy()
    retained["packets"] = retained.fwd + retained.bwd
    zero = retained.duration_us == 0
    recompute = ~zero & (~np.isfinite(retained.rate) | (retained.rate < 0))
    retained.loc[zero, "rate"] = retained.loc[zero, "packets"]
    retained.loc[recompute, "rate"] = (
        retained.loc[recompute, "packets"] * 1e6 / retained.loc[recompute, "duration_us"]
    )
    grouped = retained.groupby(retained.start.dt.floor("s"), sort=True)
    data = (
        grouped.agg(
            flow_count=("source", "size"),
            unique_src_count=("source", "nunique"),
            packets=("packets", "sum"),
            syn=("syn", "sum"),
            pkt_rate=("rate", math.fsum),
        )
        .rename_axis("sec")
        .reset_index()
    )
    data["syn_ratio"] = data.syn / data.packets.clip(lower=1)
    data["bandwidth"] = PLACEHOLDER_BANDWIDTH
    data["latency"] = PLACEHOLDER_LATENCY
    data["packet_loss"] = PLACEHOLDER_PACKET_LOSS
    data["zero_duration"] = grouped.duration_us.agg(lambda v: (v == 0).sum()).to_numpy()
    data["labels"] = [[] for _ in range(len(data))]
    data["split"] = "independent_monday"
    audit = {
        "rows": len(raw),
        "exact_duplicates_removed": len(raw) - conflicting - len(retained),
        "conflicting_rows_excluded": conflicting,
        "retained": len(retained),
        "subsecond_timestamps": subsecond,
        "distinct_sources": raw.source.nunique(),
        "zero_duration_rows": int(zero.sum()),
        "rate_recomputed_rows": int(recompute.sum()),
        "first": str(raw.start.min()),
        "last": str(raw.start.max()),
        "source_labels": raw.label.value_counts().to_dict(),
    }
    return data, audit


def select_seconds(windows, training_positive_counts):
    occupied = windows.set_index("sec").sort_index().copy()
    counts = occupied.flow_count
    full = counts.asfreq("s", fill_value=0)
    low, high = training_positive_counts.quantile([0.10, 0.90])
    p95 = counts.quantile(0.95)
    occupied["prior_median"] = full.shift(1).rolling(60, min_periods=60).median().reindex(counts.index)
    occupied["in_training_band"] = counts.between(low, high)
    occupied["high_demand"] = (counts >= p95) & counts.gt(0) & (counts >= 2 * occupied.prior_median)
    occupied["matched"] = occupied.high_demand & occupied.in_training_band
    return occupied, {
        "occupied_monday_p95": p95,
        "training_q10_q90": [low, high],
        "wall_seconds": len(full),
        "zero_flow_wall_seconds": int((full == 0).sum()),
    }


def describe(group):
    return {
        "seconds": len(group),
        "flow_count_range": (
            [int(group.flow_count.min()), int(group.flow_count.max())] if len(group) else None
        ),
        "false_positives": {k: int(group[k].sum()) for k in POLICIES},
        "fpr": {k: float(group[k].mean()) if len(group) else None for k in POLICIES},
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--monday", required=True, type=Path)
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--frozen", required=True, type=Path, help="Existing ddos evidence directory")
    p.add_argument("--protocol", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    protocol = json.loads(args.protocol.read_text())
    original_module = Path(__file__).with_name("ddos_temporal.py")
    paths = {
        x.name: x for x in [args.frozen / "windows.csv", args.frozen / "temporal.json", original_module]
    }
    for name, expected in protocol["input_sha256"].items():
        if digest(paths[Path(name).name]) != expected:
            raise ValueError(f"Frozen input changed: {name}")
    source = json.loads(args.source.read_text())
    if digest(args.monday) != source["member_sha256"]:
        raise ValueError("External flow member checksum mismatch")
    windows, audit = monday_windows(args.monday)
    frozen = pd.read_csv(paths["windows.csv"], float_precision="round_trip", parse_dates=["sec"])
    frozen["labels"] = frozen.labels.map(json.loads)
    train = frozen[frozen.split == "train"]
    selected, thresholds = select_seconds(windows, train.loc[train.positive, "flow_count"])
    joined = pd.concat([frozen, selected.reset_index()], ignore_index=True)
    # This calls the original fit and predict function with only the original November training rows.
    evaluate(joined)
    old_predictions = joined.iloc[: len(frozen)]
    for k in POLICIES:
        if not np.array_equal(old_predictions[k], frozen[k]):
            raise RuntimeError("Reconstructed model disagrees with frozen 2019 predictions")
    independent = joined.loc[joined.split == "independent_monday"].copy()
    for key in ["matched", "high_demand", "in_training_band"]:
        independent[key] = independent[key].astype(bool)
    report = {
        "protocol_sha256": digest(args.protocol),
        "source": source,
        "audit": audit,
        "cutoffs": thresholds,
        "confirmed_2019_prediction_rows": len(frozen),
        "training_positive_count": int(train.positive.sum()),
        "training_positive_flow_count_range": [
            int(train.loc[train.positive, "flow_count"].min()),
            int(train.loc[train.positive, "flow_count"].max()),
        ],
        "all_occupied": describe(independent),
        "in_training_band": describe(independent[independent.in_training_band]),
        "high_demand": describe(independent[independent.high_demand]),
        "matched": describe(independent[independent.matched]),
        "genuine_flash_crowd_causes_observed": 0,
        "independent_days": 1,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    independent.drop(columns=["labels"]).to_csv(args.out / "external-windows.csv", index=False)
    (args.out / "benign-control.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
