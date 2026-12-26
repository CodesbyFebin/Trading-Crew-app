"""Walk-forward evaluation must be causal (no lookahead), deterministic and honest about baselines."""
import numpy as np
import pytest

from crew.datasets import load_dataset
from crew.ml import build_dataset, evaluate, fit_logistic, metrics, walk_forward

DATA = "research_data/BTCUSDT-1h-2025-01"


def _rows(n=200, seed=7):
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.01, n))
    return [{"open_time": i, "close": f"{close[i]:.6f}", "open": f"{close[i]:.6f}", "high": f"{close[i]:.6f}",
             "low": f"{close[i]:.6f}", "volume": f"{1000 + rng.integers(0, 500)}"} for i in range(n)]


def test_features_use_only_past_bars():
    rows = _rows(150)
    X_full, y_full, idx_full = build_dataset(rows, horizon=1, lookback=24)
    cut = 100
    X_cut, y_cut, idx_cut = build_dataset(rows[:cut], horizon=1, lookback=24)
    keep = idx_cut < cut - 1                                     # rows whose label is known inside the cut
    assert keep.any()
    np.testing.assert_allclose(X_cut[keep], X_full[np.isin(idx_full, idx_cut[keep])], rtol=0, atol=1e-12)
    np.testing.assert_array_equal(y_cut[keep], y_full[np.isin(idx_full, idx_cut[keep])])


def test_label_is_the_future_close_direction():
    rows = _rows(80)
    X, y, idx = build_dataset(rows, horizon=3, lookback=24)
    for k in range(len(y)):
        assert y[k] == (1 if float(rows[idx[k] + 3]["close"]) > float(rows[idx[k]]["close"]) else 0)
    assert idx.max() == len(rows) - 1 - 3                       # nothing is labelled without a known future


def test_walk_forward_folds_never_overlap_and_always_look_forward():
    folds = walk_forward(300, train_min=100, test_size=40, embargo=3)
    assert len(folds) == 4
    prev_end = -1
    for tr, te in folds:
        assert tr[0] == 0 and tr[-1] < te[0]
        assert te[0] - tr[-1] - 1 >= 3                          # embargo of 3 samples
        assert len(te) == 40 and te[0] > prev_end
        prev_end = te[-1]
    assert folds[-1][1][-1] == 262                             # the last full window inside 300 samples
    assert len(folds[-1][0]) > len(folds[0][0])                 # expanding training window
    assert walk_forward(50, train_min=100, test_size=40) == []


def test_training_is_deterministic_and_uses_train_statistics_only():
    rows = _rows(400)
    X, y, _ = build_dataset(rows)
    a = fit_logistic(X[:200], y[:200]); b = fit_logistic(X[:200], y[:200])
    np.testing.assert_array_equal(a.w, b.w)
    assert a.b == b.b
    r1 = evaluate(rows, train_min=120, test_size=40).to_dict()
    r2 = evaluate(rows, train_min=120, test_size=40).to_dict()
    assert r1 == r2


def test_metrics_are_computed_from_the_confusion_and_probabilities():
    m = metrics(np.array([1, 0, 1, 0]), np.array([0.9, 0.2, 0.6, 0.4]))
    assert m["accuracy"] == 1.0 and m["base_rate"] == 0.5 and m["brier"] == pytest.approx((0.01 + 0.04 + 0.16 + 0.16) / 4)
    assert m["log_loss"] == pytest.approx(-(np.log(0.9) + np.log(0.8) + np.log(0.6) + np.log(0.6)) / 4)


def test_real_dataset_walk_forward_runs_and_reports_baselines():
    rows, manifest = load_dataset(DATA)
    res = evaluate(rows, horizon=1, lookback=24, train_min=120, test_size=40).to_dict()
    assert len(res["folds"]) >= 10 and res["pooled"]["n"] == sum(f["test_samples"] for f in res["folds"])
    assert 0.0 <= res["pooled"]["accuracy"] <= 1.0
    assert set(res["baselines"]) == {"always_up", "majority", "previous_direction"}
    assert all(f["test_start_bar"] > f["train_samples"] for f in res["folds"])
    assert manifest["rows"] == len(rows)


def test_rejects_short_embargo_and_overlapping_windows():
    rows = _rows(400)
    with pytest.raises(ValueError):
        evaluate(rows, horizon=3, embargo=1)
    with pytest.raises(ValueError):
        evaluate(rows, test_size=40, step=20)
    X, y, _ = build_dataset(rows)
    folds = walk_forward(len(y))
    expected = metrics(np.concatenate([y[te] for tr, te in folds]),
                       np.concatenate([np.full(len(te), y[tr].mean()) for tr, te in folds]))
    assert evaluate(rows).baselines["majority"] == expected


def test_trading_metrics_charge_cost_on_every_position_change():
    from crew.ml import trading_metrics
    r = np.array([0.01, -0.01, 0.02])
    p = np.array([0.9, 0.1, 0.9])            # long, flat, long -> 3 changes from the initial flat state
    m = trading_metrics(p, r, cost_bps=10)
    assert m["trades"] == 3 and m["cost_paid"] == pytest.approx(0.003)
    assert m["gross_return"] == pytest.approx(0.01 + 0.02)
    assert m["net_return"] == pytest.approx(0.03 - 0.003)
    assert m["buy_and_hold"] == pytest.approx(0.01 - 0.01 + 0.02)
    assert trading_metrics(p, r, cost_bps=0)["net_return"] == pytest.approx(0.03)


def test_evaluate_reports_cost_adjusted_trading_for_model_and_baselines():
    rows = _rows(400)
    d = evaluate(rows, train_min=120, test_size=40, cost_bps=5).to_dict()
    assert set(d["trading"]) == {"model", "previous_direction", "majority"}
    for m in d["trading"].values():
        assert m["cost_bps"] == 5 and m["net_return"] <= m["gross_return"]
        assert m["bars"] == d["pooled"]["n"]
