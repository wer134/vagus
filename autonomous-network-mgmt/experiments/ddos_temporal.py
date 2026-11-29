"""Offline CICDDoS2019 evaluation on completed flow statistics, grouped by start second."""

import argparse
import hashlib
import json
import math
import sys
import tempfile
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import IsolationForest

from cicddos_loader import (
    PLACEHOLDER_BANDWIDTH,
    PLACEHOLDER_LATENCY,
    PLACEHOLDER_PACKET_LOSS,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai-engine"))
from anomaly_detector import SecurityAnomalyDetector

FEATURES = ["bandwidth", "latency", "packet_loss", "syn_ratio", "unique_src_count", "pkt_rate"]
THRESHOLDS = dict(SecurityAnomalyDetector._THRESHOLDS)
COLUMNS = [
    "Flow ID",
    "Source IP",
    "Timestamp",
    "Flow Duration",
    "Total Fwd Packets",
    "Total Backward Packets",
    "SYN Flag Count",
    "Flow Packets/s",
    "Label",
]


def aggregate(files):
    with (
        tempfile.TemporaryDirectory() as directory,
        duckdb.connect(str(Path(directory) / "flows.db")) as db,
    ):
        db.execute("SET threads=3")
        db.execute("SET memory_limit='1GB'")
        db.execute("SET preserve_insertion_order=false")
        db.execute("""CREATE TABLE raw(capture VARCHAR, flow_id VARCHAR, src VARCHAR, ts TIMESTAMP,
                       dur BIGINT, fwd BIGINT, bwd BIGINT, syn BIGINT, rate DOUBLE, label VARCHAR)""")
        for path in files:
            rows = db.read_csv(str(path), header=True, all_varchar=True, sample_size=20000)
            names = {name.strip(): '"' + name.replace('"', '""') + '"' for name in rows.columns}
            # Strict conversion protects denominators when a distribution changes format.
            projection = ",".join(names[name] for name in COLUMNS)
            rows.create_view("input_csv", replace=True)
            db.execute(
                f"INSERT INTO raw SELECT ?, {projection} FROM input_csv",
                [path.parent.name + "/" + path.name],
            )
        captures = db.execute("""SELECT capture, min(ts)::VARCHAR AS first, max(ts)::VARCHAR AS last,
                             count(*) AS raw_flows FROM raw GROUP BY capture ORDER BY capture""").df()
        bad = db.execute("""SELECT count(*) FROM raw WHERE ts IS NULL OR flow_id IS NULL OR src IS NULL OR
                     trim(label)='' OR label IS NULL OR dur IS NULL OR dur<0 OR fwd IS NULL OR fwd<0 OR
                     bwd IS NULL OR bwd<0 OR syn IS NULL OR syn<0""").fetchone()[0]
        if bad:
            raise ValueError(f"{bad} malformed rows")
        db.execute("""CREATE TABLE identities AS SELECT flow_id, ts, any_value(src) AS src,
                   any_value(dur) AS dur, any_value(fwd+bwd) AS packets, any_value(syn) AS syn,
                   any_value(rate) AS rate, any_value(trim(label)) AS label, count(*) AS copies,
                   min(row(src,dur,fwd,bwd,syn,rate,trim(label))) =
                   max(row(src,dur,fwd,bwd,syn,rate,trim(label))) AS consistent
                   FROM raw GROUP BY flow_id,ts""")
        duplicates, conflicts = (
            db.execute("""SELECT coalesce(sum(copies-1) FILTER (WHERE consistent),0),
                    coalesce(sum(copies) FILTER (WHERE NOT consistent),0) FROM identities""").fetchone()
        )
        db.execute("DROP TABLE raw")
        days = [
            row[0]
            for row in db.execute("SELECT DISTINCT ts::DATE FROM identities ORDER BY 1").fetchall()
        ]
        if len(days) not in (1, 2):
            raise ValueError(f"Expected one or two capture dates, got {days}")
        seconds = [
            row[0]
            for row in db.execute(
                """SELECT DISTINCT date_trunc('second',ts) AS sec FROM
                    identities WHERE consistent AND ts::DATE=? ORDER BY 1""",
                [days[0]],
            ).fetchall()
        ]
        cut = seconds[math.floor(len(seconds) * (0.70 if len(days) == 2 else 0.60))]
        hold = (
            pd.Timestamp(days[1]).to_pydatetime()
            if len(days) == 2
            else seconds[math.floor(len(seconds) * 0.80)]
        )
        if cut >= hold or cut == seconds[0]:
            raise ValueError("Training, tuning and holdout must be nonempty and disjoint")
        db.execute(
            """CREATE TABLE retained AS SELECT *, date_trunc('second',ts) AS sec,
                   CASE WHEN ts < ? THEN 'train' WHEN ts < ? THEN 'tune' ELSE 'holdout' END AS split,
                   CASE WHEN dur=0 THEN packets WHEN isfinite(rate) AND rate>=0 THEN rate
                        ELSE packets*1000000.0/dur END AS flow_rate FROM identities
                   WHERE consistent AND NOT ((ts < ? AND ts + dur * INTERVAL 1 MICROSECOND >= ?) OR
                                             (ts < ? AND ts + dur * INTERVAL 1 MICROSECOND >= ?))""",
            [cut, hold, cut, cut, hold, hold],
        )
        windows = db.execute("""SELECT sec,split,count(*) AS flow_count, count(*) FILTER(WHERE dur=0) AS zero_duration,
                   sum(syn)/greatest(sum(packets),1) AS syn_ratio, count(DISTINCT src) AS unique_src_count,
                   fsum(flow_rate ORDER BY flow_id,ts) AS pkt_rate,
                   list(DISTINCT label ORDER BY label) FILTER (WHERE upper(label)!='BENIGN') AS labels
                   FROM retained GROUP BY sec,split ORDER BY sec""").df()
        windows["labels"] = windows["labels"].map(lambda x: [] if x is pd.NA or x is None else list(x))
        windows["bandwidth"] = PLACEHOLDER_BANDWIDTH
        windows["latency"] = PLACEHOLDER_LATENCY
        windows["packet_loss"] = PLACEHOLDER_PACKET_LOSS
        counts = db.execute(
            "SELECT split,label,count(*) AS flows FROM retained GROUP BY ALL ORDER BY 1,2"
        ).df()
        removed = db.execute(
            "SELECT (SELECT count(*) FROM identities WHERE consistent) - count(*) FROM retained"
        ).fetchone()[0]
        return windows, {
            "capture_dates": list(map(str, days)),
            "captures": captures.to_dict("records"),
            "tune_start": str(cut),
            "holdout_start": str(hold),
            "removed_duplicates": int(duplicates),
            "conflicting_identity_rows_excluded": int(conflicts),
            "malformed_rows": bad,
            "purged_boundary_flows": removed,
            "flows_by_split_and_label": counts.to_dict("records"),
        }


def scores(actual, predicted):
    y = np.array(actual, dtype=bool)
    p = np.array(predicted, dtype=bool)
    tp, fp, fn, tn = [int(x.sum()) for x in [y & p, ~y & p, y & ~p, ~y & ~p]]

    def ratio(a, b):
        return a / b if b else None

    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": ratio(tp, tp + fp),
        "recall": ratio(tp, tp + fn),
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
        "benign_fpr": ratio(fp, fp + tn),
    }


def evaluate(frame):
    train = frame[frame.split == "train"]
    fit = IsolationForest(contamination=0.05, random_state=42, n_jobs=1).fit(train[FEATURES])
    frame["rules"] = (frame[list(THRESHOLDS)] >= pd.Series(THRESHOLDS)).any(axis=1)
    frame["combined"] = frame.rules | (fit.predict(frame[FEATURES]) == -1)
    frame["all_positive"] = True
    frame["positive"] = frame.labels.map(bool)

    # Two CIC releases spell the same family as UDPLag and UDP-lag.
    def family(label):
        return label.casefold().replace("-", "")

    seen = {family(label) for labels in train.labels for label in labels}
    result = {}
    for split, group in frame.groupby("split", sort=False):
        labels = sorted({label for labels in group.labels for label in labels})
        by_label = {}
        for label in labels:
            sub = group[group.labels.map(lambda ls, label=label: label in ls)]
            by_label[label] = {
                "in_training": family(label) in seen,
                "positive_windows": len(sub),
                "detected": {
                    policy: int(sub[policy].sum()) for policy in ["all_positive", "rules", "combined"]
                },
            }
        result[split] = {
            "windows": len(group),
            "first": str(group.sec.min()),
            "last": str(group.sec.max()),
            "flow_count": int(group.flow_count.sum()),
            "zero_duration_flows": int(group.zero_duration.sum()),
            "metrics": {
                policy: scores(group.positive, group[policy])
                for policy in ["all_positive", "rules", "combined"]
            },
            "distribution": {
                f: group[f].quantile([0, 0.5, 0.95, 1]).to_dict()
                for f in ["syn_ratio", "unique_src_count", "pkt_rate", "flow_count"]
            },
            "by_label": by_label,
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", nargs="+", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for p in args.csv:
        with p.open("rb") as f:
            manifest[p.parent.name + "/" + p.name] = hashlib.file_digest(f, "sha256").hexdigest()
    frame, audit = aggregate(args.csv)
    metrics = evaluate(frame)
    frame.assign(labels=frame.labels.map(json.dumps)).to_csv(args.out / "windows.csv", index=False)
    report = {
        "dataset": "CICDDoS2019",
        "raw_sha256": manifest,
        "audit": audit,
        "results": metrics,
        "aggregation": "completed flow statistics by start second; unoccupied seconds omitted",
        "identity": "Flow ID (5-tuple) and exact start timestamp; conflicting measurements excluded",
        "policy": {
            "rule_thresholds": THRESHOLDS,
            "if_contamination": 0.05,
            "seed": 42,
            "training": "all training windows, without labels or rescaling; frozen for tuning and holdout",
        },
        "flash_crowd": {"independent_benign_capture_count": 0, "fpr": None},
        "software": {
            "duckdb": duckdb.__version__,
            "scikit-learn": sklearn.__version__,
            "numpy": np.__version__,
        },
    }
    (args.out / "temporal.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(json.dumps(metrics["holdout"], indent=2))


if __name__ == "__main__":
    main()
