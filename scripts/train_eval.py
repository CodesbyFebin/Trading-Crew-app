"""Run the leakage-free walk-forward evaluation on a dataset directory and write a JSON report.

Usage:
    python scripts/train_eval.py research_data/BTCUSDT-1h-2025-01 [--horizon 1] [--out reports/ml-walkforward-latest.json]

The report records the dataset sha256 (from its manifest), the parameters and the metrics of the
model and of the naive baselines. It is a measurement, not a claim: a model that does not beat the
baselines on out-of-sample folds has no demonstrated edge.
"""
from __future__ import annotations

import argparse, json, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.datasets import load_dataset as load_local_dataset  # noqa: E402
from crew.ml import FEATURE_NAMES, evaluate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _git_head() -> str:
    try: return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    except Exception: return ""


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset"); ap.add_argument("--horizon", type=int, default=1)
    ap.add_argument("--lookback", type=int, default=24); ap.add_argument("--train-min", type=int, default=120)
    ap.add_argument("--test-size", type=int, default=40); ap.add_argument("--embargo", type=int, default=None)
    ap.add_argument("--cost-bps", type=float, default=10.0)
    ap.add_argument("--out", default=str(ROOT / "reports" / "ml-walkforward-latest.json"))
    a = ap.parse_args(argv)
    # bandit B615 is a false positive here: crew.datasets.load_dataset reads a local JSONL file
    # whose sha256 is checked against its manifest; nothing is downloaded.
    rows, m = load_local_dataset(a.dataset)  # nosec B615
    res = evaluate(rows, horizon=a.horizon, lookback=a.lookback, train_min=a.train_min,
                   test_size=a.test_size, embargo=a.embargo, cost_bps=a.cost_bps)
    report = {"schema": "crew-ml-walkforward/v1", "dataset": {"path": a.dataset, "sha256": m["sha256"],
              "symbol": m["symbol"], "interval": m["interval"], "rows": m["rows"], "qa": m["qa"]},
              "params": {"horizon": a.horizon, "lookback": a.lookback, "train_min": a.train_min,
                         "test_size": a.test_size, "embargo": a.embargo if a.embargo is not None else a.horizon,
                         "cost_bps": a.cost_bps,
                         "features": list(FEATURE_NAMES), "model": "logistic regression (batch GD, L2=1.0, 400 epochs)"},
              "code_commit": _git_head(), **res.to_dict(),
              "note": "out-of-sample walk-forward metrics; compare with the naive baselines; no profitability claim"}
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True); out.write_text(json.dumps(report, indent=1))
    p = report["pooled"]
    print(f"folds {len(report['folds'])}  pooled n={p['n']}  accuracy={p['accuracy']:.4f}  "
          f"log_loss={p['log_loss']:.4f}  brier={p['brier']:.4f}  base_rate={p['base_rate']:.4f}")
    for name, b in report["baselines"].items():
        print(f"  baseline {name}: accuracy={b['accuracy']:.4f} log_loss={b['log_loss']:.4f}")
    print("wrote", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
