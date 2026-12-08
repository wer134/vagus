"""Regression checks for the Friday temporal split and eligibility mask."""

import duckdb
import pandas as pd
import pytest

from ddos_refine_development import friday, load_windows


def test_purge_and_label_recomputation():
    origin = pd.Timestamp("2017-07-07 12:00:00")
    rows = [
        ("train", 0, 0, "BENIGN"),
        ("low-edge", 0, 10, "DDoS"),
        ("cut", 19, 1, "DDoS"),
        ("early", 29, 2, "DDoS"),
        ("tune", 30, 1, "BENIGN"),
        ("masked", 32, 0, "DDoS"),
    ]
    old = pd.DataFrame(
        {
            "sec": [origin + pd.Timedelta(seconds=s) for s in [0, 10, 20, 31, 32]],
            "eligible": [True, True, True, True, False],
            "positive": [False, True, True, True, False],
        }
    )
    with duckdb.connect() as db:
        db.execute("""create table raw(flow_id varchar, ts timestamp, dur bigint, label varchar,
                   src varchar default 'A', dst varchar default 'B', fwd bigint default 1,
                   bwd bigint default 0, syn bigint default 0, rate double default 1,
                   category bigint default -1)""")
        for key, start, duration, label in rows:
            db.execute(
                "insert into raw(flow_id,ts,dur,label) values (?,?,?,?)",
                [key, origin + pd.Timedelta(seconds=start), duration * 1000000, label],
            )
        frame, audit = friday(db, old)
    assert audit["purged_flows"] == 3
    assert frame.split.tolist() == ["train", "tune", "tune"]
    assert frame.n_flows.tolist() == [1, 1, 1]
    assert frame.eligible.tolist() == [True, True, False]
    assert not frame.positive.any()


def test_bad_historical_boolean(tmp_path):
    path = tmp_path / "windows.csv"
    path.write_text(
        "sec,cohort,split,positive,eligible,matched\n2017-07-07,friday,blind,no,True,False\n"
    )
    with pytest.raises(ValueError, match="boolean"):
        load_windows(path, {"friday"}, {"blind"})
