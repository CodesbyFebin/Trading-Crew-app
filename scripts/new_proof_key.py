"""Create an Ed25519 signing key for crew-proof/v1 receipts and register its public half.

Usage:
    python scripts/new_proof_key.py <key_id> <keyring.json> <private_key_file>

The private key is written to <private_key_file> with mode 600 and never goes into the repository;
only the public key is added to the keyring. Rotating means running this again with a new key_id:
new receipts are signed with the new key while old receipts keep verifying under the old key id.
"""
from __future__ import annotations
import os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crew.proof import KeyRing, generate_keypair  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(__doc__.strip().splitlines()[2].strip()); return 2
    key_id, keyring_path, private_path = argv[1], Path(argv[2]), Path(argv[3])
    if private_path.exists(): print(f"refusing to overwrite existing private key {private_path}"); return 1
    priv, pub = generate_keypair()
    ring = KeyRing.load(keyring_path) if keyring_path.exists() else KeyRing()
    ring.add(key_id, pub); ring.save(keyring_path)
    fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f: f.write(priv)
    print(f"key_id {key_id} added to {keyring_path}; private key written to {private_path} (mode 600)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
