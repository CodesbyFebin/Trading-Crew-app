"""Sign an independently held receipt checkpoint after verifying the complete log."""
from pathlib import Path
import argparse
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.proof import KeyRing, make_checkpoint, verify_chain, verify_checkpoint
from scripts.verify_receipts import load_receipts

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts")
    parser.add_argument("receipt_keyring")
    parser.add_argument("anchor_keyring")
    parser.add_argument("key_id")
    parser.add_argument("output")
    args = parser.parse_args()
    rows = load_receipts(args.receipts)
    receipts = KeyRing.load(args.receipt_keyring)
    anchors = KeyRing.load(args.anchor_keyring)
    if not verify_chain(rows, receipts)["ok"]:
        parser.error("receipt chain failed verification")
    if anchors.status_of(args.key_id) != "active":
        parser.error("active anchor key required")
    if set(anchors.keys.values()) & set(receipts.keys.values()):
        parser.error("anchor and receipt keys must be independent")
    checkpoint = make_checkpoint(rows, os.environ["CREW_ANCHOR_KEY_HEX"], args.key_id)
    if not verify_checkpoint(checkpoint, anchors)[0]:
        parser.error("anchor signing key mismatch")
    with Path(args.output).open("x") as out:
        json.dump(checkpoint, out, indent=2)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
