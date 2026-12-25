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

import hashlib, json, re, uuid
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
KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
KEY_STATUSES = ("active", "retired", "revoked")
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
    """key_id -> public key hex, plus a status per key id.

    status: "active"   - signs new receipts and verifies old ones
            "retired"  - no longer signs; old receipts keep verifying
            "revoked"  - compromised: every receipt signed by it fails verification
    File format: {"k1": "<64 hex chars>"} (legacy, treated as active) or
    {"k1": {"public_key": "<64 hex chars>", "status": "active"}}. A key id is immutable: its public
    key can never be replaced, and a revoked key id cannot be resurrected.
    """
    def __init__(self, keys: dict | None = None):
        self.keys: dict[str, str] = {}
        self.status: dict[str, str] = {}
        for k, v in (keys or {}).items():
            if isinstance(v, dict): self.add(k, v.get("public_key", ""), status=v.get("status", "active"))
            else: self.add(k, v)

    @staticmethod
    def _check_id(key_id) -> str:
        if not isinstance(key_id, str) or not KEY_ID_RE.fullmatch(key_id):
            raise ProofError("key_id must match [A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
        return key_id

    @classmethod
    def load(cls, path: str | Path) -> "KeyRing":
        return cls(json.loads(Path(path).read_text()))

    def save(self, path: str | Path) -> None:
        blob = {k: {"public_key": v, "status": self.status.get(k, "active")} for k, v in self.keys.items()}
        Path(path).write_text(json.dumps(blob, indent=1, sort_keys=True))

    def add(self, key_id: str, public_key_hex: str, status: str = "active") -> None:
        self._check_id(key_id)
        _public_key(public_key_hex)
        if status not in KEY_STATUSES: raise ProofError(f"unknown key status {status!r}")
        if key_id in self.keys:
            if self.keys[key_id] != public_key_hex: raise ProofError("key identity cannot be replaced")
            if self.status.get(key_id) == "revoked" and status != "revoked": raise ProofError("a revoked key cannot be reactivated")
            return
        self.keys[key_id] = public_key_hex; self.status[key_id] = status

    def retire(self, key_id: str) -> None:
        """Stop signing with this key. Receipts it already signed keep verifying."""
        self._check_id(key_id)
        if key_id not in self.keys: raise ProofError(f"unknown key_id {key_id!r}")
        if self.status.get(key_id) == "revoked": raise ProofError("a revoked key cannot be retired")
        self.status[key_id] = "retired"

    def revoke(self, key_id: str) -> None:
        """Key is compromised: every receipt signed by it fails verification."""
        self._check_id(key_id)
        if key_id not in self.keys: raise ProofError(f"unknown key_id {key_id!r}")
        self.status[key_id] = "revoked"

    def status_of(self, key_id: str) -> str | None:
        return self.status.get(key_id) if key_id in self.keys else None

    def verify(self, key_id: str, message: bytes, signature_hex: str) -> bool:
        from cryptography.exceptions import InvalidSignature
        if not isinstance(key_id, str) or not KEY_ID_RE.fullmatch(key_id): return False
        hex_key = self.keys.get(key_id)
        if hex_key is None or self.status.get(key_id) == "revoked": return False
        if not isinstance(signature_hex, str): return False
        try:
            _public_key(hex_key).verify(bytes.fromhex(signature_hex), message); return True
        except (InvalidSignature, ValueError, TypeError): return False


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
    if not KEY_ID_RE.fullmatch(body["key_id"]): return False, "malformed key_id"
    if body["key_id"] not in keyring.keys: return False, f"unknown key_id {body['key_id']!r}"
    if keyring.status_of(body["key_id"]) == "revoked": return False, f"key_id {body['key_id']!r} is revoked"
    if not keyring.verify(body["key_id"], _canonical(body), sig): return False, "signature does not verify"
    return True, "ok"


def verify_chain(receipts: Iterable[dict], keyring: KeyRing, checkpoint: dict | None = None, checkpoint_keyring: KeyRing | None = None) -> dict:
    """Verify signatures, chain links, timestamp order and (when given) a trusted chain-head checkpoint.

    The checkpoint is what makes truncation detectable: without it a chain with its last receipts
    removed is still a valid, shorter chain. The checkpoint is stored and trusted separately from
    the receipt log (e.g. published, or held by the owner), so an attacker who can rewrite the log
    cannot also rewrite the anchor."""
    errors: list[str] = []
    items = list(receipts)
    prev_hash, prev_ts, n = GENESIS, None, 0
    for i, r in enumerate(items):
        n = i + 1
        ok, why = verify_receipt(r, keyring)
        if not ok: errors.append(f"receipt {i}: {why}"); prev_hash = None; continue
        if r.get("previous_receipt_hash") != (prev_hash if prev_hash is not None else GENESIS):
            errors.append(f"receipt {i}: previous_receipt_hash does not match the receipt before it (chain break)")
        ts = datetime.fromisoformat(r["ts"]).astimezone(timezone.utc)
        if prev_ts is not None and ts < prev_ts: errors.append(f"receipt {i}: timestamp goes backwards")
        prev_ts = ts
        prev_hash = receipt_hash(r)
    if checkpoint is not None:
        ok, why = verify_checkpoint(checkpoint, checkpoint_keyring if checkpoint_keyring is not None else keyring)
        if not ok: errors.append(f"checkpoint: {why}")
        else:
            want = int(checkpoint["count"])
            if len(items) < want: errors.append(f"chain is shorter than the checkpoint ({len(items)} < {want}): truncated")
            elif want > 0:
                ok_at, why_at = verify_receipt(items[want - 1], keyring)
                got = receipt_hash(items[want - 1]) if ok_at else None
                if got != checkpoint["head_hash"]:
                    errors.append("chain head does not match the checkpoint (history rewritten)")
    return {"ok": not errors, "count": n, "errors": errors}


# --- chain-head checkpoints --------------------------------------------------------------------

CHECKPOINT_SCHEMA = "crew-proof-checkpoint/v1"
CHECKPOINT_FIELDS = ("schema", "count", "head_hash", "ts", "key_id")


def make_checkpoint(receipts: Iterable[dict], private_key_hex: str, key_id: str, ts: str | None = None) -> dict:
    """Sign an anchor for the current chain head. Store it apart from the receipt log."""
    items = list(receipts)
    body = {"schema": CHECKPOINT_SCHEMA, "count": len(items),
            "head_hash": receipt_hash(items[-1]) if items else GENESIS,
            "ts": ts or datetime.now(timezone.utc).isoformat(), "key_id": key_id}
    return {**body, "signature": _private_key(private_key_hex).sign(_canonical(body)).hex()}


def verify_checkpoint(checkpoint: dict, keyring: KeyRing) -> tuple[bool, str]:
    if not isinstance(checkpoint, dict): return False, "checkpoint is not an object"
    if set(checkpoint) != set(CHECKPOINT_FIELDS) | {"signature"}: return False, "unexpected or missing checkpoint fields"
    if checkpoint["schema"] != CHECKPOINT_SCHEMA: return False, "unknown checkpoint schema"
    if not isinstance(checkpoint["count"], int) or isinstance(checkpoint["count"], bool) or checkpoint["count"] < 0:
        return False, "checkpoint count must be a non-negative int"
    if not isinstance(checkpoint["head_hash"], str) or not isinstance(checkpoint["key_id"], str):
        return False, "checkpoint fields must be strings"
    try:
        ts = datetime.fromisoformat(checkpoint["ts"])
        if ts.utcoffset() is None: return False, "checkpoint timestamp must be timezone aware"
    except (ValueError, TypeError): return False, "invalid checkpoint timestamp"
    if checkpoint["count"] == 0 and checkpoint["head_hash"] != GENESIS:
        return False, "empty checkpoint must anchor genesis"
    if checkpoint["count"] > 0 and not re.fullmatch(r"[0-9a-f]{64}", checkpoint["head_hash"]):
        return False, "invalid checkpoint head hash"
    body = {f: checkpoint[f] for f in CHECKPOINT_FIELDS}
    if not keyring.verify(checkpoint["key_id"], _canonical(body), checkpoint.get("signature", "")):
        return False, "checkpoint signature does not verify"
    return True, "ok"


# --- append-only receipt log --------------------------------------------------------------------

class ReceiptLog:
    """Appends signed receipts to the append-only store, chained across runs, and verifies them."""
    def __init__(self, store, keyring: KeyRing, private_key_hex: str, key_id: str):
        if keyring.status_of(key_id) != "active":
            raise ProofError(f"signing key {key_id!r} is not active in the keyring")
        probe = b"crew-proof/key-check"
        if not keyring.verify(key_id, probe, _private_key(private_key_hex).sign(probe).hex()):
            raise ProofError("private key does not match the registered public key")
        self.store, self.keyring, self._key, self.key_id = store, keyring, private_key_hex, key_id

    def receipts(self) -> list[dict]:
        return [json.loads(b) for b in self.store.receipts()]

    def head(self) -> str:
        items = self.receipts()
        return receipt_hash(items[-1]) if items else GENESIS

    def append(self, **fields) -> dict:
        def build(previous):
            if self.keyring.status_of(self.key_id) != "active":
                raise ProofError("signing key is not active")
            if previous is not None and not verify_receipt(previous, self.keyring)[0]:
                raise ProofError("existing receipt head does not verify")
            receipt = sign_receipt(new_receipt(previous_receipt_hash=receipt_hash(previous) if previous else GENESIS, **fields), self._key, self.key_id)
            if not verify_receipt(receipt, self.keyring)[0]:
                raise ProofError("new receipt does not verify")
            if previous and datetime.fromisoformat(receipt["ts"]) < datetime.fromisoformat(previous["ts"]):
                raise ProofError("receipt timestamp goes backwards")
            return receipt
        return self.store.append_chained_receipt(build)

    def checkpoint(self) -> dict:
        return make_checkpoint(self.receipts(), self._key, self.key_id)

    def verify(self, checkpoint: dict | None = None) -> dict:
        return verify_chain(self.receipts(), self.keyring, checkpoint)
