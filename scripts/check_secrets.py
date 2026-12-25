"""Minimal committed-secret scan used by the CI security job.

Scans files that git tracks (so ignored runtime output is skipped) for the shapes of credentials
that must never be committed. Prints every hit and exits 1 when anything matches.
"""
from __future__ import annotations
import re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = {
    "aws_access_key_id": re.compile(r"AKIA[0-9A-Z]{16}"),
    "github_token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    "sk_style_key": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{20,}\b"),
    "private_key_block": re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    "slack_token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
}
# Files that hold the patterns themselves as text.
ALLOW = {"scripts/check_secrets.py", "tests/test_security_scan.py"}
MAX_BYTES = 2_000_000


def tracked_files(root: Path = ROOT) -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True)
    return [line for line in out.stdout.splitlines() if line]


def scan(root: Path = ROOT) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for rel in tracked_files(root):
        if rel in ALLOW: continue
        p = root / rel
        if not p.is_file() or p.stat().st_size > MAX_BYTES: continue
        try: text = p.read_text(errors="ignore")
        except OSError: continue
        for name, rx in PATTERNS.items():
            for m in rx.finditer(text):
                hits.append((rel, text.count("\n", 0, m.start()) + 1, name))
    return hits


if __name__ == "__main__":
    found = scan()
    for rel, line, name in found: print(f"{rel}:{line}: {name}")
    print(f"secret scan: {len(found)} hit(s)")
    sys.exit(1 if found else 0)
