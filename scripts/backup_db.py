"""Consistent SQLite backup, verification and restore for the append-only ledger store.

Usage:
    python scripts/backup_db.py backup  <source.db> <out_dir>
    python scripts/backup_db.py verify  <backup_dir>
    python scripts/backup_db.py restore <backup_dir> <target.db>

`backup` uses sqlite3's online backup API (a consistent copy while the store is open in WAL mode) and
writes manifest.json with the sha256, byte size and per-table row counts. `verify` recomputes them
and fails on any mismatch. `restore` refuses to overwrite an existing file.
"""
from __future__ import annotations

import argparse, hashlib, json, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path

TABLES = ("trace", "ledger", "risk_events", "audit_log", "receipts", "order_events", "leases")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()


def _counts(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # table names come from the fixed TABLES constant and are checked against sqlite_master first
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES if t in names}  # nosec B608
    finally: con.close()


def backup(source: str | Path, out_dir: str | Path) -> Path:
    source, out = Path(source), Path(out_dir)
    if not source.exists(): raise FileNotFoundError(source)
    out.mkdir(parents=True, exist_ok=True)
    dest = out / "store.sqlite"
    if dest.exists(): raise FileExistsError(f"{dest} exists; use a new directory")
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(dest)
        with dst: src.backup(dst)
        dst.close()
    finally: src.close()
    manifest = {"schema": "crew-backup/v1", "created_at": datetime.now(timezone.utc).isoformat(),
                "source": str(source), "file": dest.name, "bytes": dest.stat().st_size,
                "sha256": _sha256(dest), "rows": _counts(dest)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
    return dest


def verify(backup_dir: str | Path) -> dict:
    d = Path(backup_dir)
    m = json.loads((d / "manifest.json").read_text())
    f = d / m["file"]
    errors = []
    if not f.exists(): errors.append("backup file missing")
    else:
        if f.stat().st_size != m["bytes"]: errors.append("size mismatch")
        if _sha256(f) != m["sha256"]: errors.append("sha256 mismatch")
        if not errors and _counts(f) != m["rows"]: errors.append("row counts differ from the manifest")
    return {"ok": not errors, "errors": errors, "rows": m.get("rows", {}), "sha256": m.get("sha256")}


def restore(backup_dir: str | Path, target: str | Path) -> Path:
    res = verify(backup_dir)
    if not res["ok"]: raise ValueError("backup failed verification: " + "; ".join(res["errors"]))
    target = Path(target)
    if target.exists(): raise FileExistsError(f"{target} exists; refusing to overwrite")
    src = Path(backup_dir) / "store.sqlite"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(src.read_bytes())
    if _sha256(target) != res["sha256"]: raise ValueError("restored copy does not match the manifest")
    return target


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=["backup", "verify", "restore"])
    ap.add_argument("paths", nargs="+")
    a = ap.parse_args(argv)
    if a.action == "backup":
        if len(a.paths) != 2: ap.error("backup <source.db> <out_dir>")
        print("backup written to", backup(*a.paths)); return 0
    if a.action == "verify":
        if len(a.paths) != 1: ap.error("verify <backup_dir>")
        res = verify(a.paths[0]); print(json.dumps(res)); return 0 if res["ok"] else 1
    if len(a.paths) != 2: ap.error("restore <backup_dir> <target.db>")
    print("restored to", restore(*a.paths)); return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
