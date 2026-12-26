"""Backup, verification and restore of the append-only SQLite store."""
from decimal import Decimal as D

import pytest

from crew.store import SQLiteStore
from scripts import backup_db


def _store(path):
    s = SQLiteStore(str(path))
    s.append_ledger("PAPER", "t1", "BUY", D("-10"), D("0.01"), "entry")
    s.audit("test", "seed", "row")
    s.append_receipt({"ts": "2026-01-01T00:00:00+00:00", "receipt_id": "r1", "schema": "crew-proof/v1"})
    s.append_order_event("c1", "submit", {"symbol": "BTCUSDT"}, None)
    return s


def test_backup_verifies_and_restores_the_same_rows(tmp_path):
    src = tmp_path / "store.db"; original = _store(src)
    out = tmp_path / "backup"
    backup_db.backup(src, out)
    res = backup_db.verify(out)
    assert res["ok"] and res["rows"]["ledger"] == 1 and res["rows"]["receipts"] == 1
    target = tmp_path / "restored.db"
    backup_db.restore(out, target)
    restored = SQLiteStore(str(target))          # a new run id; the backup's rows keep the original one
    assert restored.net_pnl("PAPER") == D(0)                       # rows() is run-scoped
    assert len(restored.rows("ledger", run_id=original.run_id)) == 1
    assert sum(D(r[5]) - D(r[6]) for r in restored.rows("ledger", run_id=original.run_id)) == D("-10.01")
    assert len(restored.rows("audit_log", run_id=original.run_id)) == 1
    assert len(restored.receipts()) == 1 and len(restored.order_events()) == 1
    with pytest.raises(FileExistsError):
        backup_db.restore(out, target)                      # never overwrite an existing database


def test_verify_detects_a_tampered_backup_and_restore_refuses_it(tmp_path):
    src = tmp_path / "store.db"; original = _store(src)
    out = tmp_path / "backup"; backup_db.backup(src, out)
    f = out / "store.sqlite"
    b = bytearray(f.read_bytes()); b[-1] ^= 0xFF; f.write_bytes(bytes(b))
    res = backup_db.verify(out)
    assert not res["ok"] and res["errors"]
    with pytest.raises(ValueError):
        backup_db.restore(out, tmp_path / "restored.db")
