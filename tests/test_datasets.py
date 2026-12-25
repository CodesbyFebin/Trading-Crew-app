"""Dataset provenance: kline parsing, QA counters, manifest hashing, tamper refusal, paged fetch."""
import json

import pytest

from crew.datasets import (DatasetError, load_dataset, manifest, parse_klines, qa, rows_sha256,
                           write_dataset)
from scripts.fetch_binance_klines import fetch_range

H = 3_600_000


def _kline(t, o="100", h="101", l="99", c="100.5", v="10"):
    return [t, o, h, l, c, v, t + H - 1, "1000", 42, "5", "500", "0"]


def _rows(n=5, start=1_700_000_000_000):
    return parse_klines([_kline(start + i * H) for i in range(n)], "BTCUSDT", "1h")


def test_parse_klines_normalises_and_rejects_malformed():
    rows = _rows(3)
    assert rows[0]["symbol"] == "BTCUSDT" and rows[0]["interval"] == "1h" and rows[0]["open_time"] == 1_700_000_000_000
    assert rows[1]["open_time"] - rows[0]["open_time"] == H
    with pytest.raises(DatasetError):
        parse_klines([["not", "a", "kline"]], "BTCUSDT", "1h")
    with pytest.raises(DatasetError):
        parse_klines({"not": "a list"}, "BTCUSDT", "1h")


def test_qa_counts_duplicates_gaps_disorder_and_crossed_bars():
    rows = _rows(4)
    clean = qa(rows)
    assert clean["rows"] == 4 and clean["duplicates"] == 0 and clean["gaps"] == 0 and clean["out_of_order"] == 0
    bad = [rows[0], rows[0], rows[3], rows[1], dict(rows[2], high="1", low="2")]
    q = qa(bad)
    assert q["duplicates"] == 1 and q["gaps"] >= 1 and q["out_of_order"] == 1 and q["crossed_bars"] == 1


def test_manifest_hash_is_deterministic_and_detects_a_changed_row(tmp_path):
    rows = _rows(5)
    meta = {"source": "test", "symbol": "BTCUSDT", "interval": "1h"}
    write_dataset(tmp_path, rows, meta)
    loaded, m = load_dataset(tmp_path)
    assert loaded == rows and m["sha256"] == rows_sha256(rows) and m["rows"] == 5
    assert manifest(rows, **meta, fetched_at="x")["sha256"] == m["sha256"]     # fetched_at is not hashed
    (tmp_path / "klines.jsonl").write_text("\n".join(json.dumps(dict(r, close="999")) for r in rows) + "\n")
    with pytest.raises(DatasetError):
        load_dataset(tmp_path)                                   # rows changed under the manifest
    (tmp_path / "klines.jsonl").write_text("\n".join(json.dumps(r) for r in rows[:-1]) + "\n")
    with pytest.raises(DatasetError):
        load_dataset(tmp_path)                                   # row count changed


def test_paged_fetch_walks_the_range_without_network():
    start, end = 1_700_000_000_000, 1_700_000_000_000 + 5 * H
    calls = []
    def fake_page(symbol, interval, cursor, limit=1000):
        calls.append(cursor)
        return [_kline(t) for t in range(cursor, end, H)][:2]        # two bars per page
    rows = fetch_range("BTCUSDT", "1h", start, end, page=fake_page, sleep_s=0)
    assert [r["open_time"] for r in rows] == [start + i * H for i in range(5)]
    assert len(calls) == 3 and calls == [start, start + 2 * H, start + 4 * H]


def test_fetch_refuses_to_loop_when_pagination_does_not_advance():
    def stuck(symbol, interval, cursor, limit=1000): return [_kline(1_700_000_000_000)]
    with pytest.raises(ValueError):
        fetch_range("BTCUSDT", "1h", 1_700_000_000_000, 1_700_000_000_000 + 3 * H, page=stuck, sleep_s=0)
