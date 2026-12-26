"""RC3 hardening: the twelve OMS findings, with real concurrent SQLite and PostgreSQL tests."""
import os
import threading
import time
from decimal import Decimal as D

import pytest

from crew.oms import (Fenced, IllegalOrderTransition, Lease, Oms, Order, OrderState, OmsError, TestnetVenue)
from crew.store import SQLiteStore


def _oms(store=None, **kw):
    store = store or SQLiteStore()
    return Oms(store, **kw), store


def _live(oms, cid="c1", qty="0.01", price="90000"):
    oms.submit(cid, "BTCUSDT", "BUY", qty, price)
    oms.mark_submitted(cid)
    return oms.acknowledge(cid, "venue-1")


# --- P0: atomic fencing, transactional acquisition, validation before persist, mandatory fencing ---

def test_stale_token_cannot_write_an_event_at_the_database_level():
    store = SQLiteStore(); lease = Lease(store)
    t1 = lease.acquire("engine-a", ttl_s=0.05)
    good = {"symbol": "BTCUSDT", "side": "BUY", "qty": "0.01", "price": "90000"}
    assert store.append_order_event_if_lease("c1", "submit", good, "oms", t1, int(time.time() * 1000)) is True
    time.sleep(0.1)                                          # lease expires
    t2 = lease.acquire("engine-b", ttl_s=30)
    assert t2 > t1
    assert store.append_order_event_if_lease("c2", "submit", good, "oms", t1, int(time.time() * 1000)) is False
    assert len(store.order_events()) == 1                    # the fenced write left nothing behind
    a = Oms(store, lease=lease, token=t1)
    with pytest.raises(Fenced):
        a.submit("c3", "BTCUSDT", "BUY", "0.01", "90000")
    assert len(store.order_events()) == 1


def test_concurrent_lease_acquisition_has_exactly_one_winner_sqlite(tmp_path):
    db = str(tmp_path / "lease.db"); SQLiteStore(db)          # create the schema once
    results, barrier = [], threading.Barrier(8)
    def grab(i):
        s = SQLiteStore(db); barrier.wait()
        results.append(s.try_acquire_lease("oms", f"engine-{i}", 30000, int(time.time() * 1000)))
    ts = [threading.Thread(target=grab, args=(i,)) for i in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    winners = [r for r in results if r is not None]
    assert len(winners) == 1, results
    tokens = [r[4] for r in SQLiteStore(db).leases()]
    assert tokens == [1]                                     # one acquire row, token 1


def test_concurrent_lease_acquisition_has_exactly_one_winner_postgres():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url: pytest.skip("TEST_DATABASE_URL not set")
    from crew.store import PostgresStore
    name = f"oms-{os.getpid()}-{int(time.time() * 1000)}"
    PostgresStore(url)                                       # schema
    results, barrier = [], threading.Barrier(6)
    def grab(i):
        s = PostgresStore(url); barrier.wait()
        results.append(s.try_acquire_lease(name, f"engine-{i}", 30000, int(time.time() * 1000)))
    ts = [threading.Thread(target=grab, args=(i,)) for i in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    winners = [r for r in results if r is not None]
    assert len(winners) == 1, results


def test_illegal_transition_is_rejected_before_anything_is_persisted():
    oms, store = _oms(); _live(oms); oms.cancel("c1", "user")
    before = len(store.order_events())
    with pytest.raises(IllegalOrderTransition):
        oms.fill("c1", "f1", "0.004", "90000")
    assert len(store.order_events()) == before               # nothing was written
    assert Oms(store).orders["c1"].state is OrderState.CANCELED   # replay stays consistent


def test_execution_writer_must_hold_a_lease():
    store = SQLiteStore()
    with pytest.raises(OmsError):
        Oms(store, venue=object())
    with pytest.raises(OmsError):
        Oms(store, venue=object(), lease=Lease(store))       # token missing
    lease = Lease(store); tok = lease.acquire("engine", ttl_s=30)
    assert Oms(store, venue=object(), lease=lease, token=tok).token == tok


# --- P0/P1: recovery ------------------------------------------------------------------------

def test_failed_recovery_query_persists_unknown_state():
    oms, store = _oms()
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c1")
    def boom(symbol, cid): raise ConnectionError("venue unreachable")
    res = oms.recover(boom)
    assert res["errors"] and oms.orders["c1"].state is OrderState.UNKNOWN
    assert Oms(store).orders["c1"].state is OrderState.UNKNOWN      # persisted, not just in memory


def test_recovery_handles_partially_filled_and_applies_each_increment_once():
    oms, store = _oms()
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c1"); oms.mark_unknown("c1")
    snaps = iter([{"status": "PARTIALLY_FILLED", "executedQty": "0.004", "cummulativeQuoteQty": "359.96"},
                  {"status": "PARTIALLY_FILLED", "executedQty": "0.007", "cummulativeQuoteQty": "629.99"}])
    oms.recover(lambda s, c: next(snaps))
    assert oms.orders["c1"].state is OrderState.PARTIALLY_FILLED and oms.orders["c1"].filled_qty == D("0.004")
    oms.recover(lambda s, c: next(snaps))
    o = oms.orders["c1"]
    assert o.filled_qty == D("0.007") and o.state is OrderState.PARTIALLY_FILLED
    oms.recover(lambda s, c: {"status": "PARTIALLY_FILLED", "executedQty": "0.007", "cummulativeQuoteQty": "629.99"})
    assert oms.orders["c1"].filled_qty == D("0.007")         # same executed qty -> same fill id -> no double count


def test_recovered_fill_price_is_the_increment_not_the_cumulative_average():
    oms, _ = _oms()
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c1"); oms.mark_unknown("c1")
    oms.fill("c1", "f1", "0.004", "89990")                   # booked: 359.96 for 0.004
    oms.recover(lambda s, c: {"status": "FILLED", "executedQty": "0.01", "cummulativeQuoteQty": "900.02"})
    o = oms.orders["c1"]
    assert o.state is OrderState.FILLED
    # increment = (900.02 - 359.96) / 0.006 = 90010 exactly, so the average is the true weighted one
    assert o.avg_price == D("90002") and o.filled_qty == D("0.01")


def test_unrecognised_venue_status_fails_closed_to_unknown():
    oms, _ = _oms()
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c1")
    res = oms.recover(lambda s, c: {"status": "PENDING_NEW", "executedQty": "0"})
    assert res["errors"] and oms.orders["c1"].state is OrderState.UNKNOWN


# --- P1: identity, immutability, reconciliation ---------------------------------------------

def test_client_order_id_is_bound_to_its_intent():
    oms, _ = _oms()
    first = oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000")
    assert oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000") == first
    with pytest.raises(OmsError):
        oms.submit("c1", "BTCUSDT", "BUY", "0.02", "90000")   # same id, different intent
    with pytest.raises(OmsError):
        oms.submit("c1", "BTCUSDT", "SELL", "0.01", "90000")
    assert len(oms.orders) == 1


def test_fill_ids_are_scoped_by_venue_and_symbol():
    oms, _ = _oms()
    _live(oms, "c1")
    oms.submit("c2", "ETHUSDT", "BUY", "0.01", "3000"); oms.mark_submitted("c2"); oms.acknowledge("c2", "venue-2")
    oms.fill("c1", "f1", "0.004", "89990")
    oms.fill("c2", "f1", "0.004", "3000")                    # same id, different symbol -> applies
    assert oms.orders["c1"].filled_qty == oms.orders["c2"].filled_qty == D("0.004")
    oms.fill("c1", "f1", "0.004", "89990")                   # same id on the same order -> ignored
    assert oms.orders["c1"].filled_qty == D("0.004")
    other_venue = Oms(oms.store, venue=None)                 # local writer shares the store
    assert "local|BTCUSDT|f1" in oms.fill_keys and other_venue.venue is None


def test_order_projection_is_immutable():
    oms, _ = _oms(); _live(oms)
    snapshot = oms.orders["c1"]
    oms.fill("c1", "f1", "0.004", "89990")
    assert snapshot.state is OrderState.ACKNOWLEDGED and snapshot.filled_qty == D("0")
    assert oms.orders["c1"] is not snapshot and oms.orders["c1"].filled_qty == D("0.004")
    with pytest.raises(Exception):
        snapshot.state = OrderState.FILLED                   # frozen dataclass


def test_reconciliation_is_fail_closed_on_unknown_venue_status():
    oms, _ = _oms(); _live(oms)
    res = oms.reconcile({"c1": {"status": "PENDING_NEW", "executedQty": "0"}})
    assert not res["ok"] and any(d["drift"] == "UNKNOWN_VENUE_STATUS" for d in res["drifts"])
    blank = oms.reconcile({"c1": {"status": "", "executedQty": "0"}})
    assert any(d["drift"] == "UNKNOWN_VENUE_STATUS" for d in blank["drifts"])
    assert oms.reconcile({"c1": {"status": "NEW", "executedQty": "0"}})["ok"]   # NEW maps to ACKNOWLEDGED


# --- Testnet-only kill control -----------------------------------------------------------------

def test_kill_all_cancels_every_open_order_locally_and_at_the_venue():
    store = SQLiteStore(); lease = Lease(store); tok = lease.acquire("engine", ttl_s=30)
    calls = []
    class Client:
        def cancel_order(self, **kw): calls.append(kw); return {"status": "CANCELED"}
    oms = Oms(store, venue=TestnetVenue(Client()), lease=lease, token=tok)
    for cid in ("c1", "c2"):
        oms.submit(cid, "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted(cid); oms.acknowledge(cid, "v")
    oms.submit("c3", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c3"); oms.acknowledge("c3", "v"); oms.fill("c3", "f1", "0.004", "89990")
    res = oms.kill_all("operator kill")
    assert sorted(res["cancelled"]) == ["c1", "c2", "c3"] and res["open_after"] == 0
    assert len(calls) == 3 and all(c["client_order_id"] in ("c1", "c2", "c3") for c in calls)
    assert all(oms.orders[c].state is OrderState.CANCELED for c in ("c1", "c2", "c3"))


def test_kill_all_marks_unknown_when_the_venue_cancel_fails():
    store = SQLiteStore(); lease = Lease(store); tok = lease.acquire("engine", ttl_s=30)
    class Client:
        def cancel_order(self, **kw): raise ConnectionError("venue unreachable")
    oms = Oms(store, venue=TestnetVenue(Client()), lease=lease, token=tok)
    oms.submit("c1", "BTCUSDT", "BUY", "0.01", "90000"); oms.mark_submitted("c1"); oms.acknowledge("c1", "v")
    res = oms.kill_all("operator kill")
    assert res["cancelled"] == [] and res["failed"] and oms.orders["c1"].state is OrderState.UNKNOWN


def test_testnet_venue_cancel_all_uses_the_venue_endpoint():
    calls = []
    class Client:
        def cancel_all_open_orders(self, **kw): calls.append(kw); return [{"status": "CANCELED"}]
    TestnetVenue(Client()).cancel_all("BTCUSDT")
    assert calls == [{"symbol": "BTCUSDT"}]
