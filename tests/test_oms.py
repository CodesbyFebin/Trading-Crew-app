"""Durable OMS: event-sourced orders, idempotency, lease fencing, partial fills, recovery, reconciliation."""
import time
from decimal import Decimal as D

import pytest

from crew.oms import (Fenced, IllegalOrderTransition, Lease, Oms, OrderState, OmsError, TestnetVenue)
from crew.store import SQLiteStore


def _oms(store=None):
    store = store or SQLiteStore()
    return Oms(store), store


def _live(oms, cid="c1", qty="0.01", price="90000"):
    oms.submit(cid, "BTCUSDT", "BUY", qty, price)
    oms.mark_submitted(cid)
    return oms.acknowledge(cid, "venue-1")


def test_order_lifecycle_partial_fills_and_average_price():
    oms, _ = _oms()
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000")
    o = oms.orders["c1"]
    assert o.state is OrderState.NEW and o.remaining == D("0.01")
    oms.mark_submitted("c1"); assert oms.orders["c1"].state is OrderState.SUBMITTED
    oms.acknowledge("c1", "venue-1")
    assert oms.orders["c1"].state is OrderState.ACKNOWLEDGED and oms.orders["c1"].venue_order_id == "venue-1"
    oms.fill("c1", "f1", "0.004", "89990")
    o = oms.orders["c1"]
    assert o.state is OrderState.PARTIALLY_FILLED and o.filled_qty == D("0.004") and o.avg_price == D("89990")
    oms.fill("c1", "f2", "0.006", "90010")
    o = oms.orders["c1"]
    assert o.state is OrderState.FILLED and o.filled_qty == D("0.01") and o.avg_price == D("90002")
    assert oms.open_orders() == []


def test_duplicate_fill_id_is_ignored_and_overfill_is_refused():
    oms, _ = _oms(); _live(oms)
    oms.fill("c1", "f1", "0.004", "89990")
    oms.fill("c1", "f1", "0.004", "89990")                  # same delivery again: no double count
    assert oms.orders["c1"].filled_qty == D("0.004")
    with pytest.raises(IllegalOrderTransition):
        oms.fill("c1", "f2", "0.02", "90000")               # more than the order quantity


def test_submit_is_idempotent_on_client_order_id():
    oms, store = _oms()
    a = oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000")
    n = len(store.order_events())
    b = oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000")
    assert a is b and len(store.order_events()) == n and len(oms.orders) == 1
    with pytest.raises(OmsError):
        oms.submit("bad id with spaces", "BTCUSDT", "BUY", "0.01", "90000")
    with pytest.raises(OmsError):
        oms.submit("c2", "BTCUSDT", "HOLD", "0.01", "90000")


def test_illegal_transition_is_refused():
    oms, _ = _oms(); _live(oms)
    oms.cancel("c1", "user")
    with pytest.raises(IllegalOrderTransition):
        oms.fill("c1", "f1", "0.004", "90000")              # a canceled order cannot fill


def test_restart_recovers_state_and_fill_ids_from_the_log():
    oms, store = _oms()
    _live(oms); oms.fill("c1", "f1", "0.004", "89990")
    restarted = Oms(store)
    o = restarted.orders["c1"]
    assert o.state is OrderState.PARTIALLY_FILLED and o.filled_qty == D("0.004")
    restarted.fill("c1", "f1", "0.004", "89990")            # re-delivered fill after restart
    assert restarted.orders["c1"].filled_qty == D("0.004")
    restarted.fill("c1", "f2", "0.006", "90010")
    assert restarted.orders["c1"].state is OrderState.FILLED


def test_lease_fencing_blocks_a_stale_writer():
    store = SQLiteStore(); lease = Lease(store)
    token_a = lease.acquire("engine-a", ttl_s=30)
    with pytest.raises(Fenced):
        lease.acquire("engine-b", ttl_s=30)                 # someone still holds it
    a = Oms(store, lease=lease, token=token_a)
    a.submit("c1", "BTCUSDT", "BUY", "0.01", "90000")
    lease.release("engine-a", token_a)
    token_b = lease.acquire("engine-b", ttl_s=30)
    assert token_b > token_a
    with pytest.raises(Fenced):
        a.submit("c2", "BTCUSDT", "BUY", "0.01", "90000")   # engine-a was fenced out
    b = Oms(store, lease=lease, token=token_b)
    b.submit("c2", "BTCUSDT", "BUY", "0.01", "90000")
    assert "c2" in Oms(store).orders


def test_expired_lease_is_not_valid():
    store = SQLiteStore(); lease = Lease(store)
    token = lease.acquire("engine-a", ttl_s=0.05)
    assert lease.valid(token)
    time.sleep(0.1)
    assert not lease.valid(token)
    assert lease.acquire("engine-b", ttl_s=30) > token


def test_reconcile_reports_drift_without_repairing_it():
    oms, _ = _oms(); _live(oms)
    oms.fill("c1", "f1", "0.004", "89990")
    clean = oms.reconcile({"c1": {"status": "PARTIALLY_FILLED", "executedQty": "0.004"}})
    assert clean["ok"] and clean["drifts"] == []
    bad = oms.reconcile({"c1": {"status": "FILLED", "executedQty": "0.01"}, "ghost": {"status": "NEW"}})
    kinds = {d["drift"] for d in bad["drifts"]}
    assert not bad["ok"] and kinds == {"FILLED_QTY_MISMATCH", "STATE_MISMATCH", "VENUE_ORDER_NOT_INTERNALLY_RECORDED"}
    missing = oms.reconcile({})
    assert missing["drifts"][0]["drift"] == "OPEN_INTERNALLY_MISSING_AT_VENUE"


def test_recover_applies_the_venue_answer_and_never_guesses():
    oms, store = _oms()
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c1")
    oms.mark_unknown("c1", "timeout after POST")
    assert [o.client_order_id for o in oms.uncertain_orders()] == ["c1"]
    snap = {"c1": {"status": "FILLED", "executedQty": "0.01", "cummulativeQuoteQty": "900000", "orderId": 7}}
    res = oms.recover(lambda symbol, cid: snap[cid])
    assert res["checked"] == 1 and oms.orders["c1"].state is OrderState.FILLED
    assert oms.orders["c1"].filled_qty == D("0.01")

    oms.submit("c2", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c2"); oms.mark_unknown("c2")
    def boom(symbol, cid): raise ConnectionError("venue unreachable")
    res = oms.recover(boom)
    assert res["errors"] and oms.orders["c2"].state is OrderState.UNKNOWN     # left unknown, not assumed


def test_testnet_venue_adapter_passes_the_order_through():
    calls = []
    class Client:
        def place_limit_order(self, **kw): calls.append(("place", kw)); return {"orderId": 1}
        def get_order(self, **kw): calls.append(("get", kw)); return {"status": "NEW"}
        def cancel_order(self, **kw): calls.append(("cancel", kw)); return {"status": "CANCELED"}
    v = TestnetVenue(Client())
    oms, _ = _oms()
    o = oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000")
    assert v.submit(o)["orderId"] == 1 and calls[0][1]["client_order_id"] == "c1"
    assert v.query("BTCUSDT", "c1")["status"] == "NEW" and calls[1][1]["client_order_id"] == "c1"
    v.cancel("BTCUSDT", "c1"); assert calls[2][0] == "cancel"
