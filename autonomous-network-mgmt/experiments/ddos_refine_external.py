"""Build the registered occupied-second external windows after the development lock."""

import argparse
import json
import os
import tempfile
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from ddos_retrain_windows import FIELDS, ROOT, digest, mark_demand, training_band

RESULT = ROOT / "experiments/results/paper/ddos-refinement-v2"
DATA = ROOT / "data/ddos-refinement-v2"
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
SOURCE_MANIFEST_SHA256 = (
    "2d14c4bc351dae6755f39d0c21ab5f6d4ca7e35145fdb0b46bed1e3bc895e314"
)
TARGET = {"feb20": "http", "feb21": "hoic", "thursday": None}


def load_rows(db, path):
    relation = db.read_csv(str(path), header=True, all_varchar=True)
    names = {
        name.strip(): '"' + name.replace('"', '""') + '"' for name in relation.columns
    }
    projection = []
    for key, choices in FIELDS.items():
        column = next((names[n] for n in choices if n in names), None)
        if column is None:
            raise ValueError(f"{path} missing {key}")
        value = f"nullif(trim({column}), '')"
        if key == "ts":
            value = f"try_cast({value} as timestamp)"
        elif key == "rate":
            value = f"try_cast({value} as double)"
        elif key in {"dur", "fwd", "bwd", "syn", "category"}:
            value = (
                f"case when regexp_full_match({value}, '-?[0-9]+') "
                f"then try_cast({value} as bigint) end"
            )
        projection.append(f"{value} as {key}")
    relation.create_view("member")
    db.execute("create table raw as select " + ", ".join(projection) + " from member")


def aggregate_date(cohort, date, path, band, scratch):
    """Use one disk-backed database per member, scanning the export once."""
    with (
        tempfile.TemporaryDirectory(dir=scratch) as tmp,
        duckdb.connect(str(Path(tmp) / "work.db")) as db,
    ):
        db.execute("set threads=3")
        db.execute("set memory_limit='1500MB'")
        db.execute("set preserve_insertion_order=false")
        load_rows(db, path)
        db.execute("""create view timed as select *,
            try(ts + to_microseconds(dur)) as finish,
            coalesce(flow_id is not null and isfinite(ts) and isfinite(finish)
                and src is not null and dst is not null and dur>=0 and fwd>=0 and bwd>=0
                and syn>=0 and label is not null and category is not null,false) as valid,
            coalesce(upper(label)='BENIGN' and category=-1,false) as clean
            from raw""")
        db.execute(
            """create table dated as select *, ts::date=? and finish::date=? as in_day
                       from timed""",
            [date, date],
        )
        audit = (
            db.execute("""select count(*) raw_rows, count(*) filter (where not valid) malformed_rows,
            count(*) filter (where valid and not in_day) outside_day_rows,
            count(distinct date_trunc('second',finish)) filter (where valid and not in_day)
                outside_day_closure_seconds,
            count(*) filter (where valid and in_day) valid_in_day_rows from dated""")
            .df()
            .iloc[0]
            .astype(int)
            .to_dict()
        )
        audit["raw_label_category_counts"] = [
            list(row)
            for row in db.execute(
                "select label,category,count(*) from dated group by all order by label,category"
            ).fetchall()
        ]
        # Mask every raw nonbenign timed interval even when its identity is later removed.
        masks = db.execute("""select epoch(date_trunc('second',ts))::bigint-60 as lo,
            max(epoch(date_trunc('second',finish)))::bigint+60 as hi
            from dated where not clean and isfinite(ts) and isfinite(finish) and dur>=0
            group by lo order by lo""").fetchall()
        db.execute("""create table ids as select flow_id,ts,any_value(src) as src,any_value(dst) as dst,
            any_value(dur) as dur, any_value(finish) as finish,any_value(fwd::hugeint+bwd) as packets,
            any_value(syn) as syn,any_value(label) as label,any_value(clean) as clean,
            any_value(category) as category,count(*) as copies,
            min(row(src,dst,dur,fwd,bwd,syn,rate,label,category)) =
            max(row(src,dst,dur,fwd,bwd,syn,rate,label,category)) as consistent,
            bool_and(in_day) as in_day from dated where valid group by flow_id,ts""")
        audit.update(
            db.execute("""select count(*) identities,
            count(*) filter(where not consistent) conflicting_identities,
            coalesce(sum(copies) filter(where not consistent),0)::bigint conflicting_rows,
            coalesce(sum(copies-1) filter(where consistent),0)::bigint redundant_rows from ids""")
            .df()
            .iloc[0]
            .astype(int)
            .to_dict()
        )
        target = TARGET[cohort]
        rows = db.execute(
            """with flows as (
            select *, regexp_replace(lower(label),'[^a-z0-9]','','g') as normalized,
            coalesce(starts_with(normalized,'ddos') and contains(normalized,?)
                and not contains(normalized,'attempt') and category=-1,false) as target
            from ids where consistent and in_day)
            select date_trunc('second',finish) sec,count(*) n_flows,count(distinct src) n_sources,
            count(distinct dst) n_destinations,sum(packets)::bigint closed_packets,
            sum(syn)/greatest(1,sum(packets)) syn_fraction,avg(packets) mean_packets,
            median(dur)/1000.0 median_duration_ms,avg((packets<=1)::int) short_fraction,
            bool_or(target) and bool_and(clean or target) positive,bool_and(clean) benign
            from flows group by sec order by sec""",
            [target],
        ).df()
    secs = rows.sec.to_numpy(dtype="datetime64[s]").astype("int64")
    merged = []
    for lo, hi in masks:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(hi, merged[-1][1])
        else:
            merged.append([lo, hi])
    for lo, hi in merged:
        rows.loc[(secs >= lo) & (secs <= hi), "benign"] = False
    rows["cohort"] = cohort
    rows["eligible"] = rows.benign | rows.positive
    rows["split"] = "blind"
    rows["matched"] = False
    audit["demand"] = mark_demand(rows, band, "blind")
    audit.update(
        padded_intervals_epoch_seconds=merged,
        occupied_seconds=len(rows),
        positive_seconds=int(rows.positive.sum()),
        eligible_benign_seconds=int(rows.benign.sum()),
        retained_flows=int(rows.n_flows.sum()),
    )
    if not np.isfinite(rows[FEATURES].to_numpy(dtype=float)).all():
        raise ValueError(f"{cohort}: nonfinite features")
    return rows[["sec", "cohort", "positive", "benign", "matched", *FEATURES]], audit


def run(data, result):
    outputs = [result / name for name in ("blind-windows.csv", "blind-audit.json")]
    if any(os.path.lexists(path) for path in outputs):
        raise FileExistsError("Blind aggregation output already exists")
    lockfile = result / "model-lock.json"
    lock = json.loads(lockfile.read_text())
    protocol = json.loads((result / "protocol.json").read_text())
    if protocol["features"] != FEATURES or set(protocol["blind"]) != set(TARGET):
        raise ValueError("Unexpected protocol")
    for filename in (
        "development-windows.csv",
        "development-audit.json",
        "protocol.json",
        "detector.joblib",
    ):
        if digest(result / filename) != lock["sha256"][filename]:
            raise ValueError(f"Lock mismatch for {filename}")
    band = training_band(pd.read_csv(result / "development-windows.csv"))
    development = json.loads((result / "development-audit.json").read_text())
    if band != development["nov_positive_train_q10_q90"]:
        raise ValueError(
            "Positive train band differs from the locked development audit"
        )
    manifest = data / "sources.json"
    if digest(manifest) != SOURCE_MANIFEST_SHA256:
        raise ValueError(
            "The source manifest differs from the sealed acquisition record"
        )
    sources = json.loads(manifest.read_text())["cohorts"]
    audit = {
        "model_lock_sha256": digest(lockfile),
        "source_manifest_sha256": digest(manifest),
        "raw_sha256": {},
        "nov_positive_train_q10_q90": band,
        "cohorts": {},
    }
    for cohort, spec in protocol["blind"].items():
        source = sources[cohort]
        path = data / spec["file"]
        if source["member"] != path.name or source["sha256"] != digest(path):
            raise ValueError(f"Source mismatch for {cohort}")
        audit["raw_sha256"][cohort] = source["sha256"]
    frames = []
    for cohort, spec in protocol["blind"].items():
        frame, counts = aggregate_date(
            cohort, spec["date"], data / spec["file"], band, data
        )
        frames.append(frame)
        audit["cohorts"][cohort] = counts
    with tempfile.TemporaryDirectory(dir=result) as tmp:
        windows = Path(tmp) / "blind-windows.csv"
        pd.concat(frames, ignore_index=True).to_csv(windows, index=False)
        audit["windows_sha256"] = digest(windows)
        metadata = Path(tmp) / "blind-audit.json"
        metadata.write_text(json.dumps(audit, indent=2, allow_nan=False) + "\n")
        os.link(windows, outputs[0])
        try:
            os.link(metadata, outputs[1])
        except OSError:
            outputs[0].unlink()
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--result", type=Path, default=RESULT)
    args = parser.parse_args()
    run(args.data, args.result)
