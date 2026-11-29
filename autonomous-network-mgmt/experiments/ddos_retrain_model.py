"""Fit preregistered offline closure-window detectors and apply frozen thresholds."""

import argparse
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier, IsolationForest
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

ARMS = ("volume", "forest", "logistic", "boost", "combined")
FEATURES = [
    "n_flows",
    "n_sources",
    "n_destinations",
    "closed_packets",
    "syn_fraction",
    "mean_packets",
    "median_duration_ms",
    "short_fraction",
]
LEGACY = [
    "bandwidth",
    "latency",
    "packet_loss",
    "syn_ratio",
    "unique_src_count",
    "pkt_rate",
]
RULES = {"syn_ratio": 0.30, "unique_src_count": 500.0, "pkt_rate": 10000.0}


def digest(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def flag(series):
    if not series.isin(
        [0, 1, True, False, "True", "False", "true", "false", "0", "1"]
    ).all():
        raise ValueError(f"Invalid Boolean in {series.name}")
    return series.isin([1, True, "True", "true", "1"])


def legacy_decisions(model, x):
    rules = (x[list(RULES)] >= pd.Series(RULES)).any(axis=1)
    forest = model.predict(x[LEGACY]) == -1
    return pd.DataFrame(
        {
            "legacy_rules": rules,
            "legacy_forest": forest,
            "legacy_combined": rules | forest,
        },
        index=x.index,
    )


def fit_legacy(path):
    # SQL filters the archive before its records enter the fitting/evaluation process.
    import duckdb

    with duckdb.connect() as db:
        rows = db.execute(
            """
            SELECT bandwidth,latency,packet_loss,syn_ratio,unique_src_count,pkt_rate,
                   rules,combined,split FROM read_csv_auto(?)
            WHERE split IN ('train','tune') ORDER BY sec
        """,
            [str(path)],
        ).df()
    model = IsolationForest(
        n_estimators=100, contamination=0.05, random_state=42, n_jobs=1
    )
    model.fit(rows.loc[rows.split == "train", LEGACY])
    pred = legacy_decisions(model, rows)
    for key in ("rules", "combined"):
        if not np.array_equal(pred["legacy_" + key], flag(rows[key])):
            raise ValueError(f"Legacy {key} disagrees with archive")
    return model, rows.split.value_counts().to_dict()


def candidate_scores(bundle, frame):
    x = frame[FEATURES]
    if not np.isfinite(x.to_numpy(dtype=float)).all():
        raise ValueError("Nonfinite model features")
    boost = bundle["boost"].predict_proba(x)[:, 1]
    return pd.DataFrame(
        {
            "volume": np.log1p(x.closed_packets),
            "forest": -bundle["forest"].score_samples(x),
            "logistic": bundle["logistic"].predict_proba(x)[:, 1],
            "boost": boost,
            "combined": np.maximum(boost, x.closed_packets > bundle["packet_cut"]),
        },
        index=frame.index,
    )


def score_frame(bundle, frame):
    """Return one row of Boolean decisions per input row with its original index."""
    if bundle["features"] != FEATURES:
        raise ValueError("Incompatible detector feature manifest")
    with threadpool_limits(limits=1):
        scores = candidate_scores(bundle, frame)
        x = pd.DataFrame(
            {
                "bandwidth": 500.0,
                "latency": 10.0,
                "packet_loss": 0.001,
                "syn_ratio": frame.syn_fraction,
                "unique_src_count": frame.n_sources,
                "pkt_rate": frame.legacy_rate_sum,
            },
            index=frame.index,
        )
        if not np.isfinite(x.to_numpy(dtype=float)).all():
            raise ValueError("Nonfinite legacy features")
        return pd.concat(
            [
                scores >= pd.Series(bundle["thresholds"]),
                legacy_decisions(bundle["legacy"], x),
            ],
            axis=1,
        )


def tune(values, groups):
    # Sorted score bins support all distinct thresholds, including tied observations.
    cut = np.unique(values)
    cut = np.append(cut, np.nextafter(cut[-1], np.inf))
    totals = [int(mask.sum()) for mask in groups]
    if min(totals) == 0:
        raise ValueError("Missing tune group")
    tp, fp_n, fp_m = [
        n - np.searchsorted(np.sort(values[mask]), cut)
        for mask, n in zip(groups, totals)
    ]
    pos, nov, mon = totals
    feasible = np.flatnonzero((20 * fp_n <= nov) & (20 * fp_m <= mon))
    worst = np.maximum(fp_n * mon, fp_m * nov)
    i = max(feasible, key=lambda j: (tp[j], -worst[j], cut[j]))
    return {
        "threshold": float(cut[i]),
        "nov_positive": pos,
        "nov_normal": nov,
        "monday_matched": mon,
        "nov_tp": int(tp[i]),
        "nov_fp": int(fp_n[i]),
        "monday_fp": int(fp_m[i]),
        "nov_recall": float(tp[i] / pos),
        "worst_fpr": float(worst[i] / (mon * nov)),
    }


def training_weights(rows):
    masks = (
        rows.positive,
        (rows.cohort == "nov") & ~rows.positive,
        rows.cohort == "monday",
    )
    weights = np.zeros(len(rows))
    for mask, share in zip(masks, (0.5, 0.25, 0.25)):
        if not mask.any():
            raise ValueError("Missing training group")
        weights[mask] = share * len(rows) / mask.sum()
    return weights


def fit(args):
    protocol_hash = digest(args.protocol)
    if protocol_hash != args.protocol.with_suffix(".sha256").read_text().split()[0]:
        raise ValueError("Protocol digest mismatch")
    protocol = json.loads(args.protocol.read_text())
    if protocol["features"] != FEATURES or protocol["version"] != "ddos-retraining-v1":
        raise ValueError("Unexpected protocol")
    if (args.output / "model-lock.json").exists():
        raise FileExistsError("Model already locked")
    frame = pd.read_csv(args.development, float_precision="round_trip")
    if (
        not frame.cohort.isin(["nov", "monday"]).all()
        or not frame.split.isin(["train", "tune"]).all()
    ):
        raise ValueError("Development accepts only nov/monday train/tune")
    for col in ["positive", "eligible", "matched"]:
        frame[col] = flag(frame[col])
    if (
        frame.duplicated(["cohort", "sec"]).any()
        or (frame.positive & (frame.cohort == "monday")).any()
    ):
        raise ValueError("Invalid development windows")
    frame = frame[frame.eligible]
    train = frame[frame.split == "train"]
    val = frame[(frame.split == "tune") & ((frame.cohort == "nov") | frame.matched)]
    x = train[FEATURES]
    normal = x[~train.positive]
    weights = training_weights(train)
    with threadpool_limits(limits=1):
        legacy, verified = fit_legacy(args.historical)
        logistic = make_pipeline(
            StandardScaler(), LogisticRegression(C=1, max_iter=2000, random_state=42)
        )
        logistic.fit(x, train.positive, logisticregression__sample_weight=weights)
        boost = HistGradientBoostingClassifier(
            max_iter=100,
            max_leaf_nodes=15,
            learning_rate=0.08,
            min_samples_leaf=35,
            l2_regularization=1,
            early_stopping=False,
            random_state=42,
        )
        bundle = {
            "features": FEATURES.copy(),
            "logistic": logistic,
            "boost": boost.fit(x, train.positive, sample_weight=weights),
            "forest": IsolationForest(
                n_estimators=100, contamination="auto", random_state=42, n_jobs=1
            ).fit(normal),
            "legacy": legacy,
            "packet_cut": float(
                normal.closed_packets.quantile(0.999, interpolation="higher")
            ),
        }
        scores = candidate_scores(bundle, val)
    groups = (
        val.positive,
        (val.cohort == "nov") & ~val.positive,
        val.cohort == "monday",
    )
    results = {arm: tune(scores[arm].to_numpy(), groups) for arm in ARMS}
    winner = max(
        ARMS, key=lambda arm: (results[arm]["nov_tp"], -results[arm]["worst_fpr"])
    )
    bundle["thresholds"] = {arm: result["threshold"] for arm, result in results.items()}
    bundle["winner"] = winner
    args.output.mkdir(parents=True, exist_ok=True)
    model = args.output / "detector.joblib"
    report = args.output / "development-fit.json"
    joblib.dump(bundle, model, compress=3)
    reloaded = score_frame(joblib.load(model), val)
    for arm in ARMS:
        expected = scores[arm] >= bundle["thresholds"][arm]
        if not reloaded[arm].equals(expected):
            raise ValueError(f"Reloaded {arm} tune decisions differ from fitting run")
    report.write_text(
        json.dumps(
            {
                "winner": winner,
                "candidates": results,
                "verified_historical": verified,
                "train_groups": train.groupby(["cohort", "positive"])
                .size()
                .reset_index(name="n")
                .to_dict("records"),
                "packet_cut": bundle["packet_cut"],
                "sklearn": sklearn.__version__,
            },
            indent=2,
        )
        + "\n"
    )
    lock = {
        "locked_utc": datetime.now(UTC).isoformat(),
        "winner": winner,
        "thresholds": bundle["thresholds"],
        "model_sha256": digest(model),
        "development_fit_sha256": digest(report),
        "development_sha256": digest(args.development),
        "historical_sha256": digest(args.historical),
        "protocol_sha256": protocol_hash,
        "model_source_sha256": digest(__file__),
        "windows_source_sha256": digest(args.windows_source),
    }
    tmp = args.output / ".model-lock.tmp"
    tmp.write_text(json.dumps(lock, indent=2) + "\n")
    os.replace(tmp, args.output / "model-lock.json")
    print(json.dumps(lock, indent=2))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    training = sub.add_parser("fit")
    for name in ("development", "historical", "protocol", "windows-source", "output"):
        training.add_argument("--" + name, type=Path, required=True)
    predict = sub.add_parser("predict")
    for name in ("model", "windows", "output"):
        predict.add_argument("--" + name, type=Path, required=True)
    args = cli.parse_args()
    if args.command == "fit":
        fit(args)
    else:
        frame = pd.read_csv(args.windows, float_precision="round_trip")
        predictions = score_frame(joblib.load(args.model), frame)
        pd.concat([frame[["cohort", "sec"]], predictions], axis=1).to_csv(
            args.output, index=False
        )


if __name__ == "__main__":
    main()
