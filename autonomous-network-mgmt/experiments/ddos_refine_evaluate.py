"""Compare frozen offline detector configurations on reserved completed-flow captures."""

import argparse
import json
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

import joblib
import numpy as np
import pandas as pd
from threadpoolctl import threadpool_limits

from ddos_retrain_evaluate import confusion, digest


def validate_windows(frame, dates):
    if set(frame.cohort) != set(dates) or frame.duplicated(["cohort", "sec"]).any():
        raise ValueError(
            "Expected one row per occupied second in each reserved capture"
        )
    sec = pd.to_datetime(frame.sec, errors="raise")
    if not (
        sec.eq(sec.dt.floor("s"))
        & sec.dt.strftime("%Y-%m-%d").eq(frame.cohort.map(dates))
    ).all():
        raise ValueError("Unexpected observation time")
    for column in ("positive", "benign", "matched"):
        if frame[column].isna().any() or not pd.api.types.is_bool_dtype(frame[column]):
            raise ValueError(f"Invalid observation mask {column}")
    if ((frame.positive & frame.benign) | (frame.matched & ~frame.benign)).any():
        raise ValueError("Overlapping or inconsistent eligibility masks")
    if frame.loc[frame.cohort.eq("thursday"), "positive"].any():
        raise ValueError("Thursday has no registered positive endpoint")


def measure(group, arm, mask):
    n = int(mask.sum())
    alarms = int(group.loc[mask, arm].sum())
    return {"alarms": alarms, "seconds": n, "rate": alarms / n if n else None}


def outcomes(frame, arm, limits):
    by_day = {}
    for cohort, day in frame.groupby("cohort"):
        by_day[cohort] = {
            "positive": measure(day, arm, day.positive),
            "benign": measure(day, arm, day.benign),
            "matched_benign": measure(day, arm, day.matched),
            "confusion": confusion(day.loc[day.positive | day.benign], arm),
        }
    primary = {}
    for endpoint, day, mask, bound in (
        ("feb20_http_recall", "feb20", "positive", "min"),
        ("feb21_hoic_recall", "feb21", "positive", "min"),
        ("thursday_high_fpr", "thursday", "matched_benign", "max"),
    ):
        metric = by_day[day][mask]
        target = limits[f"{endpoint}_{bound}"]
        verdict = "insufficient"
        if metric["seconds"] >= limits["min_seconds_each"]:
            value, limit = (
                Fraction(metric["alarms"], metric["seconds"]),
                Fraction(str(target)),
            )
            passed = value >= limit if bound == "min" else value <= limit
            verdict = "pass" if passed else "fail"
        primary[endpoint] = {**metric, "target": target, "status": verdict}
    states = {item["status"] for item in primary.values()}
    verdict = (
        "fail"
        if "fail" in states
        else "insufficient"
        if "insufficient" in states
        else "pass"
    )
    return {"primary": primary, "overall": verdict, "by_day": by_day}


def checked(path, expected):
    actual = digest(path)
    if actual != expected:
        raise ValueError(f"Evidence hash mismatch for {path.name}")
    return actual


def evaluate(run, old, data):
    seal = json.loads((run / "before-blind.json").read_text())
    for path, key in (
        (run / "model-lock.json", "model_lock"),
        (run / "protocol.json", "protocol"),
        (Path(__file__), "evaluator"),
        (Path(__file__).with_name("ddos_refine_external.py"), "extractor"),
        (data / "sources.json", "source_manifest"),
    ):
        checked(path, seal["sha256"][key])
    cfg = json.loads((run / "protocol.json").read_text())
    lock = json.loads((run / "model-lock.json").read_text())
    for name in (
        "protocol.json",
        "detector.joblib",
        "development-windows.csv",
        "development-audit.json",
        "training-log.jsonl",
        "training-summary.json",
    ):
        checked(run / name, lock["sha256"][name])
    checked(
        Path(__file__).with_name("ddos_refine_train.py"),
        lock["sha256"]["ddos_refine_train.py"],
    )
    checked(old / "detector.joblib", cfg["historical_sha256"]["detector.joblib"])
    checked(old / "model-lock.json", cfg["historical_sha256"]["model-lock.json"])
    audit = json.loads((run / "blind-audit.json").read_text())
    if audit["model_lock_sha256"] != seal["sha256"]["model_lock"]:
        raise ValueError("External windows refer to a different model lock")
    checked(run / "blind-windows.csv", audit["windows_sha256"])
    checked(data / "sources.json", audit["source_manifest_sha256"])
    sources = json.loads((data / "sources.json").read_text())["cohorts"]
    for cohort, spec in cfg["blind"].items():
        if sources[cohort]["sha256"] != audit["raw_sha256"][cohort]:
            raise ValueError(f"Unregistered raw source in {cohort}")
        checked(data / spec["file"], audit["raw_sha256"][cohort])
    frame = pd.read_csv(
        run / "blind-windows.csv", parse_dates=["sec"], float_precision="round_trip"
    )
    validate_windows(frame, {k: spec["date"] for k, spec in cfg["blind"].items()})
    features = frame[cfg["features"]]
    if not np.isfinite(features.to_numpy()).all():
        raise ValueError("Invalid external features")
    archived = joblib.load(old / "detector.joblib")
    bundle = joblib.load(run / "detector.joblib")
    if bundle["features"] != cfg["features"] or archived["winner"] != "boost":
        raise ValueError("Unregistered feature schema or archived model")
    if {k: bundle["winner"][k] for k in lock["winner"]} != lock["winner"]:
        raise ValueError("Serialized winner metadata differs from model lock")
    arms = {
        "v1": {
            "model": archived["boost"],
            "threshold": archived["thresholds"]["boost"],
        },
        "refined": bundle["winner"],
        **bundle["controls"],
    }
    if set(arms) != set(cfg["comparators"]):
        raise ValueError("Unexpected comparison arms")
    decisions = frame[["sec", "cohort", "positive", "benign", "matched"]].copy()
    results = {}
    with threadpool_limits(1):
        for name in cfg["comparators"]:
            model = arms[name]["model"]
            if list(model.feature_names_in_) != cfg["features"] or list(
                model.classes_
            ) != [0, 1]:
                raise ValueError(
                    f"Unregistered feature order or class mapping in {name}"
                )
            prob = model.predict_proba(features)[:, 1]
            if not np.isfinite(prob).all():
                raise ValueError(f"Nonfinite probabilities in {name}")
            decisions[name + "_probability"] = prob
            decisions[name] = prob >= arms[name]["threshold"]
            results[name] = outcomes(decisions, name, cfg["primary"])
    paired = {}
    for name, mask in (
        ("feb20", frame.cohort.eq("feb20") & frame.positive),
        ("feb21", frame.cohort.eq("feb21") & frame.positive),
        ("thursday", frame.cohort.eq("thursday") & frame.matched),
    ):
        subset = decisions.loc[mask]
        paired[name] = {
            "both_alert": int((subset.v1 & subset.refined).sum()),
            "v1_only": int((subset.v1 & ~subset.refined).sum()),
            "refined_only": int((~subset.v1 & subset.refined).sum()),
            "neither": int((~subset.v1 & ~subset.refined).sum()),
        }
    summary = {
        "evaluated_utc": datetime.now(UTC).isoformat(),
        "primary_arm": "refined",
        "selected": {
            key: value for key, value in bundle["winner"].items() if key != "model"
        },
        "arms": results,
        "paired": paired,
        "sha256": {
            "seal": digest(run / "before-blind.json"),
            "lock": digest(run / "model-lock.json"),
            "blind_audit": digest(run / "blind-audit.json"),
            "blind_windows": audit["windows_sha256"],
        },
    }
    with TemporaryDirectory(dir=run) as scratch:
        out = Path(scratch) / "blind-evaluation"
        out.mkdir()
        decisions.to_csv(out / "decisions.csv", index=False)
        summary["sha256"]["decisions"] = digest(out / "decisions.csv")
        (out / "evaluation.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False) + "\n"
        )
        out.rename(run / "blind-evaluation")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--v1-dir", required=True, type=Path)
    parser.add_argument("--data-dir", required=True, type=Path)
    args = parser.parse_args()
    if (args.run_dir / "blind-evaluation").exists():
        parser.error("A completed evaluation already exists")
    print(
        json.dumps(
            evaluate(args.run_dir, args.v1_dir, args.data_dir)["arms"]["refined"][
                "primary"
            ],
            indent=2,
        )
    )
