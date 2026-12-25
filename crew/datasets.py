"""Reproducible market datasets: validation, QA and a provenance manifest.

A dataset is a JSONL file of Binance Spot klines plus a manifest.json holding the canonical row
sha256, row count, time range and QA counters. `load_dataset()` recomputes the hash and refuses a
file whose rows no longer match the manifest, so a research result can always be traced to the
exact bytes that produced it. Nothing here invents data: an unreadable or malformed payload raises.
"""
from __future__ import annotations

import hashlib, json
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "crew-dataset/v1"
KLINE_FIELDS = ("open_time", "open", "high", "low", "close", "volume", "close_time",
                "trades", "taker_buy_base", "taker_buy_quote")
# Binance /api/v3/klines row: [openTime, open, high, low, close, volume, closeTime,
#                              quoteVolume, trades, takerBuyBase, takerBuyQuote, ignore]


class DatasetError(Exception):
    pass


def parse_klines(payload, symbol: str, interval: str) -> list[dict]:
    """Binance klines payload -> normalised rows. Malformed rows raise; nothing is silently fixed."""
    if not isinstance(payload, list): raise DatasetError("kline payload is not a list")
    rows = []
    for i, k in enumerate(payload):
        if not isinstance(k, (list, tuple)) or len(k) < 11: raise DatasetError(f"kline {i}: expected 12 columns")
        try:
            row = {"symbol": symbol, "interval": interval, "open_time": int(k[0]),
                   "open": str(k[1]), "high": str(k[2]), "low": str(k[3]), "close": str(k[4]),
                   "volume": str(k[5]), "close_time": int(k[6]), "quote_volume": str(k[7]),
                   "trades": int(k[8]), "taker_buy_base": str(k[9]), "taker_buy_quote": str(k[10])}
        except (TypeError, ValueError) as e: raise DatasetError(f"kline {i}: {e}") from None
        rows.append(row)
    return rows


def qa(rows: list[dict]) -> dict:
    """Counters a researcher needs before trusting the file: duplicates, gaps, ordering, crossed bars."""
    seen, dup, gaps, out_of_order, crossed, non_positive = set(), 0, 0, 0, 0, 0
    prev_t = None
    for r in rows:
        t = int(r["open_time"])
        if t in seen: dup += 1
        seen.add(t)
        if prev_t is not None:
            if t == prev_t: pass
            elif t < prev_t: out_of_order += 1
            elif t - prev_t > _interval_ms(r): gaps += 1
        prev_t = t
        if float(r["high"]) < float(r["low"]): crossed += 1
        if min(float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])) <= 0: non_positive += 1
    times = [int(r["open_time"]) for r in rows]
    return {"rows": len(rows), "duplicates": dup, "gaps": gaps, "out_of_order": out_of_order,
            "crossed_bars": crossed, "non_positive_prices": non_positive,
            "first_open_time": min(times) if times else None, "last_open_time": max(times) if times else None}


def _interval_ms(row: dict) -> int:
    """Bar length in ms from the row itself (close_time - open_time + 1), so a gap is measured per bar."""
    try: return max(1, int(row["close_time"]) - int(row["open_time"]) + 1)
    except (KeyError, TypeError, ValueError): return 1


def rows_sha256(rows: list[dict]) -> str:
    blob = "\n".join(json.dumps(r, sort_keys=True, separators=(",", ":")) for r in rows)
    return hashlib.sha256(blob.encode()).hexdigest()


def manifest(rows: list[dict], *, source: str, symbol: str, interval: str, fetched_at: str | None = None) -> dict:
    return {"schema": SCHEMA, "source": source, "symbol": symbol, "interval": interval,
            "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
            "rows": len(rows), "sha256": rows_sha256(rows), "qa": qa(rows),
            "columns": list(KLINE_FIELDS)}


def write_dataset(out_dir: str | Path, rows: list[dict], meta: dict) -> Path:
    d = Path(out_dir); d.mkdir(parents=True, exist_ok=True)
    with (d / "klines.jsonl").open("w") as f:
        for r in rows: f.write(json.dumps(r, sort_keys=True) + "\n")
    (d / "manifest.json").write_text(json.dumps(manifest(rows, **meta), indent=1, sort_keys=True))
    return d


def load_dataset(out_dir: str | Path) -> tuple[list[dict], dict]:
    """Read a dataset and refuse it when the rows no longer match the manifest's sha256 or count."""
    d = Path(out_dir)
    try:
        rows = [json.loads(line) for line in (d / "klines.jsonl").read_text().splitlines() if line.strip()]
        m = json.loads((d / "manifest.json").read_text())
    except (OSError, json.JSONDecodeError) as e: raise DatasetError(f"cannot read dataset: {e}") from None
    if m.get("schema") != SCHEMA: raise DatasetError(f"unknown dataset schema {m.get('schema')!r}")
    if m.get("rows") != len(rows): raise DatasetError(f"row count {len(rows)} != manifest {m.get('rows')}")
    if m.get("sha256") != rows_sha256(rows): raise DatasetError("dataset sha256 does not match the manifest")
    return rows, m
