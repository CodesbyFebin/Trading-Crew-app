"""Operator-only Spot Testnet safety CLI. No order creation or production URL."""
import argparse
import json
import os
import sys
import uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.binance_testnet import BinanceSpotTestnet
from crew.oms import Lease, Oms
from crew.store import make_store
from crew.testnet_safety import reconcile_testnet, kill_testnet

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["reconcile", "kill"])
    p.add_argument("--ledger", required=True)
    p.add_argument("--symbol", action="append", default=[])
    p.add_argument("--confirm-testnet-cancel", action="store_true")
    a = p.parse_args()
    if a.action == "kill" and (not a.confirm_testnet_cancel or not a.symbol):
        p.error("kill requires explicit confirmation and symbol scope")
    if not Path(a.ledger).is_file() and not os.getenv("DATABASE_URL"):
        p.error("existing durable ledger required")
    client = BinanceSpotTestnet()
    store = make_store(a.ledger)
    lease = Lease(store)
    owner = "testnet-safety-" + uuid.uuid4().hex
    token = lease.acquire(owner, ttl_s=300)
    try:
        oms = Oms(store, lease=lease, token=token)
        result = reconcile_testnet(oms, client) if a.action == "reconcile" else kill_testnet(oms, client, a.symbol)
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    finally:
        lease.release(owner, token)

if __name__ == "__main__":
    raise SystemExit(main())
