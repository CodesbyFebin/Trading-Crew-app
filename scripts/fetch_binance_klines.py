"""Fetch Binance Spot public klines into a reproducible dataset directory.

Usage:
    python scripts/fetch_binance_klines.py --symbol BTCUSDT --interval 1h \
        --start 2025-01-01 --end 2025-02-01 --out datasets/BTCUSDT-1h

Writes <out>/klines.jsonl and <out>/manifest.json (sha256 of the canonical rows, row count, QA).
The public data host is the same one the read-only market feed uses; no API key is needed and no
account or order endpoint is touched. Run it where the network is open (this sandbox blocks it, so
the CI workflow .github/workflows/dataset.yml is the supported path).
"""
from __future__ import annotations

import argparse, json, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.datasets import parse_klines, write_dataset  # noqa: E402

PUBLIC_REST = "https://data-api.binance.vision"
INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def _ms(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)


def fetch_page(symbol: str, interval: str, start_ms: int, limit: int = 1000) -> list:
    url = f"{PUBLIC_REST}/api/v3/klines?" + urlencode(
        {"symbol": symbol, "interval": interval, "startTime": start_ms, "limit": limit})
    with urllib.request.urlopen(url, timeout=20) as response:  # nosec B310 - fixed https public host
        return json.loads(response.read())


def fetch_range(symbol: str, interval: str, start_ms: int, end_ms: int, *, page=fetch_page, sleep_s: float = 0.25) -> list[dict]:
    """Page through the public kline endpoint until end_ms. Deterministic; stops on an empty page."""
    rows, cursor = [], start_ms
    while cursor < end_ms:
        page_rows = page(symbol, interval, cursor)
        if not page_rows: break
        got = parse_klines(page_rows, symbol, interval)
        rows.extend(r for r in got if r["open_time"] < end_ms)
        last = int(got[-1]["open_time"])
        if last < cursor: raise ValueError("pagination did not advance; refusing to loop")
        cursor = last + INTERVAL_MS[interval]
        time.sleep(sleep_s)
    return rows


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT"); ap.add_argument("--interval", default="1h")
    ap.add_argument("--start", required=True, help="ISO date, UTC"); ap.add_argument("--end", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.interval not in INTERVAL_MS: print(f"interval must be one of {sorted(INTERVAL_MS)}"); return 2
    rows = fetch_range(a.symbol, a.interval, _ms(a.start), _ms(a.end))
    if not rows: print("no rows returned; nothing written"); return 1
    write_dataset(a.out, rows, {"source": PUBLIC_REST + "/api/v3/klines", "symbol": a.symbol, "interval": a.interval})
    print(f"wrote {len(rows)} rows to {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
