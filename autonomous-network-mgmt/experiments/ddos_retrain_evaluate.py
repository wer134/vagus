"""Score a locked offline detector on three reserved captures in one evaluation."""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd


def digest(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def validate_blind(frame):
    dates = {"ldap": "2018-12-01", "friday": "2017-07-07", "tuesday": "2017-07-04"}
    if set(frame.cohort) != set(dates) or set(frame.split) != {"blind"}:
        raise ValueError("Evaluation requires exactly the three reserved cohorts")
    seconds = pd.to_datetime(frame.sec, errors="raise")
    if (
        frame.duplicated(["cohort", "sec"]).any()
        or not seconds.eq(seconds.dt.floor("s")).all()
    ):
        raise ValueError("Expected unique occupied calendar seconds within each cohort")
    if not seconds.dt.strftime("%Y-%m-%d").eq(frame.cohort.map(dates)).all():
        raise ValueError("Unregistered capture date")
    for column in ("positive", "eligible", "matched"):
        if frame[column].isna().any() or not pd.api.types.is_bool_dtype(frame[column]):
            raise ValueError(f"Invalid window mask {column}")


def endpoints(frame, arm, limits):
    positive = frame.eligible & frame.positive
    negative = frame.eligible & ~frame.positive & frame.matched
    masks = {
        "ldap_recall": (positive & frame.cohort.eq("ldap"), "min"),
        "friday_ddos_recall": (positive & frame.cohort.eq("friday"), "min"),
        "tuesday_matched_benign_fpr": (negative & frame.cohort.eq("tuesday"), "max"),
    }
    measures = {}
    for name, (mask, bound) in masks.items():
        alarms = int(frame.loc[mask, arm].sum())
        total = int(mask.sum())
        target = limits[f"{name}_{bound}"]
        status = "insufficient"
        if total >= limits["min_seconds_each"]:
            value = Fraction(alarms, total)
            threshold = Fraction(str(target))
            passed = value >= threshold if bound == "min" else value <= threshold
            status = "pass" if passed else "fail"
        measures[name] = {
            "numerator": alarms,
            "denominator": total,
            "rate": alarms / total if total else None,
            "bound": bound,
            "target": target,
            "status": status,
        }
    states = {measure["status"] for measure in measures.values()}
    overall = (
        "fail"
        if "fail" in states
        else "insufficient"
        if "insufficient" in states
        else "pass"
    )
    return {"status": overall, "measures": measures}


def confusion(group, arm):
    actual, alarms = group.positive, group[arm]
    tp, fp = int((actual & alarms).sum()), int((~actual & alarms).sum())
    fn, tn = int((actual & ~alarms).sum()), int((~actual & ~alarms).sum())

    def ratio(a, b):
        return a / b if b else None

    return {
        "seconds": len(group),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "attack_fraction": ratio(tp + fn, len(group)),
        "precision": ratio(tp, tp + fp),
        "recall": ratio(tp, tp + fn),
        "f1": ratio(2 * tp, 2 * tp + fp + fn),
        "benign_fpr": ratio(fp, fp + tn),
    }


def verify_blind_sources(run, historical_sha):
    audit = json.loads((run / "blind-windows.json").read_text())
    if digest(run / "blind-windows.csv") != audit["windows_sha256"]:
        raise ValueError("Blind CSV differs from the aggregation audit")
    known = json.loads((run / "sources.json").read_text())["files"]
    for cohort, name in (
        ("tuesday", "tuesday.csv"),
        ("friday", "friday.csv"),
        ("ldap", "DrDoS_LDAP.csv"),
    ):
        expected = {name: known["ddos-retraining-fresh/" + name]["sha256"]}
        if cohort == "ldap":
            for path, information in known.items():
                if information["role"] == "historical_exclusion_only":
                    expected["historical/" + Path(path).name] = information["sha256"]
            expected["historical/windows.csv"] = historical_sha
        if audit["cohorts"][cohort]["sources"] != expected:
            raise ValueError(f"Aggregation used a different raw source in {cohort}")


def evaluate(run, historical):
    import ddos_retrain_model as detector
    import joblib

    lock = json.loads((run / "model-lock.json").read_text())
    materials = {
        "model": run / "detector.joblib",
        "protocol": run / "protocol.json",
        "development": run / "development-windows.csv",
        "historical": historical,
        "model_source": Path(detector.__file__),
        "windows_source": Path(__file__).with_name("ddos_retrain_windows.py"),
    }
    for name, path in materials.items():
        if digest(path) != lock[f"{name}_sha256"]:
            raise ValueError(f"Input differs from model lock: {name}")
    verify_blind_sources(run, lock["historical_sha256"])
    limits = json.loads(materials["protocol"].read_text())["primary"]
    frame = pd.read_csv(
        run / "blind-windows.csv", float_precision="round_trip", parse_dates=["sec"]
    )
    validate_blind(frame)
    bundle = joblib.load(materials["model"])
    if bundle["winner"] != lock["winner"] or bundle["thresholds"] != lock["thresholds"]:
        raise ValueError("Serialized selection or thresholds differ from the lock")
    decisions = detector.score_frame(bundle, frame)
    if (
        not decisions.index.equals(frame.index)
        or decisions.isna().any().any()
        or not decisions.dtypes.map(pd.api.types.is_bool_dtype).all()
    ):
        raise ValueError("Prediction rows or types differ from the evaluation frame")
    output = frame[["sec", "cohort", "split", "positive", "eligible", "matched"]].join(
        decisions
    )
    by_arm = {arm: endpoints(output, arm, limits) for arm in decisions}
    by_cohort = {
        cohort: {arm: confusion(group, arm) for arm in decisions}
        for cohort, group in output.loc[output.eligible].groupby("cohort")
    }
    summary = {
        "evaluated_utc": datetime.now(UTC).isoformat(),
        "winner": lock["winner"],
        "primary": by_arm[lock["winner"]],
        "comparisons": by_arm,
        "eligible_confusion": by_cohort,
        "sha256": {
            name: digest(path)
            for name, path in {
                **materials,
                "model_lock": run / "model-lock.json",
                "blind_windows": run / "blind-windows.csv",
                "blind_window_audit": run / "blind-windows.json",
                "source_manifest": run / "sources.json",
                "evaluation_source": Path(__file__),
            }.items()
        },
    }
    with TemporaryDirectory(dir=run) as temporary:
        result = Path(temporary) / "blind-evaluation"
        result.mkdir()
        output.to_csv(result / "decisions.csv", index=False)
        summary["sha256"]["decisions"] = digest(result / "decisions.csv")
        (result / "evaluation.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False) + "\n"
        )
        result.rename(run / "blind-evaluation")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--historical", required=True, type=Path)
    args = parser.parse_args()
    if (args.run / "blind-evaluation").exists():
        parser.error("This run already has a preserved evaluation")
    result = evaluate(args.run, args.historical)
    print(json.dumps({"winner": result["winner"], **result["primary"]}, indent=2))


if __name__ == "__main__":
    main()
