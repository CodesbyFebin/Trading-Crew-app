"""Independent verifier for crew-proof/v1 receipts.

Usage:
    python scripts/verify_receipts.py receipts.jsonl keyring.json

Reads one JSON receipt per line, verifies each Ed25519 signature against the keyring, and checks the
hash chain and timestamp order. Prints one line per problem and exits 1 when anything fails.
"""
from __future__ import annotations
import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.proof import KeyRing, verify_chain  # noqa: E402


def load_receipts(path: str | Path) -> list[dict]:
    out = []
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line: continue
        try: out.append(json.loads(line))
        except json.JSONDecodeError as e: raise SystemExit(f"line {n} is not JSON: {e}")
    return out


def main(argv: list[str]) -> int:
    if len(argv) not in (3, 5):
        print("Usage: verify_receipts.py receipts.jsonl keyring.json [checkpoint.json anchor-keyring.json]"); return 2
    receipts, keyring = load_receipts(argv[1]), KeyRing.load(argv[2])
    checkpoint = json.loads(Path(argv[3]).read_text()) if len(argv) == 5 else None
    anchors = KeyRing.load(argv[4]) if len(argv) == 5 else None
    result = verify_chain(receipts, keyring, checkpoint, anchors)
    for e in result["errors"]: print(e)
    print(f"receipts: {result['count']}  keys: {len(keyring.keys)}  ok: {result['ok']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
