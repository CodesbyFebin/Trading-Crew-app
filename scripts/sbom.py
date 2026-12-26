"""Generate a CycloneDX 1.5 SBOM for the pinned dependency lock.

Usage:  python scripts/sbom.py [--lock requirements.lock] [--out sbom.cdx.json]

Every `name==version` line of the lock becomes one library component with a pypi purl; the
application itself is the metadata component. Output is deterministic for a given lock and
timestamp, so two runs can be compared.
"""
from __future__ import annotations

import argparse, hashlib, json, re, sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s;]+)$")


def parse_lock(text: str) -> list[tuple[str, str]]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"): continue
        m = PIN.match(line)
        if m: out.append((m.group(1), m.group(2)))
    return out


def purl(name: str, version: str) -> str:
    return f"pkg:pypi/{name.lower().replace('_', '-')}@{version}"


def provenance() -> list[dict]:
    """Build provenance from the GitHub Actions environment when present (empty elsewhere)."""
    import os
    env = {"commit": os.environ.get("GITHUB_SHA", ""), "ref": os.environ.get("GITHUB_REF", ""),
           "run_id": os.environ.get("GITHUB_RUN_ID", ""), "run_url": os.environ.get("GITHUB_SERVER_URL", "") and
           (os.environ.get("GITHUB_SERVER_URL", "") + "/" + os.environ.get("GITHUB_REPOSITORY", "") + "/actions/runs/"
            + os.environ.get("GITHUB_RUN_ID", "")) if os.environ.get("GITHUB_RUN_ID") else ""}
    return [{"name": f"build:{k}", "value": v} for k, v in env.items() if v]


def build(lock_text: str, *, version: str = "0.0.0", timestamp: str | None = None,
          extra_locks: list[str] | None = None) -> dict:
    pins = list(parse_lock(lock_text))
    for text in (extra_locks or []):
        for n, v in parse_lock(text):
            if (n, v) not in pins: pins.append((n, v))
    comps = [{"type": "library", "name": n, "version": v, "purl": purl(n, v),
              "bom-ref": purl(n, v)} for n, v in pins]
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
        "metadata": {"timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
                     "tools": [{"vendor": "Trading Crew", "name": "crew-sbom", "version": "1"}],
                     "component": {"type": "application", "name": "trading-crew", "version": version,
                                   "bom-ref": f"pkg:generic/trading-crew@{version}"},
                     "properties": [{"name": "lock:sha256",
                                     "value": hashlib.sha256(lock_text.encode()).hexdigest()}] + provenance()},
        "components": comps,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lock", default=str(ROOT / "requirements.lock"))
    ap.add_argument("--out", default="sbom.cdx.json")
    ap.add_argument("--version", default="0.0.0")
    ap.add_argument("--extra", action="append", default=[],
                    help="another pinned requirements file to merge (e.g. a desktop pip freeze lock)")
    a = ap.parse_args(argv)
    extras = [Path(x).read_text() for x in a.extra if Path(x).exists()]
    doc = build(Path(a.lock).read_text(), version=a.version, extra_locks=extras)
    Path(a.out).write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    print(f"wrote {a.out}: {len(doc['components'])} components")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
