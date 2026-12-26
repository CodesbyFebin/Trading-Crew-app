"""Independently derived promotion evidence (never caller-supplied).

Every field of the promotion Stats is recomputed from artefacts this process can re-read: the
append-only ledger in the store, the D4 run result and its provenance, the drill report and the
walk-forward backtest report on disk. A field that cannot be derived keeps its fail-closed default
(None / False / 0), so "unknown" stays a denial. The returned record carries a digest so an owner
approval and the promotion attempt can be bound to the exact same evidence.
"""
from __future__ import annotations
import hashlib, json
from decimal import Decimal, InvalidOperation

from .modes import Stats

NOTE = ("recomputed from the append-only ledger, the D4 result, the drill report and the backtest report; "
        "caller-supplied numbers are never used")


def _sha(obj) -> str | None:
    """sha256 of the report the derivation read, so the evidence can be re-derived and compared."""
    if not obj: return None
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _dec(v):
    if v is None: return None
    try: d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError): return None
    return d if d.is_finite() else None


def paper_days(store) -> int:
    """Count of distinct UTC days that carry at least one PAPER ledger row in this store's run."""
    if store is None: return 0
    days = set()
    for r in store.rows("ledger"):
        if r[2] != "PAPER": continue
        ts = str(r[1] or "")
        if len(ts) >= 10: days.add(ts[:10])
    return len(days)


def kill_drills_passed(drills) -> bool:
    return bool(drills) and all(isinstance(v, dict) and v.get("passed") is True for v in drills.values())


def _backtest_oos(backtests) -> tuple[Decimal | None, bool]:
    """Out-of-sample (HOLDOUT) net PnL and calibration flag from a walk-forward report.
    Only a report that declares independently verified historical data yields a value at all."""
    if not isinstance(backtests, dict): return None, False
    if (backtests.get("provenance") or {}).get("verified_historical") is not True: return None, False
    best = None
    for v in backtests.get("variants") or []:
        for fold in (v or {}).get("folds") or []:
            if fold.get("window") != "HOLDOUT": continue
            x = _dec(fold.get("net_pnl_after_costs"))
            if x is not None and (best is None or x > best): best = x
    return best, backtests.get("calibration_ok") is True


def derive_stats(store=None, result=None, drills=None, backtests=None) -> tuple[Stats, dict]:
    d4 = (result or {}).get("D4") or {}
    days = paper_days(store)
    try: trips = int(d4.get("round_trips") or 0)
    except (TypeError, ValueError): trips = 0
    net = None
    if store is not None:
        try: net = _dec(store.net_pnl("PAPER"))
        except Exception: net = None
    expectancy = (net / trips) if (net is not None and trips > 0) else None
    drift = _dec(d4.get("reconciliation_drift"))
    oos, calibration = _backtest_oos(backtests)
    stats = Stats(oos_net_expectancy=oos, calibration_ok=calibration, paper_days=days,
                  paper_net_expectancy=expectancy, reconciliation_drift=drift,
                  kill_drill_passed=kill_drills_passed(drills), live_days=0, slippage_within_model=False)
    derived = {"ledger_run_id": getattr(store, "run_id", None), "paper_days": days,
               "source_sha256": {"drills": _sha(drills), "backtests": _sha(backtests)},
               "paper_net_pnl": None if net is None else str(net), "paper_round_trips": trips,
               "paper_net_expectancy_per_round_trip": None if expectancy is None else str(expectancy),
               "reconciliation_drift": None if drift is None else str(drift),
               "kill_drills_passed": stats.kill_drill_passed,
               "oos_net_expectancy": None if oos is None else str(oos), "calibration_ok": calibration,
               "live_days": 0, "slippage_within_model": False}
    digest = "sha256:" + hashlib.sha256(json.dumps(derived, sort_keys=True, default=str).encode()).hexdigest()
    return stats, {"derived_from": derived, "digest": digest, "note": NOTE}
