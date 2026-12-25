"""Durable order management: event-sourced orders, lease fencing, idempotent ids, partial fills,
crash recovery and reconciliation against a venue snapshot.

Every order change is an append-only row in `order_events`; the in-memory order book is a projection
that is rebuilt from that log, so a restart recovers exactly the state the log recorded. A single
writer holds a lease with a monotonically increasing fencing token: a write from a stale holder is
refused instead of overwriting the newer owner's state.

Nothing here places a real-money order. `TestnetVenue` wraps the testnet-only REST client; the
default `venue=None` keeps the OMS local (paper).
"""
from __future__ import annotations

import enum, json, re, time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_:/.-]{1,36}$")
SIDES = ("BUY", "SELL")


class OmsError(Exception): pass
class Fenced(OmsError): pass
class IllegalOrderTransition(OmsError): pass


class OrderState(str, enum.Enum):
    NEW = "NEW"; SUBMITTED = "SUBMITTED"; ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"; FILLED = "FILLED"
    CANCELED = "CANCELED"; REJECTED = "REJECTED"; EXPIRED = "EXPIRED"; UNKNOWN = "UNKNOWN"


TERMINAL = {OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED, OrderState.EXPIRED}
LEGAL = {
    OrderState.NEW: {OrderState.SUBMITTED, OrderState.REJECTED, OrderState.CANCELED},
    OrderState.SUBMITTED: {OrderState.ACKNOWLEDGED, OrderState.REJECTED, OrderState.EXPIRED, OrderState.UNKNOWN},
    OrderState.ACKNOWLEDGED: {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELED,
                              OrderState.EXPIRED, OrderState.UNKNOWN},
    OrderState.PARTIALLY_FILLED: {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELED,
                                  OrderState.EXPIRED, OrderState.UNKNOWN},
    OrderState.UNKNOWN: {OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED, OrderState.FILLED,
                         OrderState.CANCELED, OrderState.REJECTED, OrderState.EXPIRED},
    OrderState.FILLED: set(), OrderState.CANCELED: set(), OrderState.REJECTED: set(), OrderState.EXPIRED: set(),
}


def _dec(v, name: str, positive: bool = True) -> Decimal:
    try: d = Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError): raise OmsError(f"{name} must be a decimal") from None
    if not d.is_finite() or (positive and d <= 0): raise OmsError(f"{name} must be a finite {'positive ' if positive else ''}decimal")
    return d


@dataclass
class Order:
    client_order_id: str; symbol: str; side: str; qty: Decimal; price: Decimal | None = None
    state: OrderState = OrderState.NEW
    filled_qty: Decimal = field(default_factory=lambda: Decimal(0))
    avg_price: Decimal = field(default_factory=lambda: Decimal(0))
    venue_order_id: str = ""
    reason: str = ""

    @property
    def remaining(self) -> Decimal: return self.qty - self.filled_qty
    @property
    def is_open(self) -> bool: return self.state not in TERMINAL


class Lease:
    """Single-writer lease with a monotonic fencing token kept in the append-only `leases` table.

    acquire() always issues token = last token + 1, so a holder that lost its lease (expired, or
    another owner acquired) can never write again: `valid(token)` is false for it."""
    def __init__(self, store, name: str = "oms"):
        self.store, self.name = store, name

    def _records(self) -> list[tuple]:
        return [r for r in self.store.leases() if r[2] == self.name]

    def current(self, now_ms: int | None = None) -> dict | None:
        recs = self._records()
        if not recs: return None
        seq, ts, name, owner, token, ttl_ms = recs[-1]
        ts_ms = _iso_ms(ts)
        now = _now_ms() if now_ms is None else now_ms
        return {"owner": owner, "token": token, "ttl_ms": ttl_ms, "expires_ms": ts_ms + ttl_ms,
                "active": ttl_ms > 0 and now < ts_ms + ttl_ms}

    def acquire(self, owner: str, ttl_s: float, now_ms: int | None = None) -> int:
        if not owner: raise OmsError("lease owner is required")
        if ttl_s <= 0: raise OmsError("lease ttl must be positive")
        cur = self.current(now_ms)
        if cur and cur["active"] and cur["owner"] != owner:
            raise Fenced(f"lease {self.name!r} is held by {cur['owner']!r} until {cur['expires_ms']}")
        token = (cur["token"] + 1) if cur else 1
        self.store.append_lease(self.name, owner, token, int(ttl_s * 1000))
        return token

    def renew(self, owner: str, token: int, ttl_s: float, now_ms: int | None = None) -> bool:
        if not self.valid(token, now_ms) or self.current(now_ms)["owner"] != owner: return False
        self.store.append_lease(self.name, owner, token, int(ttl_s * 1000))
        return True

    def release(self, owner: str, token: int, now_ms: int | None = None) -> bool:
        if not self.valid(token, now_ms) or self.current(now_ms)["owner"] != owner: return False
        self.store.append_lease(self.name, owner, token, 0)
        return True

    def valid(self, token: int | None, now_ms: int | None = None) -> bool:
        cur = self.current(now_ms)
        return bool(cur and token is not None and cur["token"] == token and cur["active"])


def _now_ms() -> int: return int(time.time() * 1000)


def _iso_ms(ts: str) -> int:
    from datetime import datetime, timezone
    try: return int(datetime.fromisoformat(ts).astimezone(timezone.utc).timestamp() * 1000)
    except (ValueError, TypeError): return 0


class Oms:
    """Event-sourced order book. Rebuilds its state from the append-only log on construction."""
    def __init__(self, store, venue=None, lease: Lease | None = None, token: int | None = None):
        self.store, self.venue, self.lease, self.token = store, venue, lease, token
        self.orders: dict[str, Order] = {}
        self.fill_ids: set[str] = set()
        self.events = 0
        self._replay()

    # ---- projection ---------------------------------------------------------------------
    def _replay(self) -> None:
        for seq, ts, oid, event, detail, token in self.store.order_events():
            self._apply(oid, event, json.loads(detail))

    def _apply(self, oid: str, event: str, d: dict) -> None:
        self.events += 1
        if event == "submit":
            self.orders[oid] = Order(oid, d["symbol"], d["side"], Decimal(d["qty"]),
                                     Decimal(d["price"]) if d.get("price") is not None else None)
            return
        o = self.orders.get(oid)
        if o is None: raise IllegalOrderTransition(f"{oid}: event {event!r} for an unknown order")
        if event == "submitted":
            self._move(o, OrderState.SUBMITTED)
        elif event == "ack":
            self._move(o, OrderState.ACKNOWLEDGED); o.venue_order_id = d.get("venue_order_id", "")
        elif event == "reject":
            self._move(o, OrderState.REJECTED); o.reason = d.get("reason", "")
        elif event == "fill":
            if d["fill_id"] in self.fill_ids: return                     # duplicate fill delivery
            self.fill_ids.add(d["fill_id"])
            qty, price = Decimal(d["qty"]), Decimal(d["price"])
            new_filled = o.filled_qty + qty
            if new_filled > o.qty: raise IllegalOrderTransition(f"{oid}: fill exceeds order quantity")
            o.avg_price = (o.avg_price * o.filled_qty + price * qty) / new_filled
            o.filled_qty = new_filled
            self._move(o, OrderState.FILLED if o.filled_qty == o.qty else OrderState.PARTIALLY_FILLED)
        elif event == "cancel":
            self._move(o, OrderState.CANCELED); o.reason = d.get("reason", "")
        elif event == "expire":
            self._move(o, OrderState.EXPIRED); o.reason = d.get("reason", "")
        elif event == "unknown":
            self._move(o, OrderState.UNKNOWN); o.reason = d.get("reason", "")
        else:
            raise IllegalOrderTransition(f"{oid}: unknown event {event!r}")

    @staticmethod
    def _move(o: Order, to: OrderState) -> None:
        if to is o.state and to is OrderState.PARTIALLY_FILLED: return
        if to not in LEGAL[o.state]:
            raise IllegalOrderTransition(f"{o.client_order_id}: {o.state.value} -> {to.value}")
        o.state = to

    def _fence(self) -> None:
        if self.lease is not None and not self.lease.valid(self.token):
            raise Fenced("lease token is not current: this writer is fenced out")

    def _emit(self, oid: str, event: str, detail: dict) -> None:
        self._fence()
        self.store.append_order_event(oid, event, detail, self.token)
        self._apply(oid, event, detail)

    # ---- commands ------------------------------------------------------------------------
    def submit(self, client_order_id: str, symbol: str, side: str, qty, price=None) -> Order:
        """Create an order. Submitting the same client_order_id again returns the existing order
        unchanged (idempotent): a retry after a crash can never create a second order."""
        self._fence()
        if not CLIENT_ID_RE.fullmatch(str(client_order_id)): raise OmsError("invalid client_order_id")
        if client_order_id in self.orders: return self.orders[client_order_id]
        side = str(side).upper()
        if side not in SIDES: raise OmsError("side must be BUY or SELL")
        q, p = _dec(qty, "qty"), (None if price is None else _dec(price, "price"))
        self._emit(client_order_id, "submit", {"symbol": str(symbol), "side": side, "qty": str(q),
                                               "price": None if p is None else str(p)})
        return self.orders[client_order_id]

    def mark_submitted(self, client_order_id: str) -> Order:
        """Record that the order was handed to the venue (NEW -> SUBMITTED)."""
        self._emit(client_order_id, "submitted", {}); return self.orders[client_order_id]

    def acknowledge(self, client_order_id: str, venue_order_id: str = "") -> Order:
        self._emit(client_order_id, "ack", {"venue_order_id": str(venue_order_id)})
        return self.orders[client_order_id]

    def reject(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "reject", {"reason": reason}); return self.orders[client_order_id]

    def fill(self, client_order_id: str, fill_id: str, qty, price) -> Order:
        """Apply a fill. The same fill_id applied twice is a no-op (exactly-once bookkeeping)."""
        self._emit(client_order_id, "fill", {"fill_id": str(fill_id), "qty": str(_dec(qty, "qty")),
                                             "price": str(_dec(price, "price"))})
        return self.orders[client_order_id]

    def cancel(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "cancel", {"reason": reason}); return self.orders[client_order_id]

    def expire(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "expire", {"reason": reason}); return self.orders[client_order_id]

    def mark_unknown(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "unknown", {"reason": reason}); return self.orders[client_order_id]

    def _order(self, cid: str) -> Order:
        if cid not in self.orders: raise OmsError(f"unknown order {cid!r}")
        return self.orders[cid]

    # ---- recovery and reconciliation -------------------------------------------------------
    def open_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if o.is_open]

    def uncertain_orders(self) -> list[Order]:
        """Orders whose venue outcome is unknown: query the venue by client id before any retry."""
        return [o for o in self.orders.values() if o.state is OrderState.UNKNOWN]

    def recover(self, query) -> dict:
        """After a restart, ask the venue about every non-terminal order and apply the answer.
        `query(symbol, client_order_id) -> {"status", "executedQty", "cummulativeQuoteAmount"|"price"}`
        Returns a summary; a query error leaves the order UNKNOWN (never guessed)."""
        applied, errors = [], []
        for o in list(self.orders.values()):
            if o.state in TERMINAL: continue
            try: snap = query(o.symbol, o.client_order_id)
            except Exception as e: errors.append({"client_order_id": o.client_order_id, "error": f"{type(e).__name__}: {e}"}); continue
            st = str(snap.get("status", "")).upper()
            executed = Decimal(str(snap.get("executedQty", "0") or "0"))
            if st == "FILLED" and executed > 0:
                if o.filled_qty < executed:
                    self.fill(o.client_order_id, f"{o.client_order_id}:recover", executed - o.filled_qty,
                              snap.get("cummulativeQuoteQty") and Decimal(str(snap["cummulativeQuoteQty"])) / executed or snap.get("price"))
            elif st in ("CANCELED", "EXPIRED", "REJECTED"):
                if o.filled_qty < executed and executed > 0:
                    self.fill(o.client_order_id, f"{o.client_order_id}:recover", executed - o.filled_qty, snap.get("price"))
                {"CANCELED": self.cancel, "EXPIRED": self.expire, "REJECTED": self.reject}[st](
                    o.client_order_id, f"venue status {st}") if o.is_open else None
            elif st == "NEW":
                if o.state is OrderState.UNKNOWN: self.acknowledge(o.client_order_id, str(snap.get("orderId", "")))
            applied.append({"client_order_id": o.client_order_id, "venue_status": st, "state": o.state.value})
        return {"checked": len(applied), "applied": applied, "errors": errors}

    def reconcile(self, venue_orders: dict[str, dict]) -> dict:
        """Compare internal order state with a venue snapshot keyed by client_order_id.
        Any unexplained difference is a drift; nothing is silently repaired."""
        drifts = []
        for cid, o in self.orders.items():
            v = venue_orders.get(cid)
            if v is None:
                if o.is_open: drifts.append({"client_order_id": cid, "drift": "OPEN_INTERNALLY_MISSING_AT_VENUE"})
                continue
            vq = Decimal(str(v.get("executedQty", "0") or "0"))
            if vq != o.filled_qty:
                drifts.append({"client_order_id": cid, "drift": "FILLED_QTY_MISMATCH",
                               "internal": str(o.filled_qty), "venue": str(vq)})
            vs = str(v.get("status", "")).upper()
            mapped = {"FILLED": OrderState.FILLED, "CANCELED": OrderState.CANCELED, "EXPIRED": OrderState.EXPIRED,
                      "REJECTED": OrderState.REJECTED, "NEW": OrderState.ACKNOWLEDGED,
                      "PARTIALLY_FILLED": OrderState.PARTIALLY_FILLED}.get(vs)
            if mapped and mapped is not o.state and not (mapped is OrderState.ACKNOWLEDGED and o.state is OrderState.SUBMITTED):
                drifts.append({"client_order_id": cid, "drift": "STATE_MISMATCH",
                               "internal": o.state.value, "venue": vs})
        for cid in venue_orders:
            if cid not in self.orders: drifts.append({"client_order_id": cid, "drift": "VENUE_ORDER_NOT_INTERNALLY_RECORDED"})
        return {"ok": not drifts, "checked": len(self.orders), "drifts": drifts}


class TestnetVenue:
    """Thin adapter over the testnet-only Binance Spot client (crew/binance_testnet.py).
    There is no production endpoint here: an unconfigured client raises rather than simulating."""
    __test__ = False          # not a pytest test class
    def __init__(self, client): self.client = client
    def submit(self, order: Order) -> dict:
        return self.client.place_limit_order(symbol=order.symbol, side=order.side, quantity=order.qty,
                                             price=order.price, client_order_id=order.client_order_id)
    def query(self, symbol: str, client_order_id: str) -> dict:
        return self.client.get_order(symbol=symbol, client_order_id=client_order_id)
    def cancel(self, symbol: str, client_order_id: str) -> dict:
        return self.client.cancel_order(symbol=symbol, client_order_id=client_order_id)
