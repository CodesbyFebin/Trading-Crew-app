"""Leakage-free walk-forward evaluation of a reproducible direction model on a kline dataset.

Everything here is deterministic (numpy with a fixed seed) and causal: a feature row at bar i is
computed only from bars <= i, the label looks h bars ahead, and every test window starts after the
training window plus an embargo of h bars so no training label can see a test bar.

The model is deliberately small (logistic regression on six features, trained by gradient descent).
It exists to be a baseline that can be beaten or not — not evidence of an edge. Metrics are
reported next to naive baselines (always up, majority class, previous-direction momentum).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

FEATURE_NAMES = ("ret_1", "ret_4", "ret_24", "vol_24", "ema_gap", "volume_z")


def _ema(x: np.ndarray, n: int) -> np.ndarray:
    a = 2.0 / (n + 1.0)
    out = np.empty_like(x); out[0] = x[0]
    for i in range(1, len(x)): out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def build_dataset(rows: list[dict], *, horizon: int = 1, lookback: int = 24) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (X, y, index) for bars with enough history and a known future label.
    X[i] uses bars <= index[i]; y[i] = 1 when close[index[i] + horizon] > close[index[i]]."""
    if horizon < 1 or lookback < 4: raise ValueError("invalid horizon or lookback")
    close = np.array([float(r["close"]) for r in rows], dtype=float)
    volume = np.array([float(r["volume"]) for r in rows], dtype=float)
    n = len(close)
    if n < lookback + horizon + 2: raise ValueError("dataset is too short for the requested lookback and horizon")
    ret = np.zeros(n); ret[1:] = close[1:] / close[:-1] - 1.0
    ema12, ema26 = _ema(close, 12), _ema(close, 26)
    X, y, idx = [], [], []
    logv = np.log(np.maximum(volume, 1e-12))
    for i in range(max(lookback, 25), n - horizon):
        w = ret[i - lookback + 1: i + 1]
        lv = logv[i - lookback + 1: i + 1]
        X.append([ret[i], close[i] / close[i - 4] - 1.0, close[i] / close[i - lookback] - 1.0,
                  float(w.std()), float((ema12[i] - ema26[i]) / ema26[i]),
                  float((logv[i] - lv.mean()) / max(lv.std(), 1e-12))])
        y.append(1 if close[i + horizon] > close[i] else 0)
        idx.append(i)
    return np.array(X, dtype=float), np.array(y, dtype=int), np.array(idx, dtype=int)


def walk_forward(n: int, *, train_min: int = 120, test_size: int = 40, step: int | None = None,
                 embargo: int = 1) -> list[tuple[np.ndarray, np.ndarray]]:
    """Expanding-window folds: train [0, t), embargo `embargo` samples, test [t+embargo, t+embargo+test_size).
    A fold is emitted only when its test window is full. Training data always precedes the test data."""
    if train_min <= 0 or test_size <= 0 or embargo < 0: raise ValueError("invalid walk-forward parameters")
    step = test_size if step is None else step
    if step < test_size: raise ValueError("overlapping test windows are not allowed")
    folds = []
    t = train_min
    while t + embargo + test_size <= n:
        folds.append((np.arange(0, t), np.arange(t + embargo, t + embargo + test_size)))
        t += step
    return folds


def _standardise(X_train: np.ndarray, X_test: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mu, sd = X_train.mean(axis=0), X_train.std(axis=0)
    sd = np.where(sd < 1e-12, 1.0, sd)                  # train statistics only: no leakage from test
    return (X_train - mu) / sd, (X_test - mu) / sd


@dataclass
class Fit:
    w: np.ndarray; b: float

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        z = np.clip(X @ self.w + self.b, -30, 30)
        return 1.0 / (1.0 + np.exp(-z))


def fit_logistic(X: np.ndarray, y: np.ndarray, *, l2: float = 1.0, lr: float = 0.1, epochs: int = 400) -> Fit:
    """Batch gradient descent on the L2-regularised log loss. Deterministic: no randomness at all."""
    n, d = X.shape
    w, b = np.zeros(d), 0.0
    for _ in range(epochs):
        p = 1.0 / (1.0 + np.exp(-np.clip(X @ w + b, -30, 30)))
        g = p - y
        w -= lr * (X.T @ g / n + l2 * w / n)
        b -= lr * float(g.mean())
    return Fit(w, b)


def metrics(y: np.ndarray, p: np.ndarray) -> dict:
    p = np.clip(np.asarray(p, dtype=float), 1e-12, 1 - 1e-12)
    y = np.asarray(y, dtype=float)
    return {"n": int(len(y)), "accuracy": float(((p >= 0.5) == y).mean()),
            "log_loss": float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()),
            "brier": float(((p - y) ** 2).mean()), "base_rate": float(y.mean())}


def baselines(y: np.ndarray, last_ret_sign: np.ndarray) -> dict:
    """Naive references the model has to beat: always up, majority class, previous direction."""
    return {"always_up": metrics(y, np.ones(len(y))),
            "majority": metrics(y, np.full(len(y), float(y.mean()))),
            "previous_direction": metrics(y, (last_ret_sign > 0).astype(float))}


def trading_metrics(prob: np.ndarray, fwd_returns: np.ndarray, *, cost_bps: float = 10.0,
                    threshold: float = 0.5) -> dict:
    """Long-only rule priced on the same out-of-sample bars: hold when p >= threshold, flat otherwise,
    rebalancing every bar and paying cost_bps on every position change. Gross and net are both reported
    so the cost assumption is visible; buy-and-hold is the reference."""
    p = np.asarray(prob, dtype=float)
    r = np.asarray(fwd_returns, dtype=float)
    pos = (p >= threshold).astype(float)
    prev = np.concatenate([[0.0], pos[:-1]])
    turnover = np.abs(pos - prev)
    cost = turnover * (cost_bps / 10_000.0)
    gross = float((pos * r).sum())
    net = float((pos * r).sum() - cost.sum())
    return {"bars": int(len(r)), "exposure": float(pos.mean()), "trades": int(turnover.sum()),
            "cost_bps": float(cost_bps), "cost_paid": float(cost.sum()),
            "gross_return": gross, "net_return": net, "buy_and_hold": float(r.sum())}


@dataclass
class WalkForwardResult:
    folds: list[dict] = field(default_factory=list)
    pooled: dict = field(default_factory=dict)
    baselines: dict = field(default_factory=dict)
    trading: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"folds": self.folds, "pooled": self.pooled, "baselines": self.baselines, "trading": self.trading}


def evaluate(rows: list[dict], *, horizon: int = 1, lookback: int = 24, train_min: int = 120,
             test_size: int = 40, step: int | None = None, embargo: int | None = None,
             cost_bps: float = 10.0) -> WalkForwardResult:
    if embargo is not None and embargo < horizon: raise ValueError("embargo must cover label horizon")
    X, y, idx = build_dataset(rows, horizon=horizon, lookback=lookback)
    folds = walk_forward(len(y), train_min=train_min, test_size=test_size, step=step,
                         embargo=horizon if embargo is None else embargo)
    if not folds: raise ValueError("not enough samples for a walk-forward evaluation")
    res, all_y, all_p, all_prev, all_majority = WalkForwardResult(), [], [], [], []
    for k, (tr, te) in enumerate(folds):
        Xtr, Xte = _standardise(X[tr], X[te])
        fit = fit_logistic(Xtr, y[tr])
        p = fit.predict_proba(Xte)
        m = metrics(y[te], p)
        res.folds.append({"fold": k, "train": [int(tr[0]), int(tr[-1])], "test": [int(te[0]), int(te[-1])],
                          "test_start_bar": int(idx[te[0]]), "test_end_bar": int(idx[te[-1]]),
                          "train_samples": int(len(tr)), "test_samples": int(len(te)), **m})
        all_y.append(y[te]); all_p.append(p); all_prev.append(X[te][:, 0]); all_majority.append(np.full(len(te), float(y[tr].mean())))
    res.pooled = metrics(np.concatenate(all_y), np.concatenate(all_p))
    res.baselines = baselines(np.concatenate(all_y), np.concatenate(all_prev))
    res.baselines["majority"] = metrics(np.concatenate(all_y), np.concatenate(all_majority))
    close = np.array([float(r["close"]) for r in rows], dtype=float)
    fwd = np.array([close[i + horizon] / close[i] - 1.0 for i in idx], dtype=float)
    te_all = np.concatenate([f[1] for f in folds])
    p_all, prev_all, maj_all = np.concatenate(all_p), np.concatenate(all_prev), np.concatenate(all_majority)
    res.trading = {"model": trading_metrics(p_all, fwd[te_all], cost_bps=cost_bps),
                   "previous_direction": trading_metrics((prev_all > 0).astype(float), fwd[te_all], cost_bps=cost_bps),
                   "majority": trading_metrics(maj_all, fwd[te_all], cost_bps=cost_bps)}
    return res
