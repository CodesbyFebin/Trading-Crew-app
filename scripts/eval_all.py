"""Evaluate every dataset directory under research_data/ and write one combined report.

Usage: python scripts/eval_all.py [--root research_data] [--out reports/examples/ml-multisymbol-example.json]
Each dataset is verified against its manifest sha256 before it is read. The report holds the
walk-forward metrics and the cost-adjusted trading numbers for the model and the baselines.
"""
from __future__ import annotations

import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.datasets import load_dataset as load_verified_dataset  # noqa: E402
from crew.ml import evaluate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT / "research_data"))
    ap.add_argument("--out", default=str(ROOT / "reports" / "examples" / "ml-multisymbol-example.json"))
    ap.add_argument("--cost-bps", type=float, default=10.0)
    a = ap.parse_args(argv)
    out = {"schema": "crew-ml-multisymbol/v1", "cost_bps": a.cost_bps, "datasets": []}
    for d in sorted(Path(a.root).iterdir()):
        if not (d / "manifest.json").exists(): continue
        # bandit B615 is a false positive: crew.datasets.load_dataset reads a local JSONL file whose
        # sha256 is checked against its manifest; nothing is downloaded.
        rows, m = load_verified_dataset(d)  # nosec B615
        r = evaluate(rows, horizon=1, lookback=24, train_min=120, test_size=40, cost_bps=a.cost_bps).to_dict()
        out["datasets"].append({"dataset": d.name, "symbol": m["symbol"], "interval": m["interval"],
                                "rows": m["rows"], "sha256": m["sha256"], "qa": m["qa"],
                                "folds": len(r["folds"]), "pooled": r["pooled"],
                                "baselines": r["baselines"], "trading": r["trading"]})
        p = r["pooled"]
        print(f"{d.name:22s} n={p['n']} acc={p['accuracy']:.4f} ll={p['log_loss']:.4f} "
              f"majority_ll={r['baselines']['majority']['log_loss']:.4f} net={r['trading']['model']['net_return']:+.4f}")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
