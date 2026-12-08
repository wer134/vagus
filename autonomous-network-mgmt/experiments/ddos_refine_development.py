"""Prepare historical development windows for the registered offline refinement."""

import json

import duckdb
import numpy as np
import pandas as pd

from ddos_retrain_windows import DATES, RESULT, ROOT, digest, ingest, training_band

OUT = RESULT.parent / "ddos-refinement-v2"
PROTOCOL_HASH = "a33bc6b8a78782a2bfbface676c406386797eeb661d9e8a878e9f62446d9c242"


def checked(path, expected):
    if digest(path) != expected:
        raise ValueError(f"Checksum mismatch for {path}")


def load_windows(path, cohorts, splits):
    df = pd.read_csv(path, parse_dates=["sec"], float_precision="round_trip")
    if set(df.cohort) != cohorts or set(df.split) != splits:
        raise ValueError(f"Unexpected cohort/split in {path}")
    if df.duplicated(["sec", "cohort"]).any() or not df.sec.dt.floor("s").equals(
        df.sec
    ):
        raise ValueError("Invalid second keys")
    if not df.sec.dt.strftime("%Y-%m-%d").eq(df.cohort.map(DATES)).all():
        raise ValueError("Unexpected calendar date")
    for name in ("positive", "eligible", "matched"):
        if df[name].dtype != bool or df[name].isna().any():
            raise ValueError(f"Invalid {name} boolean")
    if (df.matched & (~df.eligible | df.positive)).any():
        raise ValueError("Invalid matched control")
    return df


def friday(db, old):
    positives = old.loc[old.eligible & old.positive, "sec"].sort_values()
    cut = positives.iloc[len(positives) * 3 // 5]
    lo = cut - pd.Timedelta(seconds=10)
    hi = cut + pd.Timedelta(seconds=10)
    bad = db.execute("""select count(*) from raw where flow_id is null or ts is null or
        src is null or dst is null or dur is null or dur<0 or fwd is null or fwd<0 or
        bwd is null or bwd<0 or syn is null or syn<0 or label is null or category is null
        or cast(ts as date) != date '2017-07-07'""").fetchone()[0]
    if bad:
        raise ValueError(f"Invalid Friday inputs: {bad}")
    db.execute("""create table ids as select flow_id, ts, count(*) copies,
        count(distinct row(src,dst,dur,fwd,bwd,syn,rate,label,category))=1 consistent,
        first(src) src, first(dst) dst, first(dur) dur, first(fwd+bwd) packets,
        first(syn) syn, first(rate) rate, first(label) label, first(category) category
        from raw group by flow_id,ts""")
    db.execute(
        """create table assigned as select *,ts+to_microseconds(dur) as finish,
        date_trunc('second',finish) as sec,case when finish < ? then 'train'
        when ts >= ? then 'tune' end as split,
        case when dur=0 then packets when isfinite(rate) and rate>=0 then rate
        else packets*1e6/dur end flow_rate from ids where consistent""",
        [lo, hi],
    )
    audit = {
        "cut": str(cut),
        "train_finish_before": str(lo),
        "tune_start_at_or_after": str(hi),
        "old_eligible_positive_seconds": len(positives),
        "date": DATES["friday"],
    }
    audit.update(
        db.execute("""select sum(copies)::bigint raw_rows, count(*) identities,
        count(*) filter(where not consistent) conflicting_identities,
        coalesce(sum(copies) filter(where not consistent),0)::bigint conflicting_rows,
        coalesce(sum(copies-1) filter(where consistent),0)::bigint redundant_rows from ids""")
        .df()
        .iloc[0]
        .astype(int)
        .to_dict()
    )
    audit.update(
        db.execute(
            """select count(*) filter(where split is null) purged_flows,
        count(*) filter(where ts < ? and finish >= ?) crossing_cut_flows,
        count(*) filter(where split='train') train_flows,
        count(*) filter(where split='tune') tune_flows from assigned""",
            [cut, cut],
        )
        .df()
        .iloc[0]
        .astype(int)
        .to_dict()
    )
    groups = db.execute("""select sec,split,count(*) n_flows,count(distinct src) n_sources,
        count(distinct dst) n_destinations,sum(packets)::bigint closed_packets,
        sum(syn)/greatest(1,sum(packets)) syn_fraction,sum(packets)/count(*) mean_packets,
        median(dur)/1000.0 median_duration_ms,avg((packets<=1)::int) short_fraction,
        fsum(flow_rate order by flow_id,ts) legacy_rate_sum,
        bool_or(starts_with(lower(label),'ddos') and not contains(lower(label),'attempt')
            and category=-1) positive,
        not bool_or((upper(label)!='BENIGN' and not starts_with(lower(label),'ddos'))
            or contains(lower(label),'attempt') or category != -1) eligible
        from assigned where split is not null group by sec,split order by sec""").df()
    if not groups.sec.isin(old.sec).all() or groups.sec.duplicated().any():
        raise ValueError("Friday closure key mismatch")
    groups["eligible"] &= groups.sec.isin(old.loc[old.eligible, "sec"])
    groups["positive"] &= groups.eligible
    groups["matched"] = False
    groups["cohort"] = "friday"
    return groups, audit


def run():
    checked(OUT / "protocol.json", PROTOCOL_HASH)
    protocol = json.loads((OUT / "protocol.json").read_text())
    for name, expected in protocol["historical_sha256"].items():
        checked(RESULT / name, expected)
    dev = load_windows(
        RESULT / "development-windows.csv", {"nov", "monday"}, {"train", "tune"}
    )
    blind = load_windows(
        RESULT / "blind-windows.csv", {"tuesday", "ldap", "friday"}, {"blind"}
    )
    tune = blind.loc[
        blind.eligible
        & (
            (blind.cohort.eq("ldap") & blind.positive)
            | (blind.cohort.eq("tuesday") & blind.matched)
        )
    ].copy()
    tune["split"] = "tune"
    raw = ROOT / "data/ddos-retraining-fresh/friday.csv"
    checked(raw, protocol["friday_raw_sha256"])
    with duckdb.connect() as db:
        db.execute("set threads=2")
        db.execute("""create table raw(flow_id varchar,ts timestamp,src varchar,dst varchar,
            dur bigint,fwd bigint,bwd bigint,syn bigint,rate double,label varchar,category bigint)""")
        ingest(db, raw, True)
        frame, audit = friday(db, blind[blind.cohort.eq("friday")])
    result = pd.concat([dev, tune, frame], ignore_index=True)[dev.columns].sort_values(
        ["cohort", "sec"]
    )
    if (
        result.duplicated(["cohort", "sec"]).any()
        or not np.isfinite(result[protocol["features"]]).all().all()
    ):
        raise ValueError("Invalid development windows")
    path = OUT / "development-windows.csv"
    result.to_csv(path, index=False)
    counts = result.groupby(
        ["cohort", "split", "eligible", "positive", "matched"]
    ).size()
    report = {
        "protocol_sha256": PROTOCOL_HASH,
        "historical_sha256": protocol["historical_sha256"],
        "friday_raw_sha256": protocol["friday_raw_sha256"],
        "friday": audit,
        "dates": DATES,
        "windows": counts.rename("seconds").reset_index().to_dict("records"),
        "nov_positive_train_q10_q90": training_band(result),
        "windows_sha256": digest(path),
        "development_sha256": digest(path),
    }
    (OUT / "development-audit.json").write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n"
    )


if __name__ == "__main__":
    run()
