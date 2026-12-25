from urllib.parse import urlsplit
import pytest
from crew.binance_testnet import BinanceSpotTestnet
from crew.oms import Lease, Oms, Fenced
from crew.store import SQLiteStore
from crew.testnet_safety import kill_testnet, reconcile_testnet

def test_remote_cancel_requires_fencing_and_readback():
    calls = []
    def transport(method, url, headers, timeout):
        u = urlsplit(url)
        assert u.hostname == "testnet.binance.vision"
        calls.append((method, u.path))
        return 200, []
    client = BinanceSpotTestnet("test-key", "test-secret", transport=transport)
    store = SQLiteStore()
    with pytest.raises(Fenced):
        kill_testnet(Oms(store), client, ["BTCUSDT"])
    assert calls == []
    lease = Lease(store)
    oms = Oms(store, lease=lease, token=lease.acquire("testnet-kill", ttl_s=30))
    assert kill_testnet(oms, client, ["BTCUSDT"])["ok"]
    assert calls == [("DELETE", "/api/v3/openOrders"), ("GET", "/api/v3/openOrders")]
    assert store.latest_safety_action()[0] == "kill"
    assert reconcile_testnet(oms, client)["ok"]

def test_unreachable_or_nonempty_venue_does_not_pass():
    def transport(method, url, headers, timeout):
        if method == "DELETE":
            raise TimeoutError()
        return 200, [{"clientOrderId": "unexpected", "symbol": "BTCUSDT"}]
    client = BinanceSpotTestnet("test-key", "test-secret", transport=transport)
    store = SQLiteStore()
    lease = Lease(store)
    oms = Oms(store, lease=lease, token=lease.acquire("testnet-kill", ttl_s=30))
    assert not kill_testnet(oms, client, ["BTCUSDT"])["ok"]
    assert not reconcile_testnet(oms, client)["ok"]
