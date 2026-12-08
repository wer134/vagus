import pandas as pd
import pytest

from ddos_refine_evaluate import outcomes, validate_windows

DATES = {"feb20": "2018-02-20", "feb21": "2018-02-21", "thursday": "2017-07-06"}
LIMITS = {
    "feb20_http_recall_min": 0.75,
    "feb21_hoic_recall_min": 0.75,
    "thursday_high_fpr_max": 0.05,
    "min_seconds_each": 30,
}


def fixture():
    parts = []
    for cohort, day in DATES.items():
        i = pd.Series(range(50))
        pos = (i < 40) & (cohort != "thursday")
        normal = (i >= 40) if cohort != "thursday" else i < 45
        matched = normal if cohort != "thursday" else i < 40
        parts.append(
            pd.DataFrame(
                {
                    "sec": pd.date_range(day, periods=len(i), freq="s"),
                    "cohort": cohort,
                    "positive": pos,
                    "benign": normal,
                    "matched": matched,
                    "alert": (i < 30) if cohort != "thursday" else (i < 2) | (i >= 40),
                }
            )
        )
    return pd.concat(parts, ignore_index=True)


def test_inclusive_gates_and_clean_mask():
    frame = fixture()
    validate_windows(frame, DATES)
    output = outcomes(frame, "alert", LIMITS)
    assert output["overall"] == "pass"
    assert output["primary"]["feb21_hoic_recall"]["alarms"] == 30
    thurs = output["primary"]["thursday_high_fpr"]
    assert (thurs["alarms"], thurs["seconds"]) == (2, 40)
    assert output["by_day"]["thursday"]["benign"]["alarms"] == 7
    frame.loc[50, "alert"] = False
    assert outcomes(frame, "alert", LIMITS)["overall"] == "fail"
    frame.loc[50:80, "positive"] = False
    assert outcomes(frame, "alert", LIMITS)["overall"] == "insufficient"


def test_validate_disjoint_masks_and_reserved_dates():
    frame = fixture()
    frame.loc[0, "benign"] = True
    with pytest.raises(ValueError):
        validate_windows(frame, DATES)
    frame = fixture()
    frame.loc[100, "sec"] = pd.Timestamp("2017-07-04")
    with pytest.raises(ValueError):
        validate_windows(frame, DATES)
    frame = fixture()
    frame.loc[48, "matched"] = True
    frame.loc[48, "benign"] = False
    with pytest.raises(ValueError):
        validate_windows(frame, DATES)
