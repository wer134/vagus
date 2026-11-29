"""Build occupied closure-second windows from local, offline flow exports."""

import argparse
import hashlib
import json
import math
import tempfile
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RESULT = ROOT / "experiments/results/paper/ddos-retraining-v1"
DATES = {
    "nov": "2018-11-03",
    "monday": "2017-07-03",
    "ldap": "2018-12-01",
    "friday": "2017-07-07",
    "tuesday": "2017-07-04",
}
FIELDS = {
    "flow_id": ("Flow ID",),
    "ts": ("Timestamp",),
    "src": ("Source IP", "Src IP"),
    "dst": ("Destination IP", "Dst IP"),
    "dur": ("Flow Duration",),
    "fwd": ("Total Fwd Packets", "Total Fwd Packet"),
    "bwd": ("Total Backward Packets", "Total Bwd packets"),
    "syn": ("SYN Flag Count",),
    "rate": ("Flow Packets/s",),
    "label": ("Label",),
    "category": ("Attempted Category",),
}


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def ingest(db, path, ids2017, keys_only=False):
    relation = db.read_csv(str(path), header=True, all_varchar=True, sample_size=20000)
    names = {s.strip(): '"' + s.replace('"', '""') + '"' for s in relation.columns}
    fields = ["flow_id", "ts"] if keys_only else list(FIELDS)
    projection = []
    for key in fields:
        if key == "category" and not ids2017:
            expr = "-1"
        else:
            col = next((names[n] for n in FIELDS[key] if n in names), None)
            if col is None:
                raise ValueError(f"{path}: missing {key}")
            expr = f"nullif(trim({col}), '')"
            if key == "ts":
                expr = f"cast({expr} as timestamp)"
            elif key == "rate":
                expr = f"try_cast({expr} as double)"
            elif key in ("dur", "fwd", "bwd", "syn", "category"):
                expr = (
                    f"case when regexp_full_match({expr}, '-?[0-9]+') "
                    f"then cast({expr} as bigint) else null end"
                )
        projection.append(f"{expr} as {key}")
    relation.create_view("member", replace=True)
    table = "old_keys" if keys_only else "raw"
    db.execute(f"insert into {table} select {', '.join(projection)} from member")


def mask_intervals(db):
    # Group repeated start seconds first, then merge touching padded intervals.
    return db.execute("""
        with bounds as (
            select epoch(date_trunc('second',ts))::bigint-60 as lo,
                   max(epoch(date_trunc('second',ts+to_microseconds(dur))))::bigint+60 as hi
            from raw where upper(label)!='BENIGN' or category != -1 group by lo
        ), previous as (
            select *,max(hi) over(order by lo rows between unbounded preceding and 1 preceding) as prev
            from bounds
        ), groups as (
            select *,sum(case when prev is null or lo>prev+1 then 1 else 0 end)
                     over(order by lo) as grp from previous
        ) select min(lo),max(hi) from groups group by grp order by 1
    """).fetchall()


def aggregate(cohort, paths, *, historical=(), holdout=None):
    date = DATES[cohort]
    ids2017 = cohort in ("monday", "friday", "tuesday")
    audit = {"sources": {}, "cohort": cohort}
    with (
        tempfile.TemporaryDirectory() as tmp,
        duckdb.connect(str(Path(tmp) / "work.db")) as db,
    ):
        db.execute("set threads=3")
        db.execute("set memory_limit='2GB'")
        db.execute("set preserve_insertion_order=false")
        db.execute("""create table raw(flow_id varchar, ts timestamp, src varchar, dst varchar,
                   dur bigint, fwd bigint, bwd bigint, syn bigint, rate double, label varchar,
                   category bigint)""")
        for path in paths:
            ingest(db, path, ids2017)
            audit["sources"][path.name] = digest(path)
        invalid = db.execute("""select count(*) from raw where flow_id is null or ts is null or
            src is null or dst is null or dur is null or dur<0 or fwd is null or fwd<0 or
            bwd is null or bwd<0 or syn is null or syn<0 or label is null or category is null
            """).fetchone()[0]
        if invalid:
            raise ValueError(f"{cohort}: {invalid} malformed required fields")
        dates = db.execute("select distinct ts::date from raw order by 1").fetchall()
        audit["dates"] = [str(row[0]) for row in dates]
        if audit["dates"] != [date]:
            raise ValueError(f"{cohort}: unexpected dates {dates}")
        audit["labels_categories_raw"] = (
            db.execute("""select label,category,count(*) as rows
            from raw group by all order by 1,2""")
            .df()
            .to_dict("records")
        )
        if cohort == "monday" and any(
            r["label"].upper() != "BENIGN" or r["category"] != -1
            for r in audit["labels_categories_raw"]
        ):
            raise ValueError("Monday contains nonbenign flow(s)")
        intervals = mask_intervals(db) if cohort == "tuesday" else []
        audit["padded_intervals_epoch_seconds"] = intervals
        db.execute("""create table ids as select flow_id,ts,
            any_value(src) as src,any_value(dst) as dst,any_value(dur) as dur,
            any_value(fwd+bwd) as packets,any_value(syn) as syn,any_value(rate) as rate,
            any_value(label) as label,any_value(category) as category,count(*) as copies,
            min(row(src,dst,dur,fwd,bwd,syn,rate,label,category)) =
            max(row(src,dst,dur,fwd,bwd,syn,rate,label,category)) as consistent
            from raw group by flow_id,ts""")
        audit.update(
            db.execute("""select sum(copies)::bigint raw_rows, count(*) identities,
            count(*) filter(where not consistent) conflicting_identities,
            coalesce(sum(copies) filter(where not consistent),0)::bigint conflicting_rows,
            coalesce(sum(copies-1) filter(where consistent),0)::bigint redundant_rows
            from ids""")
            .df()
            .iloc[0]
            .astype(int)
            .to_dict()
        )
        db.execute("drop table raw")
        db.execute("""create view flows as select *,ts+to_microseconds(dur) as finish,
            date_trunc('second', finish) as sec,case when dur=0 then packets
            when isfinite(rate) and rate>=0 then rate else packets*1e6/dur end as flow_rate
            from ids where consistent""")
        cut = None
        if cohort == "nov":
            cut = pd.Timestamp("2018-11-03 14:47:59")
        elif cohort == "monday":
            seconds = db.execute(
                "select distinct sec from flows order by sec"
            ).fetchall()
            cut = seconds[math.floor(0.7 * len(seconds))][0]
        if cut is not None:
            audit["cut"] = str(cut)
            audit["cross_boundary_flows"] = db.execute(
                "select count(*) from flows where ts<? and finish>=?", [cut, cut]
            ).fetchone()[0]
            db.execute(
                """create table retained as select *, case when sec<? then 'train' else
                'tune' end as split from flows where not(ts<? and finish>=?)""",
                [cut, cut, cut],
            )
        elif cohort == "ldap":
            if not historical or holdout is None:
                raise ValueError(
                    "LDAP requires historical identity and holdout exclusions"
                )
            db.execute(
                "create table old_keys(flow_id varchar not null,ts timestamp not null)"
            )
            for path in historical:
                ingest(db, path, False, keys_only=True)
                audit["sources"]["historical/" + path.name] = digest(path)
            previous = pd.read_csv(
                holdout, usecols=["sec", "split"], parse_dates=["sec"]
            )
            old_seconds = previous.loc[
                previous.split.eq("holdout"), ["sec"]
            ].drop_duplicates()
            if old_seconds.empty:
                raise ValueError("historical holdout seconds missing")
            audit["sources"]["historical/" + holdout.name] = digest(holdout)
            db.register("old_seconds", old_seconds)
            db.execute("""create table novel as select flows.* from flows anti join old_keys
                        using(flow_id,ts)""")
            db.execute("""create table retained as select novel.*, 'blind' as split from novel
                        anti join old_seconds using(sec)""")
            audit.update(
                db.execute("""select (select count(*) from flows)-(select count(*) from novel)
                as historical_identity_flows, (select count(*) from novel)-(select count(*) from retained)
                as historical_second_flows,(select count(*) from old_seconds) as historical_seconds, (select count(distinct sec) from novel semi join old_seconds using(sec)) as overlap_seconds_removed""")
                .df()
                .iloc[0]
                .astype(int)
                .to_dict()
            )
        else:
            db.execute("create view retained as select *, 'blind' as split from flows")
        target = {
            "ldap": "lower(label)='drdos_ldap'",
            "friday": "starts_with(lower(label),'ddos')",
        }.get(cohort, "upper(label)!='BENIGN'")
        result = db.execute(f"""select sec,split,count(*) as n_flows,count(distinct src) as n_sources,
            count(distinct dst) as n_destinations,sum(packets)::bigint as closed_packets,
            sum(syn)/greatest(1,sum(packets)) as syn_fraction,sum(packets)/count(*) as mean_packets,
            median(dur)/1000.0 as median_duration_ms,avg((packets<=1)::int) as short_fraction,
            fsum(flow_rate order by flow_id,ts) as legacy_rate_sum,
            bool_or({target} and not contains(lower(label),'attempt') and category = -1) as positive,
            bool_or((upper(label)!='BENIGN' and not ({target})) or contains(lower(label),'attempt')
                    or category != -1) as mixed from retained group by sec,split order by sec""").df()
    result["cohort"] = cohort
    result["eligible"] = ~result.mixed
    if cohort in ("ldap", "friday"):
        result["positive"] &= result.eligible
    if cohort == "nov":
        result["positive"] |= result.mixed
        result["eligible"] = True
    if cohort == "tuesday":
        result["eligible"] &= ~result.positive
        secs = result.sec.to_numpy(dtype="datetime64[s]").astype("int64")
        for lo, hi in intervals:
            result.loc[(secs >= lo) & (secs <= hi), "eligible"] = False
    result["matched"] = False
    audit["retained_flows"] = int(result.n_flows.sum())
    return result, audit


def mark_demand(rows, bounds, split, origin=None):
    eligible = rows.split.eq(split) & rows.eligible & ~rows.positive
    counts = rows.loc[eligible, "n_flows"]
    q95 = float(counts.quantile(0.95)) if len(counts) else None
    quantile_count = band_count = history_count = 0
    if q95 is not None:
        occupied = rows.loc[rows.split.eq(split)].set_index("sec").n_flows
        start = pd.Timestamp(origin) if origin is not None else occupied.index.min()
        # Check only qualifying candidates, materializing at most 60 missing seconds per candidate.
        above = eligible & rows.n_flows.ge(q95)
        quantile_count = int(above.sum())
        candidates = rows.loc[above & rows.n_flows.between(*bounds)]
        band_count = len(candidates)
        for i, row in candidates.iterrows():
            if (row.sec - start).total_seconds() >= 60:
                history_count += 1
                prior = pd.date_range(
                    end=row.sec - pd.Timedelta(seconds=1), periods=60, freq="s"
                )
                rows.loc[i, "matched"] = (
                    row.n_flows >= 2 * occupied.reindex(prior, fill_value=0).median()
                )
    return {
        "eligible_benign": len(counts),
        "q95": q95,
        "at_or_above_q95": quantile_count,
        "in_training_band_and_above_q95": band_count,
        "also_has_full_history": history_count,
        "matched_benign": int(rows.matched.sum()),
    }


def training_band(rows):
    train = rows.loc[
        rows.cohort.eq("nov") & rows.split.eq("train") & rows.positive & rows.eligible
    ]
    if train.empty:
        raise ValueError("No eligible positive Nov training seconds")
    return train.n_flows.quantile([0.1, 0.9]).tolist()


def locked_band(out):
    lock = json.loads((out / "model-lock.json").read_text())
    paths = {
        "protocol_sha256": out / "protocol.json",
        "development_sha256": out / "development-windows.csv",
        "windows_source_sha256": Path(__file__),
        "historical_sha256": out.parent / "network-validation/ddos/windows.csv",
    }
    for key, path in paths.items():
        if lock[key] != digest(path):
            raise ValueError(f"Lock mismatch for {path}")
    audit = json.loads((out / "development-windows.json").read_text())
    if audit["windows_sha256"] != lock["development_sha256"]:
        raise ValueError("Development audit refers to different windows")
    bounds = training_band(pd.read_csv(paths["development_sha256"]))
    if bounds != audit["nov_positive_train_q10_q90"]:
        raise ValueError("Development training band differs from locked data")
    return bounds


def run(mode, data, out):
    protocol = json.loads((out / "protocol.json").read_text())
    expected = (out / "protocol.sha256").read_text().split()[0]
    if digest(out / "protocol.json") != expected:
        raise ValueError("protocol checksum mismatch")
    fresh = data / "ddos-retraining-fresh"
    old = data / "cicddos2019"
    if mode == "dev":
        specs = {
            "nov": [
                old / "03-11" / s for s in ("Portmap.csv", "Syn.csv", "UDPLag.csv")
            ],
            "monday": [data / "ids2017/monday.csv"],
        }
        stem = "development-windows"
    else:
        bounds = locked_band(out)
        specs = {
            c: [fresh / s]
            for c, s in (
                ("ldap", "DrDoS_LDAP.csv"),
                ("friday", "friday.csv"),
                ("tuesday", "tuesday.csv"),
            )
        }
        stem = "blind-windows"
    audits, frames = {}, []
    for cohort, sources in specs.items():
        kwargs = {}
        if cohort == "ldap":
            kwargs = {
                "historical": [
                    old / "01-12" / s
                    for s in ("DrDoS_NTP.csv", "Syn.csv", "UDPLag.csv")
                ],
                "holdout": out.parent / "network-validation/ddos/windows.csv",
            }
        frame, audit = aggregate(cohort, sources, **kwargs)
        if cohort == "nov":
            bounds = training_band(frame)
            manifest = json.loads(
                (out.parent / "network-validation/ddos/source.json").read_text()
            )["files"]
            for name, value in audit["sources"].items():
                if manifest["03-11/" + name]["sha256"] != value:
                    raise ValueError(
                        f"November development input hash mismatch for {name}"
                    )
        if cohort == "monday" and (
            json.loads((data / "ids2017/source.json").read_text())["member_sha256"]
            != audit["sources"]["monday.csv"]
        ):
            raise ValueError("Monday development input hash mismatch")
        if cohort in ("monday", "tuesday"):
            audit["demand"] = mark_demand(
                frame,
                bounds,
                "tune" if cohort == "monday" else "blind",
                audit.get("cut"),
            )
        audit["windows"] = (
            frame.groupby(["split", "positive", "eligible", "matched"])
            .size()
            .rename("seconds")
            .reset_index()
            .to_dict("records")
        )
        audits[cohort] = audit
        frames.append(frame)
    result = pd.concat(frames, ignore_index=True)[protocol["columns"]].sort_values(
        ["cohort", "sec"]
    )
    result.to_csv(out / (stem + ".csv"), index=False)
    report = {
        "cohorts": audits,
        "nov_positive_train_q10_q90": bounds,
        "windows_sha256": digest(out / (stem + ".csv")),
    }
    (out / (stem + ".json")).write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["dev", "blind"])
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    parser.add_argument("--out", type=Path, default=RESULT)
    args = parser.parse_args()
    run(args.mode, args.data, args.out)
