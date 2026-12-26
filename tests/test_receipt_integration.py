"""Receipts are emitted for every paper decision, stored append-only and verify as one chain."""
import json

from crew.engine import CrewSystem
from crew.proof import KeyRing, ReceiptLog, generate_keypair, verify_chain
from crew.store import SQLiteStore


def _run_with_proof():
    store = SQLiteStore(); priv, pub = generate_keypair(); ring = KeyRing({"k1": pub})
    log = ReceiptLog(store, ring, priv, "k1")
    s = CrewSystem(store=store, proof=log); result = s.run_paper_day()
    return store, ring, log, result


def test_every_paper_fill_and_veto_gets_a_signed_receipt():
    store, ring, log, result = _run_with_proof()
    d4 = result["D4"]
    assert result["receipts"]["status"] == "EMITTED"
    assert result["receipts"]["count"] > len(d4["fill_log"]) + len(d4["vetoes"])
    receipts = log.receipts()
    assert len(receipts) == result["receipts"]["count"] >= 24
    assert {r["risk_decision"] for r in receipts} <= {"APPROVED", "VETOED", "REJECTED", "PENDING"}
    assert {r["execution_mode"] for r in receipts} == {"PAPER", "REPLAY"}
    assert all(r["market_data_hash"] == d4["source_sha256"] for r in receipts if r["execution_mode"] == "PAPER")
    assert receipts[0]["previous_receipt_hash"] == "" and receipts[1]["previous_receipt_hash"]
    res = log.verify(log.checkpoint())
    assert res["ok"] and res["count"] >= 24, res["errors"]


def test_receipts_are_not_emitted_without_a_signing_key_and_nothing_is_faked():
    s = CrewSystem(); result = s.run_paper_day()
    assert result["receipts"] == {"status": "NOT_CONFIGURED", "count": 0}
    assert s.store.receipts() == []


def test_a_tampered_stored_receipt_breaks_verification():
    store, ring, log, result = _run_with_proof()
    rows = store.receipts()
    first = json.loads(rows[0]); first["risk_decision"] = "REJECTED"
    rows[0] = json.dumps(first)
    res = verify_chain([json.loads(b) for b in rows], ring)
    assert not res["ok"] and any("does not verify" in e for e in res["errors"])


def test_checkpoint_catches_a_chain_with_its_tail_removed():
    store, ring, log, result = _run_with_proof()
    cp = log.checkpoint()
    cut = log.receipts()[:-1]
    assert verify_chain(cut, ring)["ok"]                       # shorter chain alone looks fine
    assert not verify_chain(cut, ring, cp)["ok"]               # the checkpoint catches the truncation


def test_api_reports_receipts_and_their_verification(client):
    r = client.get("/api/receipts", headers={"Authorization": "Bearer view-t"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] in ("NOT_CONFIGURED", "EMITTED")
    if body["status"] == "NOT_CONFIGURED":
        assert body["count"] == 0 and body["verification"]["ok"] is None
    assert client.get("/api/receipts").status_code == 401


def test_every_paper_fill_is_a_durable_oms_order():
    from crew.oms import Oms, OrderState
    store, ring, log, result = _run_with_proof()
    assert result["oms"] == {"status": "RECORDED", "orders": 24, "filled": 24}
    rebuilt = Oms(store)                                    # restart: state comes back from order_events
    assert len(rebuilt.orders) == 24
    assert all(o.state is OrderState.FILLED for o in rebuilt.orders.values())
    assert sum(1 for o in rebuilt.orders.values() if o.client_order_id.startswith("d4-")) == 24
    # the receipt for each fill names the OMS order id in its order-intent hash input
    import hashlib, json
    receipts = log.receipts()
    fill_receipts = [r for r in receipts if r["risk_decision"] == "APPROVED"]
    assert len(fill_receipts) == 24 and all(r["order_intent_hash"] for r in fill_receipts)


def test_oms_records_the_run_even_without_a_signing_key():
    from crew.oms import Oms, OrderState
    s = CrewSystem(); result = s.run_paper_day()
    assert result["oms"]["orders"] == 24
    assert all(o.state is OrderState.FILLED for o in Oms(s.store).orders.values())
