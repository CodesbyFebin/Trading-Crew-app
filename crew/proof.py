"""Ed25519-signed trading decision receipts (crew-proof/v1).

A receipt is the immutable record of one step in the trading lifecycle: what was proposed, what the
deterministic policy decided, who approved it and what execution produced. Receipts are chained
(`previous_receipt_hash`) and signed with Ed25519 over a canonical serialisation of the body, so a
changed field, a removed link, a re-ordered chain or an unknown key is detected by `verify_chain`.

Keys: signing keys are Ed25519 private keys that never live in the repository. Public keys live in a
keyring file (`key_id -> public key hex`); verification needs only the keyring. Rotation adds a new
`key_id` and signs new receipts with it — old receipts keep verifying under the old key id, and a
retired key id can be dropped from the keyring to make every receipt signed by it fail verification.
"""
from __future__ import annotations

import hashlib, json, uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = "crew-proof/v1"
SIGNATURE_ALGORITHM = "Ed25519"
GENESIS = ""

# Fields covered by the signature and by the receipt hash. `signature` is not among them.
BODY_FIELDS = ("schema", "receipt_id", "ts", "execution_mode", "strategy_version", "market_data_hash",
               "policy_hash", "risk_decision", "approval_id", "order_intent_hash",
               "execution_receipt_hash", "previous_receipt_hash", "key_id", "signature_algorithm")
EXECUTION_MODES = ("REPLAY", "PAPER", "LIVE_APPROVAL", "LIVE_AUTO")
RISK_DECISIONS = ("APPROVED", "REJECTED", "VETOED", "KILLED", "PENDING")


class ProofError(Exception):
    pass


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def body_of(receipt: dict) -> dict:
    missing = [f for f in BODY_FIELDS if f not in receipt]
    if missing: raise ProofError(f"receipt is missing fields: {', '.join(missing)}")
    return {f: receipt[f] for f in BODY_FIELDS}


def receipt_hash(receipt: dict) -> str:
    """sha256 of the canonical signed body. The next receipt's previous_receipt_hash equals this."""
    return hashlib.sha256(_canonical(body_of(receipt))).hexdigest()


# --- keys -----------------------------------------------------------------------------------

def generate_keypair() -> tuple[str, str]:
    """Return (private_key_hex, public_key_hex) for a fresh Ed25519 key pair."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization as ser
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption()).hex()
    pub = k.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw).hex()
    return priv, pub


def _public_key(hex_key: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try: return Ed25519PublicKey.from_public_bytes(bytes.fromhex(hex_key))
    except Exception as e: raise ProofError(f"invalid Ed25519 public key: {e}") from None


def _private_key(hex_key: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    try: return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(hex_key))
    except Exception as e: raise ProofError(f"invalid Ed25519 private key: {e}") from None


class KeyRing:
    """key_id -> public key hex. File format: {"k1": "<64 hex chars>", ...}."""
    def __init__(self, keys: dict[str, str] | None = None):
        self.keys: dict[str, str] = dict(keys or {})
        for k, v in self.keys.items(): _public_key(v)      # reject malformed keys at load time

    @classmethod
    def load(cls, path: str | Path) -> "KeyRing":
        return cls(json.loads(Path(path).read_text()))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.keys, indent=1, sort_keys=True))

    def add(self, key_id: str, public_key_hex: str) -> None:
        if not key_id: raise ProofError("key_id is required")
        _public_key(public_key_hex)
        if key_id in self.keys and self.keys[key_id] != public_key_hex:
            raise ProofError("key identity cannot be replaced")
        self.keys[key_id] = public_key_hex

    def retire(self, key_id: str) -> None:
        self.keys.pop(key_id, None)

    def verify(self, key_id: str, message: bytes, signature_hex: str) -> bool:
        from cryptography.exceptions import InvalidSignature
        hex_key = self.keys.get(key_id)
        if hex_key is None: return False
        try:
            _public_key(hex_key).verify(bytes.fromhex(signature_hex), message); return True
        except (InvalidSignature, ValueError): return False


# --- receipts ---------------------------------------------------------------------------------

def new_receipt(*, execution_mode: str, strategy_version: str, market_data_hash: str, policy_hash: str,
                risk_decision: str, approval_id: str = "", order_intent_hash: str = "",
                execution_receipt_hash: str = "", previous_receipt_hash: str = GENESIS,
                receipt_id: str | None = None, ts: str | None = None) -> dict:
    """Build an unsigned receipt. `previous_receipt_hash` is the hash of the receipt before it."""
    if execution_mode not in EXECUTION_MODES: raise ProofError(f"unknown execution_mode {execution_mode!r}")
    if risk_decision not in RISK_DECISIONS: raise ProofError(f"unknown risk_decision {risk_decision!r}")
    return {"schema": SCHEMA, "receipt_id": receipt_id or uuid.uuid4().hex,
            "ts": ts or datetime.now(timezone.utc).isoformat(),
            "execution_mode": execution_mode, "strategy_version": strategy_version,
            "market_data_hash": market_data_hash, "policy_hash": policy_hash, "risk_decision": risk_decision,
            "approval_id": approval_id, "order_intent_hash": order_intent_hash,
            "execution_receipt_hash": execution_receipt_hash,
            "previous_receipt_hash": previous_receipt_hash, "key_id": "", "signature_algorithm": SIGNATURE_ALGORITHM,
            "signature": ""}


def sign_receipt(receipt: dict, private_key_hex: str, key_id: str) -> dict:
    """Return a copy signed with the Ed25519 key. The signature covers the canonical body only."""
    if not key_id: raise ProofError("key_id is required to sign")
    signed = dict(receipt)
    signed["key_id"] = key_id
    signed["signature_algorithm"] = SIGNATURE_ALGORITHM
    signed["signature"] = ""
    msg = _canonical(body_of(signed))
    sig = _private_key(private_key_hex).sign(msg).hex()
    signed["signature"] = sig
    return signed


def verify_receipt(receipt: dict, keyring: KeyRing) -> tuple[bool, str]:
    if not isinstance(receipt, dict): return False, "receipt is not an object"
    if set(receipt) != set(BODY_FIELDS) | {"signature"}: return False, "unexpected or missing receipt fields"
    if any(not isinstance(receipt[f], str) for f in BODY_FIELDS): return False, "receipt fields must be strings"
    try:
        ts = datetime.fromisoformat(receipt["ts"])
        if ts.utcoffset() is None: return False, "timestamp must be timezone aware"
    except ValueError: return False, "invalid timestamp"
    try: body = body_of(receipt)
    except ProofError as e: return False, str(e)
    if body["schema"] != SCHEMA: return False, f"unknown schema {body['schema']!r}"
    if body["signature_algorithm"] != SIGNATURE_ALGORITHM: return False, "signature_algorithm must be Ed25519"
    if body["execution_mode"] not in EXECUTION_MODES: return False, "unknown execution_mode"
    if body["risk_decision"] not in RISK_DECISIONS: return False, "unknown risk_decision"
    sig = receipt.get("signature")
    if not isinstance(sig, str) or not sig: return False, "missing signature"
    if body["key_id"] not in keyring.keys: return False, f"unknown or retired key_id {body['key_id']!r}"
    if not keyring.verify(body["key_id"], _canonical(body), sig): return False, "signature does not verify"
    return True, "ok"


def verify_chain(receipts: Iterable[dict], keyring: KeyRing) -> dict:
    """Verify signatures, chain links and timestamp order. Returns {"ok", "count", "errors"}."""
    errors: list[str] = []
    prev_hash, prev_ts, n = GENESIS, None, 0
    for i, r in enumerate(receipts):
        n = i + 1
        ok, why = verify_receipt(r, keyring)
        if not ok: errors.append(f"receipt {i}: {why}"); prev_hash = None; continue
        if r.get("previous_receipt_hash") != (prev_hash if prev_hash is not None else GENESIS):
            errors.append(f"receipt {i}: previous_receipt_hash does not match the receipt before it (chain break)")
        ts = datetime.fromisoformat(r["ts"]).astimezone(timezone.utc)
        if prev_ts is not None and ts < prev_ts: errors.append(f"receipt {i}: timestamp goes backwards")
        prev_ts = ts
        prev_hash = receipt_hash(r)
    return {"ok": not errors, "count": n, "errors": errors}
