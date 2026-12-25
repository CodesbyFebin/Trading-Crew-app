import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pytest

from crew.proof import KeyRing, ReceiptLog, generate_keypair, make_checkpoint, verify_chain, ProofError
from crew.store import SQLiteStore, PostgresStore

FIELDS = dict(execution_mode="PAPER", strategy_version="test", market_data_hash="m", policy_hash="p", risk_decision="APPROVED")

@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_concurrent_receipt_append(tmp_path, backend):
    if backend == "postgres":
        url = os.getenv("TEST_DATABASE_URL")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
        factory = lambda: PostgresStore(url)
    else:
        factory = lambda: SQLiteStore(str(tmp_path / "receipt.db"))
    store = factory()
    priv, pub = generate_keypair()
    ring = KeyRing({"concurrency": pub})
    barrier = Barrier(6)
    def append(_):
        log = ReceiptLog(factory(), ring, priv, "concurrency")
        barrier.wait(timeout=30)
        return log.append(**FIELDS)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(append, range(6)))
    log = ReceiptLog(store, ring, priv, "concurrency")
    assert len({r["receipt_id"] for r in results}) == 6
    assert log.verify()["ok"]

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
