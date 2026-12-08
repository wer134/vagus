"""Fit the registered defensive DDoS refinement using development windows only."""

import argparse
import hashlib
import json
import os
import tempfile
import time
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score, log_loss
from threadpoolctl import threadpool_limits

CODE = Path(__file__).resolve()
PROTOCOL = CODE.parent / "results/paper/ddos-refinement-v2/protocol.json"
EXPECTED = "a33bc6b8a78782a2bfbface676c406386797eeb661d9e8a878e9f62446d9c242"
OUTPUTS = (
    "training-log.jsonl",
    "training-summary.json",
    "detector.joblib",
    "model-lock.json",
)


def utc():
    return datetime.now(UTC).isoformat()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def hashes(paths):
    return {p.name: digest(p) for p in paths}


def emit(path, obj):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(obj, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def read_dev(path, cfg):
    data = pd.read_csv(path, float_precision="round_trip")
    if data.isna().any(axis=None) or not np.isfinite(data[cfg["features"]]).all(
        axis=None
    ):
        raise ValueError("Missing or nonfinite development data")
    if (
        not data.split.isin(["train", "tune"]).all()
        or not data.cohort.isin(["nov", "friday", "monday", "tuesday", "ldap"]).all()
    ):
        raise ValueError("Unexpected development source or split")
    if data.duplicated(["cohort", "sec"]).any():
        raise ValueError("Duplicate window")
    for key in ("positive", "eligible", "matched"):
        if not pd.api.types.is_bool_dtype(data[key]):
            raise ValueError(f"Expected boolean {key}")
    if (data.cohort.isin(["tuesday", "ldap"]) & data.split.eq("train")).any() or (
        data.positive & data.eligible & data.cohort.isin(["monday", "tuesday"])
    ).any():
        raise ValueError("Invalid development cohort assignment")
    return data.loc[data.eligible].sort_values(["cohort", "sec"]).reset_index(drop=True)


def layout_rows(data, layout):
    train = data[data.split.eq("train")]
    return train[
        train.cohort.isin(["nov", "monday"])
        | (
            train.cohort.eq("friday")
            & (
                (layout in ("mixed_rows", "mixed_balanced"))
                | ((layout == "plus_normal") & ~train.positive)
            )
        )
    ]


def weights(rows, balance_positive=True):
    weight = np.zeros(len(rows))
    for label in (False, True):
        mask = rows.positive.to_numpy() == label
        sources = rows.cohort.to_numpy()
        cohorts = np.unique(sources[mask])
        if len(cohorts) == 0:
            raise ValueError("Missing class")
        for cohort in cohorts:
            group = mask & (sources == cohort)
            denom = (
                group.sum() * len(cohorts)
                if balance_positive or not label
                else mask.sum()
            )
            weight[group] = len(rows) / (2 * denom)
    return weight


def tuning(data, cfg):
    val = data[data.split.eq("tune")]
    val = val[
        (val.positive & val.cohort.isin(cfg["tune_positives"]))
        | (
            ~val.positive
            & (
                val.cohort.isin(["nov", "friday"])
                | (val.cohort.isin(["monday", "tuesday"]) & val.matched)
            )
        )
    ]
    groups = {}
    for label, key in [(True, "tune_positives"), (False, "tune_negatives")]:
        for cohort in cfg[key]:
            mask = (val.positive.eq(label) & val.cohort.eq(cohort)).to_numpy()
            if mask.sum() < 30:
                raise ValueError(f"Sparse tuning group {cohort} label {label}")
            groups[cohort + ("_positive" if label else "_negative")] = mask
    return val, groups


def operating_point(score, groups):
    candidates = np.append(np.unique(score), np.nextafter(max(score), np.inf))
    counts = {
        k: m.sum() - np.searchsorted(np.sort(score[m]), candidates)
        for k, m in groups.items()
    }
    recalls = np.array(
        [n / groups[k].sum() for k, n in counts.items() if k.endswith("_positive")]
    )
    normal = [k for k in groups if k.endswith("_negative")]
    allowed = np.logical_and.reduce([counts[k] * 20 <= groups[k].sum() for k in normal])
    worst = np.max([counts[k] / groups[k].sum() for k in normal], axis=0)
    minimum, macro = recalls.min(axis=0), recalls.mean(axis=0)
    idx = np.flatnonzero(allowed)
    # All counts are monotone with decreasing threshold. Maximal feasible
    # recalls attain the joint optimum. Equality of each positive count
    # represents an exact macro-recall tie, without floating-point tie noise.
    best = idx[0]
    for k, n in counts.items():
        if k.endswith("_positive"):
            idx = idx[n[idx] == n[best]]
    chosen = idx[-1]  # Highest threshold also minimizes the worst FPR.
    details = {}
    for k, mask in groups.items():
        n, hit = int(mask.sum()), int(counts[k][chosen])
        pos = k.endswith("_positive")
        details[k] = {
            "n": n,
            "tp": hit if pos else 0,
            "fn": n - hit if pos else 0,
            "fp": 0 if pos else hit,
            "tn": 0 if pos else n - hit,
            "recall": hit / n if pos else None,
            "fpr": None if pos else hit / n,
        }
    return {
        "threshold": float(candidates[chosen]),
        "min_recall": float(minimum[chosen]),
        "macro_recall": float(macro[chosen]),
        "worst_fpr": float(worst[chosen]),
        "groups": details,
    }


def select(records, cfg):
    def ratios(row):
        pos = [
            Fraction(g["tp"], g["n"])
            for k, g in row["groups"].items()
            if k.endswith("_positive")
        ]
        neg = [
            Fraction(g["fp"], g["n"])
            for k, g in row["groups"].items()
            if k.endswith("_negative")
        ]
        return min(pos), sum(pos) / len(pos), max(neg)

    ranked = [(row, *ratios(row)) for row in records]
    best = max(r[1] for r in ranked)
    floor = best - Fraction(1, 100)
    if best >= Fraction(3, 4):
        floor = max(floor, Fraction(3, 4))
    return min(
        (r for r in ranked if r[1] >= floor),
        key=lambda r: (
            r[0]["stage"],
            r[0]["shape"] != "compact",
            r[3],
            -r[2],
            -r[1],
            cfg["training_layouts"].index(r[0]["layout"]),
        ),
    )[0]


def metrics(rows, scores, weight):
    return {
        "n": len(rows),
        "balanced_log_loss": float(
            log_loss(rows.positive, scores, sample_weight=weight)
        ),
        "pooled_ap": float(average_precision_score(rows.positive, scores)),
    }


def estimator(cfg, shape, stage, seed, warm):
    return HistGradientBoostingClassifier(
        max_iter=stage,
        random_state=seed,
        warm_start=warm,
        early_stopping=False,
        loss="log_loss",
        learning_rate=cfg["learning_rate"],
        **cfg["shapes"][shape],
    )


def config(row):
    return {k: row[k] for k in ("layout", "shape", "stage", "threshold")}


def study(data, cfg, log, temp):
    val, groups = tuning(data, cfg)
    features = cfg["features"]
    xv, wv = val[features], weights(val)
    records = []
    fit_groups = {}
    start = time.monotonic()
    for layout in cfg["training_layouts"]:
        train = layout_rows(data, layout)
        xt, wt, wm = (
            train[features],
            weights(train, layout == "mixed_balanced"),
            weights(train),
        )
        grouped = train.assign(fit_weight=wt).groupby(["cohort", "positive"])
        fit_groups[layout] = {
            cohort + ("_positive" if positive else "_negative"): {
                "n": len(group),
                "weight": float(group.fit_weight.sum()),
            }
            for (cohort, positive), group in grouped
        }
        for shape in cfg["shapes"]:
            model = estimator(cfg, shape, 1, cfg["seed"], True)
            for stage in cfg["stages"]:
                tick = time.monotonic()
                model.set_params(max_iter=stage).fit(
                    xt, train.positive, sample_weight=wt
                )
                if model.n_iter_ != stage:
                    raise RuntimeError("Unexpected fitted stage")
                st, sv = model.predict_proba(xt)[:, 1], model.predict_proba(xv)[:, 1]
                row = dict(
                    layout=layout,
                    shape=shape,
                    stage=stage,
                    train=metrics(train, st, wm),
                    tune=metrics(val, sv, wv),
                    **operating_point(sv, groups),
                )
                joblib.dump(model, temp / f"{layout}-{shape}-{stage}")
                now = time.monotonic()
                row.update(
                    utc=utc(), step_seconds=now - tick, elapsed_seconds=now - start
                )
                log.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                log.flush()
                records.append(row)
    winner = select(records, cfg)

    def snapshot(row):
        return {
            **config(row),
            "model": joblib.load(temp / "{layout}-{shape}-{stage}".format(**row)),
        }

    controls = {
        r["layout"]: r
        for r in records
        if r["shape"] == "reference" and r["stage"] == 100
    }
    bundle = {
        "features": features,
        "winner": snapshot(winner),
        "controls": {k: snapshot(r) for k, r in controls.items()},
    }
    train = layout_rows(data, winner["layout"])
    wt = weights(train, winner["layout"] == "mixed_balanced")
    ref = bundle["winner"]["model"].predict_proba(data[features])[:, 1]
    sensitivity = {}
    for seed in [cfg["seed"], *cfg["sensitivity_seeds"]]:
        model = estimator(cfg, winner["shape"], winner["stage"], seed, False)
        model.fit(train[features], train.positive, sample_weight=wt)
        pred = model.predict_proba(data[features])[:, 1]
        result = dict(
            seed=seed,
            n=len(data),
            max_abs_probability_difference=float(np.abs(ref - pred).max()),
            probabilities_equal=bool(np.array_equal(ref, pred)),
            decision_disagreements=int(
                np.count_nonzero(
                    (pred >= winner["threshold"]) != (ref >= winner["threshold"])
                )
            ),
            **operating_point(model.predict_proba(xv)[:, 1], groups),
        )
        if seed == cfg["seed"]:
            refit = result
        else:
            sensitivity[str(seed)] = result
    summary = {
        "winner": winner,
        "controls": controls,
        "checkpoints": records,
        "fit_groups": fit_groups,
        "refit": refit,
        "sensitivity": sensitivity,
        "metric_scope": "Train = layout fit rows; tune = seven registered groups. AP pools included rows; loss balances classes and sources. Refit agreement uses all eligible development rows at the winner threshold.",
    }
    return summary, bundle


def run(directory):
    outputs = [directory / name for name in OUTPUTS]
    if any(os.path.lexists(p) for p in outputs):
        raise FileExistsError("Training output already exists")
    csv, audit = [
        directory / name
        for name in ("development-windows.csv", "development-audit.json")
    ]
    protocol = directory / "protocol.json"
    inputs = [csv, audit, CODE, protocol]
    before = hashes(inputs)
    if before[PROTOCOL.name] != EXPECTED:
        raise ValueError("Unexpected protocol")
    cfg = json.loads(protocol.read_text())
    metadata = json.loads(audit.read_text())
    if (
        before[csv.name]
        != "09c55b3e6502ff41e15c46be391c65d391b4db596a2fafe2101656eb34c9e9e6"
        or metadata["development_sha256"] != before[csv.name]
        or metadata["windows_sha256"] != before[csv.name]
        or metadata["protocol_sha256"] != EXPECTED
        or metadata["historical_sha256"] != cfg["historical_sha256"]
        or metadata["friday_raw_sha256"] != cfg["friday_raw_sha256"]
    ):
        raise ValueError("Development audit hash mismatch")
    data = read_dev(csv, cfg)
    with (
        outputs[0].open("x", encoding="utf-8") as log,
        tempfile.TemporaryDirectory() as tmp,
        threadpool_limits(limits=1),
    ):
        summary, bundle = study(data, cfg, log, Path(tmp))
    if hashes(inputs) != before:
        raise ValueError("Training inputs changed")
    emit(outputs[1], summary)
    with outputs[2].open("xb") as out:
        joblib.dump(bundle, out)
    emit(
        outputs[3],
        {
            "utc": utc(),
            "winner": config(summary["winner"]),
            "sha256": before | hashes(outputs[:3]),
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    run(parser.parse_args().run_dir)
