"""crew-proof/v1 receipts: Ed25519 signatures, hash chain, key rotation, independent verifier."""
import json, subprocess, sys
from pathlib import Path

import pytest

from crew.proof import (GENESIS, KeyRing, ProofError, generate_keypair, make_checkpoint, new_receipt,
                        receipt_hash, sign_receipt, verify_chain, verify_checkpoint, verify_receipt)

ROOT = Path(__file__).resolve().parent.parent


def _chain(n=3, key_id="k1", private=None):
    priv = private or generate_keypair()[0]
    out, prev = [], GENESIS
    for i in range(n):
        r = new_receipt(execution_mode="PAPER", strategy_version="d4-ema20/60-v1",
                        market_data_hash="md" + str(i), policy_hash="pol-v1", risk_decision="APPROVED",
                        approval_id=f"appr-{i}", order_intent_hash="oi" + str(i),
                        execution_receipt_hash="ex" + str(i), previous_receipt_hash=prev)
        r = sign_receipt(r, priv, key_id)
        out.append(r); prev = receipt_hash(r)
    return out, priv


def _ring(priv_pub):
    return KeyRing({"k1": priv_pub})


def test_signed_chain_verifies_and_links_hashes():
    chain, priv = _chain(3)
    ring = KeyRing({"k1": _pub_of(priv)})
    res = verify_chain(chain, ring)
    assert res["ok"] and res["count"] == 3, res["errors"]
    assert chain[0]["previous_receipt_hash"] == GENESIS
    assert chain[1]["previous_receipt_hash"] == receipt_hash(chain[0])
    assert verify_receipt(chain[0], ring) == (True, "ok")


def _pub_of(private_hex):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization as ser
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_hex)).public_key().public_bytes(
        ser.Encoding.Raw, ser.PublicFormat.Raw).hex()


def test_any_edited_field_breaks_the_signature():
    chain, priv = _chain(1)
    ring = KeyRing({"k1": _pub_of(priv)})
    for field, value in [("risk_decision", "APPROVED"), ("strategy_version", "other"),
                         ("market_data_hash", "x"), ("approval_id", ""), ("execution_mode", "LIVE_AUTO")]:
        bad = dict(chain[0]); bad[field] = value
        if bad[field] == chain[0][field]: continue
        ok, why = verify_receipt(bad, ring)
        assert not ok and why == "signature does not verify", (field, why)


def test_removed_or_reordered_receipt_breaks_the_chain():
    chain, priv = _chain(3)
    ring = KeyRing({"k1": _pub_of(priv)})
    missing = [chain[0], chain[2]]
    assert not verify_chain(missing, ring)["ok"]
    reordered = [chain[1], chain[0], chain[2]]
    assert not verify_chain(reordered, ring)["ok"]


def test_unknown_key_is_rejected_and_retirement_keeps_history_verifiable():
    chain, priv = _chain(1)
    assert not verify_receipt(chain[0], KeyRing({}))[0]
    ring = KeyRing({"k1": _pub_of(priv)})
    ring.retire("k1")                                  # no longer signs, old receipts still verify
    assert verify_receipt(chain[0], ring)[0]
    ring.revoke("k1")                                  # compromised: history no longer verifies
    assert not verify_receipt(chain[0], ring)[0]


def test_key_rotation_keeps_old_receipts_verifiable():
    priv1, pub1 = generate_keypair()
    priv2, pub2 = generate_keypair()
    old, _ = _chain(2, key_id="k1", private=priv1)
    new = new_receipt(execution_mode="PAPER", strategy_version="v2", market_data_hash="m", policy_hash="p",
                      risk_decision="REJECTED", previous_receipt_hash=receipt_hash(old[-1]))
    new = sign_receipt(new, priv2, "k2")
    ring = KeyRing({"k1": pub1}); ring.add("k2", pub2)
    res = verify_chain(old + [new], ring)
    assert res["ok"], res["errors"]
    assert new["key_id"] == "k2" and old[0]["key_id"] == "k1"


def test_malformed_receipt_is_rejected_not_raised():
    ok, why = verify_receipt({"schema": "crew-proof/v1"}, KeyRing())
    assert not ok and "missing receipt fields" in why
    with pytest.raises(ProofError):
        new_receipt(execution_mode="LIVE", strategy_version="v", market_data_hash="m", policy_hash="p",
                    risk_decision="APPROVED")


def test_independent_verifier_cli_accepts_a_valid_chain_and_rejects_tampering(tmp_path):
    chain, priv = _chain(2)
    keyring = tmp_path / "keyring.json"; keyring.write_text(json.dumps({"k1": _pub_of(priv)}))
    good = tmp_path / "receipts.jsonl"
    good.write_text("\n".join(json.dumps(r) for r in chain) + "\n")
    run = lambda p: subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_receipts.py"), str(p), str(keyring)],
                                   capture_output=True, text=True)
    ok = run(good)
    assert ok.returncode == 0 and "ok: True" in ok.stdout, ok.stdout + ok.stderr
    tampered = [dict(chain[0]), dict(chain[1], risk_decision="REJECTED")]
    bad = tmp_path / "tampered.jsonl"; bad.write_text("\n".join(json.dumps(r) for r in tampered) + "\n")
    res = run(bad)
    assert res.returncode == 1 and "does not verify" in res.stdout


def test_key_generation_cli_writes_private_key_outside_the_repo_with_600(tmp_path):
    keyring, private = tmp_path / "keyring.json", tmp_path / "k1.key"
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "new_proof_key.py"), "k1", str(keyring), str(private)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert oct(private.stat().st_mode & 0o777) == "0o600"
    assert "k1" in json.loads(keyring.read_text()) and "k1" not in keyring.read_text().replace('"k1"', "")
    assert len(private.read_text().strip()) == 64
    again = subprocess.run([sys.executable, str(ROOT / "scripts" / "new_proof_key.py"), "k1", str(keyring), str(private)],
                           capture_output=True, text=True)
    assert again.returncode == 1


# --- key identity registry -----------------------------------------------------------------------

def test_key_identity_is_immutable_and_revoked_keys_stay_revoked():
    priv, pub = generate_keypair()
    ring = KeyRing(); ring.add("k1", pub)
    other = generate_keypair()[1]
    with pytest.raises(ProofError):
        ring.add("k1", other)                       # a key id can never be re-pointed at another key
    ring.add("k1", pub)                             # same key again is a no-op
    ring.revoke("k1")
    with pytest.raises(ProofError):
        ring.add("k1", pub, status="active")        # cannot be resurrected
    with pytest.raises(ProofError):
        ring.retire("k1")


@pytest.mark.parametrize("bad", ["", " ", "k" * 65, "bad id", "../k1", None, 7])
def test_malformed_key_ids_fail_closed(bad):
    with pytest.raises(ProofError):
        KeyRing().add(bad, generate_keypair()[1])
    chain, priv = _chain(1)
    ring = KeyRing({"k1": _pub_of(priv)})
    r = dict(chain[0]); r["key_id"] = bad
    ok, why = verify_receipt(r, ring)
    assert not ok                                    # never raises, always rejects


def test_keyring_file_roundtrip_keeps_status_and_reads_legacy_format(tmp_path):
    priv, pub = generate_keypair()
    ring = KeyRing({"k1": pub}); ring.retire("k1")
    f = tmp_path / "keyring.json"; ring.save(f)
    again = KeyRing.load(f)
    assert again.status_of("k1") == "retired" and again.keys["k1"] == pub
    legacy = tmp_path / "legacy.json"; legacy.write_text(json.dumps({"k0": pub}))
    assert KeyRing.load(legacy).status_of("k0") == "active"


# --- chain-head checkpoints ------------------------------------------------------------------------

def test_checkpoint_detects_truncated_chain():
    chain, priv = _chain(3)
    ring = KeyRing({"k1": _pub_of(priv)})
    cp = make_checkpoint(chain, priv, "k1")
    assert verify_chain(chain, ring, cp)["ok"]
    truncated = chain[:2]
    assert verify_chain(truncated, ring)["ok"]                    # a shorter chain alone looks valid
    res = verify_chain(truncated, ring, cp)
    assert not res["ok"] and any("truncated" in e for e in res["errors"])


def test_checkpoint_detects_rewritten_history_and_bad_signature():
    chain, priv = _chain(2)
    ring = KeyRing({"k1": _pub_of(priv)})
    cp = make_checkpoint(chain, priv, "k1")
    forged_cp = dict(cp, count=1)
    assert not verify_checkpoint(forged_cp, ring)[0]
    res = verify_chain(chain, ring, forged_cp)
    assert not res["ok"] and any("checkpoint" in e for e in res["errors"])
    assert verify_checkpoint(cp, KeyRing({"k1": generate_keypair()[1]}))[0] is False


# --- append-only receipt log ---------------------------------------------------------------------

def test_receipt_log_chains_across_appends_and_verifies():
    from crew.proof import ReceiptLog
    from crew.store import SQLiteStore
    store, (priv, pub) = SQLiteStore(), generate_keypair()
    ring = KeyRing({"k1": pub})
    log = ReceiptLog(store, ring, priv, "k1")
    a = log.append(execution_mode="PAPER", strategy_version="v1", market_data_hash="m", policy_hash="p",
                   risk_decision="APPROVED", order_intent_hash="oi1", execution_receipt_hash="ex1")
    b = log.append(execution_mode="PAPER", strategy_version="v1", market_data_hash="m", policy_hash="p",
                   risk_decision="VETOED")
    assert b["previous_receipt_hash"] == receipt_hash(a)
    res = log.verify(log.checkpoint())
    assert res["ok"] and res["count"] == 2, res["errors"]
    with pytest.raises(Exception):
        store.db.execute("DELETE FROM receipts")                 # append-only, enforced by trigger
    with pytest.raises(ProofError):
        ReceiptLog(store, ring, priv, "nope")                    # cannot sign with an unknown key id
    ring.retire("k1")
    with pytest.raises(ProofError):
        ReceiptLog(store, ring, priv, "k1")                      # retired keys stop signing
