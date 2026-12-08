import json

import joblib
import numpy as np
import pandas as pd
import pytest
from sklearn.metrics import average_precision_score
from threadpoolctl import threadpool_limits

import ddos_refine_train as tr


def protocol():
    return json.loads(tr.PROTOCOL.read_text())


def sample():
    rows = []
    cfg = protocol()
    sources = {
        "nov": [False, True],
        "monday": [False],
        "ldap": [True],
        "friday": [True, False],
        "tuesday": [False],
    }
    rng = np.random.default_rng(42)
    for cohort, labels in sources.items():
        i = 0
        for split in ("train", "tune"):
            if split == "train" and cohort in ("ldap", "tuesday"):
                continue
            for pos in labels:
                for _ in range(40):
                    values = rng.normal(2 * pos, 1, len(cfg["features"]))
                    rows.append(
                        dict(
                            sec=i,
                            cohort=cohort,
                            split=split,
                            positive=pos,
                            eligible=True,
                            matched=not pos and cohort in ("monday", "tuesday"),
                            **dict(zip(cfg["features"], values)),
                        )
                    )
                    i += 1
    return pd.DataFrame(rows)


def test_caps_ties_and_no_alert():
    groups = {"a_positive": np.arange(80) < 40, "b_negative": np.arange(80) >= 40}
    score = np.r_[np.full(20, 0.8), np.full(20, 0.3), np.full(2, 0.8), np.full(38, 0.3)]
    result = tr.operating_point(score, groups)
    assert result["threshold"] == 0.8 and result["worst_fpr"] == 0.05
    score[-1] = 0.8
    assert tr.operating_point(score, groups)["threshold"] == np.nextafter(0.8, np.inf)


def test_parsimony():
    def row(hit, stage, layout="original"):
        return {
            "layout": layout,
            "shape": "compact",
            "stage": stage,
            "groups": {
                "a_positive": {"tp": hit, "n": 100},
                "b_negative": {"fp": 0, "n": 100},
            },
        }

    cfg = protocol()
    assert tr.select([row(76, 10), row(75, 5), row(74, 1)], cfg)["stage"] == 5
    assert tr.select([row(75, 10), row(74, 1)], cfg)["stage"] == 10
    assert tr.select([row(71, 10), row(70, 1)], cfg)["stage"] == 1


def test_weights_and_metrics():
    frame = pd.DataFrame(
        {
            "positive": [False, False, False, True, True],
            "cohort": ["a", "b", "b", "c", "d"],
        }
    )
    weights = tr.weights(frame)
    np.testing.assert_allclose(weights, [1.25, 0.625, 0.625, 1.25, 1.25])
    scores = np.array([0.1, 0.2, 0.3, 0.8, 0.9])
    result = tr.metrics(frame, scores, weights)
    assert result["balanced_log_loss"] == pytest.approx(
        np.average(-np.log([0.9, 0.8, 0.7, 0.8, 0.9]), weights=weights)
    )
    assert result["pooled_ap"] == average_precision_score(frame.positive, scores)


def test_refits_and_serialization(tmp_path):
    data = sample()
    cfg = protocol()
    cfg["stages"] = [1, 100]
    with (tmp_path / "log").open("w") as log, threadpool_limits(1):
        summary, bundle = tr.study(data, cfg, log, tmp_path)
    logged = [json.loads(s) for s in (tmp_path / "log").read_text().splitlines()]
    assert len(logged) == 16 and logged == summary["checkpoints"]
    assert summary["refit"]["probabilities_equal"] and set(summary["sensitivity"]) == {
        "7",
        "73",
    }
    joblib.dump(bundle, tmp_path / "bundle")
    models = joblib.load(tmp_path / "bundle")
    for model in [models["winner"], *models["controls"].values()]:
        assert model["model"].n_iter_ == model["stage"]
    assert set(models["controls"]) == set(cfg["training_layouts"])
    assert all(r["elapsed_seconds"] >= r["step_seconds"] > 0 for r in logged)


def test_heldout_guard_and_stale_output(tmp_path):
    data = sample()
    data.loc[0, "cohort"] = "feb21"
    path = tmp_path / "development-windows.csv"
    data.to_csv(path, index=False)
    with pytest.raises(ValueError, match="source or split"):
        tr.read_dev(path, protocol())
    (tmp_path / "training-log.jsonl").touch()
    with pytest.raises(FileExistsError):
        tr.run(tmp_path)
