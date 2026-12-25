import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pytest

from crew.proof import KeyRing, ReceiptLog, generate_keypair, make_checkpoint, verify_chain, ProofError
from crew.store import SQLiteStore, PostgresStore

FIELDS = dict(execution_mode="PAPER", strategy_version="test", market_data_hash="m", policy_hash="p", risk_decision="APPROVED")

@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_concurrent_receipt_append(tmp_path, backend, request):
    if backend == "postgres":
        url = os.getenv("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
        import uuid
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        schema = "receipt_" + uuid.uuid4().hex
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        def cleanup():
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        request.addfinalizer(cleanup)
        isolated = make_conninfo(url, options="-csearch_path=" + schema)
        factory = lambda: PostgresStore(isolated)
    else:
        factory = lambda: SQLiteStore(str(tmp_path / "receipt.db"))
    store = factory()
    priv, pub = generate_keypair()
    ring = KeyRing({"concurrency": pub})
    barrier = Barrier(6)
    def append(_):
        worker = factory()
        try:
            log = ReceiptLog(worker, ring, priv, "concurrency")
            barrier.wait(timeout=30)
            return log.append(**FIELDS)
        finally:
            worker.db.close()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(append, range(6)))
    log = ReceiptLog(store, ring, priv, "concurrency")
    assert len({r["receipt_id"] for r in results}) == 6
    assert log.verify()["ok"]
    store.db.close()

def test_empty_independent_checkpoint_and_wrong_key():
    priv, pub = generate_keypair()
    anchor_priv, anchor_pub = generate_keypair()
    ring = KeyRing({"receipt": pub})
    anchors = KeyRing({"anchor": anchor_pub})
    cp = make_checkpoint([], anchor_priv, "anchor")
    assert verify_chain([], ring, cp, anchors)["ok"]
    assert not verify_chain([], ring, cp)["ok"]
    with pytest.raises(ProofError):
        ReceiptLog(SQLiteStore(), ring, anchor_priv, "receipt")
    log = ReceiptLog(SQLiteStore(), ring, priv, "receipt")
    log.append(**FIELDS)
    assert verify_chain(log.receipts(), ring, cp, anchors)["ok"]
    ring.retire("receipt")
    with pytest.raises(ProofError):
        log.append(**FIELDS)
