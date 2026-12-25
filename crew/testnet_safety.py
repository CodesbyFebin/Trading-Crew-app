"""Explicit Spot Testnet reconciliation and emergency cancel; never places an order."""
from .binance_testnet import BinanceSpotTestnet
from .oms import Oms, Fenced


def reconcile_testnet(oms: Oms, client: BinanceSpotTestnet) -> dict:
    if not isinstance(client, BinanceSpotTestnet):
        raise TypeError("Spot Testnet client required")
    try:
        snapshot = {}
        rows = client.open_orders()
        if not isinstance(rows, list):
            raise ValueError("invalid openOrders response")
        for row in rows:
            cid = row["clientOrderId"]
            if not isinstance(cid, str) or not cid or cid in snapshot:
                raise ValueError("invalid or duplicate client order id")
            snapshot[cid] = row
        for order in oms.orders.values():
            if order.client_order_id not in snapshot and order.is_open:
                row = client.get_order(symbol=order.symbol, client_order_id=order.client_order_id)
                if row.get("clientOrderId") != order.client_order_id or row.get("symbol") != order.symbol:
                    raise ValueError("order identity mismatch")
                snapshot[order.client_order_id] = row
        result = oms.reconcile(snapshot)
    except Exception as exc:
        result = {"ok": False, "drifts": [{"drift": "SNAPSHOT_UNAVAILABLE", "error": type(exc).__name__}]}
    oms.store.audit("testnet", "testnet_reconcile", str(result))
    return result


def kill_testnet(oms: Oms, client: BinanceSpotTestnet, symbols: list[str]) -> dict:
    """Latch the local kill before cancellation; verify remote open orders after cancellation.
    The scope is explicitly limited to the supplied Testnet symbols, not balances.
    """
    if not isinstance(client, BinanceSpotTestnet):
        raise TypeError("Spot Testnet client required")
    if oms.lease is None or not oms.lease.valid(oms.token):
        raise Fenced("Testnet kill requires a current OMS lease")
    if not symbols:
        raise ValueError("explicit symbol scope required")
    scope = sorted({client._validate_symbol(s) for s in symbols})
    oms.store.audit("testnet", "kill", "Testnet emergency cancellation: " + ",".join(scope))
    failures = []
    for symbol in scope:
        try:
            oms._fence()
            # A failure may be ambiguous: never claim success without read-back.
            client.cancel_all_open_orders(symbol=symbol)
        except Exception as exc:
            failures.append({"symbol": symbol, "stage": "cancel", "error": type(exc).__name__})
        try:
            rows = client.open_orders(symbol=symbol)
            if not isinstance(rows, list) or rows:
                failures.append({"symbol": symbol, "stage": "verify", "error": "open orders or malformed response"})
        except Exception as exc:
            failures.append({"symbol": symbol, "stage": "verify", "error": type(exc).__name__})
    result = {"ok": not failures, "scope": scope, "local_kill_latched": True, "failures": failures}
    oms.store.audit("testnet", "testnet_kill_result", str(result))
    return result
