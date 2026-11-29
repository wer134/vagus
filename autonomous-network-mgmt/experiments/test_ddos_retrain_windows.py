import csv

import pandas as pd
import pytest
from ddos_retrain_windows import FIELDS, aggregate, mark_demand


def member(tmp_path, name, rows, *, date, ids=False):
    path = tmp_path / name
    keys = list(FIELDS) if ids else list(FIELDS)[:-1]
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([FIELDS[k][-1 if ids else 0] for k in keys])
        for identity, clock, changes in rows:
            record = {
                "flow_id": identity,
                "ts": date + " " + clock,
                "src": "1.2.3.4",
                "dst": "1.2.3.5",
                "dur": 0,
                "fwd": 1,
                "bwd": 0,
                "syn": 0,
                "rate": "Infinity",
                "label": "BENIGN",
                "category": -1,
            }
            record.update(changes)
            writer.writerow([record[k] for k in keys])
    return path


def test_dev_dedup_close_and_boundary(tmp_path):
    first = [
        ("a", "14:47:56.750000", {"dur": 1_000_000, "label": "Syn", "syn": 1}),
        ("b", "14:47:58.500000", {"dur": 500_000}),
        ("c", "14:47:59", {}),
        ("q", "14:47:59", {}),
        ("x", "14:47:57", {"fwd": 8, "rate": "invalid"}),
    ]
    second = [first[0], ("q", "14:47:59", {"fwd": 2})]
    args = {"date": "2018-11-03"}
    paths = [
        member(tmp_path, "one.csv", first, **args),
        member(tmp_path, "two.csv", second, **args),
    ]
    result, audit = aggregate("nov", paths)
    assert (
        audit["cross_boundary_flows"],
        audit["redundant_rows"],
        audit["conflicting_rows"],
    ) == (1, 1, 2)
    assert list(result.split) == ["train", "tune"]
    row = result.iloc[0]
    assert (
        row.positive
        and row.n_flows == 2
        and row.closed_packets == 9
        and row.syn_fraction == 1 / 9
    )
    assert (
        row.legacy_rate_sum == 9
        and row.median_duration_ms == 500
        and row.short_fraction == 0.5
    )


def test_friday_mixed_and_attempted(tmp_path):
    data = [
        ("a", "12:00:00", {"label": "DDoS-X"}),
        ("b", "12:00:00", {"category": 0}),
        ("c", "12:00:01", {"label": "ddos-X"}),
        ("d", "12:00:02", {"label": "SSH"}),
        ("e", "12:00:03", {"label": "DDoS - Attempted"}),
        ("f", "12:00:04", {}),
    ]
    frame, _ = aggregate(
        "friday", [member(tmp_path, "f.csv", data, date="2017-07-07", ids=True)]
    )
    assert list(frame.eligible) == [False, True, False, False, True]
    assert list(frame.loc[frame.eligible, "positive"]) == [True, False]


def test_tuesday_interval_includes_conflicting_raw_attempts(tmp_path):
    data = [
        ("a", "12:00:00", {"category": 0, "dur": 5_000_000}),
        ("a", "12:00:00", {}),
        ("b", "11:58:59", {}),
        ("c", "11:59:00", {}),
        ("d", "12:01:05", {}),
        ("e", "12:01:06", {}),
    ]
    frame, audit = aggregate(
        "tuesday", [member(tmp_path, "t.csv", data, date="2017-07-04", ids=True)]
    )
    assert list(frame.eligible) == [True, False, False, True]
    assert len(audit["padded_intervals_epoch_seconds"]) == 1


def test_ldap_historical_exclusions(tmp_path):
    data = [
        ("a", "09:00:00", {"label": "DrDoS_LDAP"}),
        ("b", "09:00:01", {"label": "DrDoS_LDAP"}),
        ("c", "09:00:02", {"label": "DrDoS_LDAP"}),
        ("d", "09:00:02", {"label": "Syn"}),
        ("e", "09:00:03", {"label": "DrDoS_LDAP"}),
    ]
    args = {"date": "2018-12-01"}
    prior = member(tmp_path, "old.csv", data[:1], **args)
    holdout = tmp_path / "hold.csv"
    holdout.write_text(
        "sec,split\n2018-12-01 09:00:01,holdout\n2018-12-01 09:00:03,train\n"
    )
    frame, audit = aggregate(
        "ldap",
        [member(tmp_path, "ldap.csv", data, **args)],
        historical=[prior],
        holdout=holdout,
    )
    assert list(frame.eligible) == [False, True]
    assert list(frame.n_flows) == [2, 1]
    assert audit["historical_identity_flows"] == audit["historical_second_flows"] == 1


@pytest.mark.parametrize("change", [{"fwd": "1.2"}, {"src": " "}, {"dur": -1}])
def test_malformed_fields_raise(tmp_path, change):
    path = member(tmp_path, "x.csv", [("a", "12:00:00", change)], date="2018-11-03")
    with pytest.raises(ValueError, match="malformed"):
        aggregate("nov", [path])


def test_sparse_prior_includes_only_previous_60_seconds():
    start = pd.Timestamp("2017-07-04 00:00:00")
    frame = pd.DataFrame(
        {
            "sec": [start + pd.Timedelta(seconds=i) for i in [0, 59, 60, 120]],
            "n_flows": [5] * 4,
            "eligible": True,
            "matched": False,
            "positive": False,
            "split": "blind",
        }
    )
    audit = mark_demand(frame, [5, 5], "blind")
    assert (
        frame.matched.tolist() == [False, False, True, True]
        and audit["matched_benign"] == 2
    )


def test_blind_lock_validates_band_and_source(tmp_path):
    import json
    from pathlib import Path

    import ddos_retrain_windows as windows

    out = tmp_path / "experiment"
    out.mkdir()
    paths = {
        "protocol_sha256": out / "protocol.json",
        "development_sha256": out / "development-windows.csv",
        "historical_sha256": tmp_path / "network-validation/ddos/windows.csv",
        "windows_source_sha256": Path(windows.__file__),
    }
    paths["historical_sha256"].parent.mkdir(parents=True)
    paths["historical_sha256"].write_text("historical fixture")
    paths["protocol_sha256"].write_text("{}")
    paths["development_sha256"].write_text(
        "cohort,split,positive,eligible,n_flows\nnov,train,True,True,10\n"
    )
    manifest = {k: windows.digest(v) for k, v in paths.items()}
    (out / "model-lock.json").write_text(json.dumps(manifest))
    report = {
        "windows_sha256": manifest["development_sha256"],
        "nov_positive_train_q10_q90": [10, 10],
    }
    (out / "development-windows.json").write_text(json.dumps(report))
    assert windows.locked_band(out) == [10, 10]
    report["nov_positive_train_q10_q90"] = [1, 10]
    (out / "development-windows.json").write_text(json.dumps(report))
    with pytest.raises(ValueError, match="training band"):
        windows.locked_band(out)
    manifest["windows_source_sha256"] = "invalid"
    (out / "model-lock.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Lock mismatch"):
        windows.locked_band(out)
