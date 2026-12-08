import csv

import pandas as pd

from ddos_refine_external import aggregate_date


def test_dated_closure_features_and_clean_masks(tmp_path):
    path = tmp_path / "flows.csv"
    header = [
        "Flow ID",
        "Timestamp",
        "Src IP",
        "Dst IP",
        "Flow Duration",
        "Total Fwd Packet",
        "Total Bwd packets",
        "SYN Flag Count",
        "Flow Packets/s",
        "Label",
        "Attempted Category",
    ]

    def row(identity, time, label="Benign", duration=0, category=-1):
        return [
            identity,
            "2018-02-" + time,
            "a",
            "b",
            duration,
            1,
            0,
            1,
            "Infinity",
            label,
            category,
        ]

    target = "DDoS-LOIC-HTTP"
    source = [
        row("origin", "20 00:00:00"),
        row("t", "20 00:02:00.999999", target, 1),
        row("t", "20 00:02:00.999999", target, 1),
        row("b", "20 00:02:01"),
        row("other", "20 00:02:10", "DDoS-LOIC-UDP"),
        row("t2", "20 00:02:10", target),
        row("t3", "20 00:02:15", target),
        row("attempt", "20 00:02:15", target, category=0),
        row("near", "20 00:03:15"),
        row("outside", "20 00:03:16"),
        row("wrong", "21 00:00:00"),
        row("late", "20 23:59:59", duration=1_000_000),
        row("bad", "20 00:03:01", duration=-1),
        row("conf", "20 00:10:00"),
        row("conf", "20 00:10:00", duration=1),
    ]
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(source)
    frame, audit = aggregate_date("feb20", "2018-02-20", path, (1, 10), tmp_path)
    by_time = frame.set_index(frame.sec.dt.strftime("%H:%M:%S"))
    hit = by_time.loc["00:02:01"]
    assert hit.positive and hit.n_flows == 2 and hit.closed_packets == 2
    assert hit.median_duration_ms == 0.0005 and hit.syn_fraction == 1
    assert not by_time.loc[["00:02:10", "00:02:15"], "positive"].any()
    assert not by_time.loc["00:03:15", "benign"]
    assert by_time.loc["00:03:16", "matched"]
    assert audit["malformed_rows"] == 1 and audit["outside_day_rows"] == 2
    assert audit["redundant_rows"] == 1 and audit["conflicting_identities"] == 1
    assert ["DDoS-LOIC-HTTP", -1, 4] in audit["raw_label_category_counts"]
    assert all(frame.sec.dt.date == pd.Timestamp("2018-02-20").date())


def test_missing_lock_precedes_source_access(tmp_path):
    import pytest

    from ddos_refine_external import run

    with pytest.raises(FileNotFoundError) as exc:
        run(tmp_path / "sealed", tmp_path)
    assert str(exc.value.filename).endswith("model-lock.json")


def test_existing_result_protected(tmp_path):
    import pytest

    from ddos_refine_external import run

    (tmp_path / "blind-audit.json").write_text("existing")
    with pytest.raises(FileExistsError):
        run(tmp_path / "raw", tmp_path)
