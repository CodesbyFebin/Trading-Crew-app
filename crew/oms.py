"""Durable order management: event-sourced orders, atomic lease fencing, idempotent ids, partial
fills, crash recovery and fail-closed reconciliation against a venue snapshot.

Every order change is an append-only row in `order_events`; the in-memory order book is a projection
of that log rebuilt on construction, so a restart recovers exactly the recorded state. Order objects
are immutable: a change produces a new Order, so a caller holding an old reference cannot mutate it.

Fencing is atomic at the database: `append_order_event_if_lease` checks that the token is the current
unexpired one and inserts the event in a single conditional statement, and `try_acquire_lease`
allocates token = MAX(token)+1 with a unique (name, token) index, so two concurrent writers cannot
both hold the lease. An execution writer (one with a venue) must hold a lease.

Nothing here places a real-money order. `TestnetVenue` wraps the testnet-only REST client.
"""
from __future__ import annotations

import enum, hashlib, json, re, time
from dataclasses import dataclass, field, replace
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
    OrderState.NEW: {OrderState.SUBMITTED, OrderState.REJECTED, OrderState.CANCELED, OrderState.UNKNOWN},
    OrderState.SUBMITTED: {OrderState.ACKNOWLEDGED, OrderState.REJECTED, OrderState.EXPIRED, OrderState.UNKNOWN, OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELED},
    OrderState.ACKNOWLEDGED: {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELED,
                              OrderState.EXPIRED, OrderState.UNKNOWN},
    OrderState.PARTIALLY_FILLED: {OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELED,
                                  OrderState.EXPIRED, OrderState.UNKNOWN},
    OrderState.UNKNOWN: {OrderState.UNKNOWN, OrderState.ACKNOWLEDGED, OrderState.PARTIALLY_FILLED,
                         OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED, OrderState.EXPIRED},
    OrderState.FILLED: set(), OrderState.CANCELED: set(), OrderState.REJECTED: set(), OrderState.EXPIRED: set(),
}
VENUE_STATES = {"NEW": OrderState.ACKNOWLEDGED, "PARTIALLY_FILLED": OrderState.PARTIALLY_FILLED,
                "FILLED": OrderState.FILLED, "CANCELED": OrderState.CANCELED, "EXPIRED": OrderState.EXPIRED,
                "REJECTED": OrderState.REJECTED}


def _dec(v, name: str, positive: bool = True) -> Decimal:
    try: d = Decimal(str(v))
    except (InvalidOperation, TypeError, ValueError): raise OmsError(f"{name} must be a decimal") from None
    if not d.is_finite() or (positive and d <= 0): raise OmsError(f"{name} must be a finite {'positive ' if positive else ''}decimal")
    return d


@dataclass(frozen=True)
class Order:
    """Immutable projection of one order. Every change replaces the object."""
    client_order_id: str; symbol: str; side: str; qty: Decimal; price: Decimal | None = None
    state: OrderState = OrderState.NEW
    filled_qty: Decimal = Decimal(0)
    avg_price: Decimal = Decimal(0)
    venue_order_id: str = ""
    reason: str = ""

    @property
    def remaining(self) -> Decimal: return self.qty - self.filled_qty
    @property
    def is_open(self) -> bool: return self.state not in TERMINAL
    @property
    def intent(self) -> tuple: return (self.symbol, self.side, self.qty, self.price)


def _now_ms() -> int: return int(time.time() * 1000)


class Lease:
    """Single-writer lease with a monotonic fencing token. Acquisition, renewal and release are
    single conditional statements in the store, so check and write cannot be interleaved."""
    def __init__(self, store, name: str = "oms"):
        self.store, self.name = store, name

    def current(self, now_ms: int | None = None) -> dict | None:
        recs = [r for r in self.store.leases() if r[2] == self.name]
        if not recs: return None
        seq, ts, name, owner, token, ttl_ms, expires_ms = recs[-1]
        now = _now_ms() if now_ms is None else now_ms
        return {"owner": owner, "token": token, "ttl_ms": ttl_ms, "expires_ms": expires_ms,
                "active": ttl_ms > 0 and expires_ms > now}

    def acquire(self, owner: str, ttl_s: float, now_ms: int | None = None) -> int:
        if not owner: raise OmsError("lease owner is required")
        if ttl_s <= 0: raise OmsError("lease ttl must be positive")
        token = self.store.try_acquire_lease(self.name, owner, int(ttl_s * 1000), _now_ms() if now_ms is None else now_ms)
        if token is None: raise Fenced(f"lease {self.name!r} is held by another owner or the token collided")
        return token

    def renew(self, owner: str, token: int, ttl_s: float, now_ms: int | None = None) -> bool:
        return self.store.try_renew_lease(self.name, owner, int(token), int(ttl_s * 1000),
                                          _now_ms() if now_ms is None else now_ms)

    def release(self, owner: str, token: int, now_ms: int | None = None) -> bool:
        return self.store.try_release_lease(self.name, owner, int(token), _now_ms() if now_ms is None else now_ms)

    def valid(self, token: int | None, now_ms: int | None = None) -> bool:
        cur = self.current(now_ms)
        return bool(cur and token is not None and cur["token"] == token and cur["active"])


class Oms:
    """Event-sourced order book. Rebuilds its state from the append-only log on construction."""
    def __init__(self, store, venue=None, lease: Lease | None = None, token: int | None = None, now_ms: int | None = None,
                 proof=None, proof_context: dict | None = None):
        if venue is not None and (lease is None or token is None):
            raise OmsError("an execution writer (with a venue) must hold a lease and its fencing token")
        self.store, self.venue, self.lease, self.token = store, venue, lease, token
        self.proof = proof                      # crew.proof.ReceiptLog, or None: no signed receipts
        self.proof_context = dict(proof_context or {})
        self.orders: dict[str, Order] = {}
        self.fill_keys: set[str] = set()
        self.events = 0
        self._replay()

    # ---- projection ---------------------------------------------------------------------
    def _replay(self) -> None:
        for seq, ts, oid, event, detail, token in self.store.order_events():
            self._commit(oid, event, json.loads(detail), self._project(oid, event, json.loads(detail)))

    def _fill_key(self, symbol: str, fill_id: str) -> str:
        """Fill identity is scoped to the venue and the instrument, not global."""
        return f"{self.venue or 'local'}|{symbol}|{fill_id}"

    def _project(self, oid: str, event: str, d: dict) -> Order | None:
        """Compute the resulting order without touching state. Raises IllegalOrderTransition.
        Returns None when the event is a duplicate fill (a no-op)."""
        if event == "submit":
            return Order(oid, d["symbol"], d["side"], Decimal(d["qty"]),
                         Decimal(d["price"]) if d.get("price") is not None else None)
        o = self.orders.get(oid)
        if o is None: raise IllegalOrderTransition(f"{oid}: event {event!r} for an unknown order")
        if event == "submitted":
            self._check(o, OrderState.SUBMITTED); return replace(o, state=OrderState.SUBMITTED)
        if event == "ack":
            self._check(o, OrderState.ACKNOWLEDGED)
            return replace(o, state=OrderState.ACKNOWLEDGED, venue_order_id=d.get("venue_order_id", ""))
        if event == "reject":
            self._check(o, OrderState.REJECTED); return replace(o, state=OrderState.REJECTED, reason=d.get("reason", ""))
        if event == "fill":
            if self._fill_key(o.symbol, d["fill_id"]) in self.fill_keys: return None
            qty, price = Decimal(d["qty"]), Decimal(d["price"])
            new_filled = o.filled_qty + qty
            if new_filled > o.qty: raise IllegalOrderTransition(f"{oid}: fill exceeds order quantity")
            avg = (o.avg_price * o.filled_qty + price * qty) / new_filled
            state = OrderState.FILLED if new_filled == o.qty else OrderState.PARTIALLY_FILLED
            self._check(o, state)
            return replace(o, state=state, filled_qty=new_filled, avg_price=avg)
        if event == "cancel":
            self._check(o, OrderState.CANCELED); return replace(o, state=OrderState.CANCELED, reason=d.get("reason", ""))
        if event == "expire":
            self._check(o, OrderState.EXPIRED); return replace(o, state=OrderState.EXPIRED, reason=d.get("reason", ""))
        if event == "unknown":
            self._check(o, OrderState.UNKNOWN); return replace(o, state=OrderState.UNKNOWN, reason=d.get("reason", ""))
        raise IllegalOrderTransition(f"{oid}: unknown event {event!r}")

    @staticmethod
    def _check(o: Order, to: OrderState) -> None:
        if to not in LEGAL[o.state]:
            raise IllegalOrderTransition(f"{o.client_order_id}: {o.state.value} -> {to.value}")

    def _commit(self, oid: str, event: str, d: dict, new: Order | None) -> None:
        self.events += 1
        if event == "fill" and new is not None: self.fill_keys.add(self._fill_key(new.symbol, d["fill_id"]))
        if new is not None: self.orders[oid] = new

    def _fence(self) -> None:
        if self.lease is not None and not self.lease.valid(self.token):
            raise Fenced("lease token is not current: this writer is fenced out")

    def _emit(self, oid: str, event: str, detail: dict) -> None:
        """Validate first, then persist (atomically fenced when a lease is held), then commit the projection."""
        if self.lease is not None: self._fence()          # fast fail before any work
        new = self._project(oid, event, detail)           # raises before anything is written
        if self.lease is not None:
            ok = self.store.append_order_event_if_lease(oid, event, detail, self.lease.name, self.token, _now_ms())
            if not ok: raise Fenced("lease token is not current: the event was not written")
        else:
            self.store.append_order_event(oid, event, detail, None)
        self._commit(oid, event, detail, new)
        if new is not None: self._receipt(oid, event, detail, self.orders.get(oid))

    DECISION = {"submit": "PENDING", "submitted": "PENDING", "ack": "PENDING", "fill": "APPROVED",
                "cancel": "KILLED", "expire": "REJECTED", "reject": "REJECTED", "unknown": "PENDING"}

    def _receipt(self, oid: str, event: str, detail: dict, order: Order | None) -> None:
        """One signed receipt per OMS order transition. The receipt is written after the event is
        durable, so the receipt log and the order log can be cross-checked by order_intent_hash."""
        if self.proof is None or order is None: return
        ctx = self.proof_context
        def h(obj) -> str: return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()
        intent = {"client_order_id": oid, "event": event, "state": order.state.value, "symbol": order.symbol,
                  "side": order.side, "qty": str(order.qty), "price": None if order.price is None else str(order.price),
                  "filled_qty": str(order.filled_qty), "avg_price": str(order.avg_price)}
        self.proof.append(execution_mode=ctx.get("execution_mode", "PAPER"),
                          strategy_version=ctx.get("strategy_version", "oms-v1"),
                          market_data_hash=ctx.get("market_data_hash", ""),
                          policy_hash=ctx.get("policy_hash", ""),
                          risk_decision=self.DECISION[event], approval_id=ctx.get("approval_id", ""),
                          order_intent_hash=h(intent),
                          execution_receipt_hash=h(detail) if event == "fill" else "")

    # ---- commands ------------------------------------------------------------------------
    def submit(self, client_order_id: str, symbol: str, side: str, qty, price=None) -> Order:
        """Create an order. The same client_order_id with the same intent returns the existing order
        (idempotent); the same id with a different intent raises instead of silently ignoring it."""
        self._fence()
        if not CLIENT_ID_RE.fullmatch(str(client_order_id)): raise OmsError("invalid client_order_id")
        side = str(side).upper()
        if side not in SIDES: raise OmsError("side must be BUY or SELL")
        q, p = _dec(qty, "qty"), (None if price is None else _dec(price, "price"))
        if client_order_id in self.orders:
            if self.orders[client_order_id].intent != (str(symbol), side, q, p):
                raise OmsError(f"client_order_id {client_order_id!r} already exists with a different intent")
            return self.orders[client_order_id]
        self._emit(client_order_id, "submit", {"symbol": str(symbol), "side": side, "qty": str(q),
                                               "price": None if p is None else str(p)})
        return self.orders[client_order_id]

    def mark_submitted(self, client_order_id: str) -> Order:
        """Record that the order was handed to the venue (NEW -> SUBMITTED)."""
        self._emit(client_order_id, "submitted", {}); return self.orders[client_order_id]

    def acknowledge(self, client_order_id: str, venue_order_id: str = "") -> Order:
        self._emit(client_order_id, "ack", {"venue_order_id": str(venue_order_id)}); return self.orders[client_order_id]

    def reject(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "reject", {"reason": reason}); return self.orders[client_order_id]

    def fill(self, client_order_id: str, fill_id: str, qty, price) -> Order:
        """Apply a fill. The same fill_id for the same venue and symbol is a no-op (exactly-once)."""
        self._emit(client_order_id, "fill", {"fill_id": str(fill_id), "qty": str(_dec(qty, "qty")),
                                             "price": str(_dec(price, "price"))})
        return self.orders[client_order_id]

    def cancel(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "cancel", {"reason": reason}); return self.orders[client_order_id]

    def expire(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "expire", {"reason": reason}); return self.orders[client_order_id]

    def mark_unknown(self, client_order_id: str, reason: str = "") -> Order:
        self._emit(client_order_id, "unknown", {"reason": reason}); return self.orders[client_order_id]

    # ---- recovery and reconciliation -------------------------------------------------------
    def open_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if o.is_open]

    def uncertain_orders(self) -> list[Order]:
        """Orders whose venue outcome is unknown: query the venue by client id before any retry."""
        return [o for o in self.orders.values() if o.state is OrderState.UNKNOWN]

    @staticmethod
    def _incremental_price(o: Order, executed: Decimal, snap: dict) -> Decimal:
        """Price of the newly executed quantity only: total cost minus what was already booked,
        divided by the quantity that is new. A cumulative average would mis-price the increment."""
        delta = executed - o.filled_qty
        quote = snap.get("cummulativeQuoteQty", snap.get("cummulativeQuoteAmount"))
        if quote is not None and delta > 0:
            total_cost = Decimal(str(quote))
            return (total_cost - o.filled_qty * o.avg_price) / delta
        price = snap.get("avgPrice", snap.get("price"))
        if price is None: raise OmsError("venue snapshot has no execution price")
        return Decimal(str(price))

    def recover(self, query) -> dict:
        """After a restart, ask the venue about every non-terminal order and apply the answer.
        `query(symbol, client_order_id) -> {"status", "executedQty", "cummulativeQuoteQty"|"price"}`.
        A failed query or an unrecognised status is persisted as UNKNOWN, never guessed."""
        applied, errors = [], []
        for o in list(self.orders.values()):
            if o.state in TERMINAL: continue
            try: snap = query(o.symbol, o.client_order_id)
            except Exception as e:
                errors.append({"client_order_id": o.client_order_id, "error": f"{type(e).__name__}: {e}"})
                self.mark_unknown(o.client_order_id, f"recovery query failed: {type(e).__name__}")
                continue
            try:
                st = str(snap.get("status", "")).upper()
                executed = Decimal(str(snap["executedQty"]))
                if st not in VENUE_STATES or not executed.is_finite() or not o.filled_qty <= executed <= o.qty:
                    raise OmsError("invalid venue status or executed quantity")
                if (st == "FILLED") != (executed == o.qty):
                    raise OmsError("venue status conflicts with executed quantity")
                if st == "PARTIALLY_FILLED" and executed == 0:
                    raise OmsError("partial execution must be positive")
                if executed > o.filled_qty:
                    price = self._incremental_price(o, executed, snap)
                    if not price.is_finite() or price <= 0:
                        raise OmsError("invalid incremental price")
            except (ArithmeticError, ValueError, KeyError, TypeError, AttributeError, OmsError) as e:
                self.mark_unknown(o.client_order_id, "invalid recovery snapshot")
                errors.append({"client_order_id": o.client_order_id, "error": str(e)})
                continue
            if executed > o.filled_qty:
                price = self._incremental_price(o, executed, snap)
                self.fill(o.client_order_id, f"recover:{o.client_order_id}:{executed}", executed - o.filled_qty, price)
                o = self.orders[o.client_order_id]
            if st in ("FILLED", "PARTIALLY_FILLED"):
                if st == "FILLED" and o.state is not OrderState.FILLED:
                    errors.append({"client_order_id": o.client_order_id,
                                   "error": f"venue says FILLED but executedQty {executed} < qty {o.qty}"})
                    self.mark_unknown(o.client_order_id, "venue status FILLED with a short executed quantity")
            elif st in ("CANCELED", "EXPIRED", "REJECTED"):
                if o.is_open:
                    {"CANCELED": self.cancel, "EXPIRED": self.expire, "REJECTED": self.reject}[st](o.client_order_id, f"venue status {st}")
            elif st == "NEW":
                if o.state is OrderState.UNKNOWN:
                    self.acknowledge(o.client_order_id, str(snap.get("orderId", "")))
            else:
                errors.append({"client_order_id": o.client_order_id, "error": f"unrecognised venue status {st!r}"})
                self.mark_unknown(o.client_order_id, f"unrecognised venue status {st!r}")
            applied.append({"client_order_id": o.client_order_id, "venue_status": st,
                            "state": self.orders[o.client_order_id].state.value})
        return {"checked": len(applied), "applied": applied, "errors": errors}

    def kill_all(self, reason: str) -> dict:
        """Emergency stop: cancel every open order. With a venue attached the cancel is sent there
        first; a failed venue cancel leaves the order UNKNOWN (it is never reported as cancelled)."""
        self._fence()
        self.store.audit("oms", "kill", reason)
        cancelled, failed = [], []
        for o in list(self.orders.values()):
            if not o.is_open: continue
            if self.venue is not None:
                self._fence()
                try:
                    reply = self.venue.cancel(o.symbol, o.client_order_id)
                    if not isinstance(reply, dict) or reply.get("status") != "CANCELED":
                        raise OmsError("venue did not confirm cancellation")
                except Exception as e:
                    failed.append({"client_order_id": o.client_order_id, "error": f"{type(e).__name__}: {e}"})
                    self.mark_unknown(o.client_order_id, f"venue cancel failed: {type(e).__name__}")
                    continue
            self.cancel(o.client_order_id, reason)
            cancelled.append(o.client_order_id)
        return {"cancelled": cancelled, "failed": failed, "open_after": len(self.open_orders())}

    def reconcile(self, venue_orders: dict[str, dict]) -> dict:
        """Compare internal order state with a venue snapshot keyed by client_order_id. Any difference,
        including a venue status this code does not know, is a drift; nothing is silently repaired."""
        drifts = []
        for cid, o in self.orders.items():
            v = venue_orders.get(cid)
            if v is None:
                if o.is_open: drifts.append({"client_order_id": cid, "drift": "OPEN_INTERNALLY_MISSING_AT_VENUE"})
                continue
            try:
                vq = Decimal(str(v["executedQty"]))
                if not vq.is_finite() or vq < 0 or vq > o.qty:
                    raise ValueError("invalid executed quantity")
            except (ArithmeticError, ValueError, KeyError, TypeError, AttributeError):
                drifts.append({"client_order_id": cid, "drift": "INVALID_VENUE_QUANTITY"})
                continue
            if vq != o.filled_qty:
                drifts.append({"client_order_id": cid, "drift": "FILLED_QTY_MISMATCH",
                               "internal": str(o.filled_qty), "venue": str(vq)})
            vs = str(v.get("status", "")).upper()
            mapped = VENUE_STATES.get(vs)
            if mapped is None:
                drifts.append({"client_order_id": cid, "drift": "UNKNOWN_VENUE_STATUS", "venue": vs or "<empty>"})
            elif mapped is not o.state and not (mapped is OrderState.ACKNOWLEDGED and o.state is OrderState.SUBMITTED):
                drifts.append({"client_order_id": cid, "drift": "STATE_MISMATCH", "internal": o.state.value, "venue": vs})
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
    def cancel_all(self, symbol: str) -> dict:
        """Venue-side cancel-all for one symbol (the testnet-only endpoint)."""
        return self.client.cancel_all_open_orders(symbol=symbol)
