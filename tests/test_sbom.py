"""The SBOM must list every pinned dependency, deterministically, with valid purls."""
from pathlib import Path

from scripts import sbom

ROOT = Path(__file__).resolve().parent.parent


def test_sbom_lists_every_pinned_requirement():
    lock = (ROOT / "requirements.lock").read_text()
    pins = sbom.parse_lock(lock)
    doc = sbom.build(lock, version="1.2.3", timestamp="2026-01-01T00:00:00+00:00")
    assert doc["bomFormat"] == "CycloneDX" and doc["specVersion"] == "1.5"
    names = {c["name"]: c["version"] for c in doc["components"]}
    assert len(names) == len(pins) and all(names[n] == v for n, v in pins)
    assert all(c["purl"].startswith("pkg:pypi/") and c["bom-ref"] == c["purl"] for c in doc["components"])
    assert doc["metadata"]["component"]["version"] == "1.2.3"
    assert sbom.build(lock, version="1.2.3", timestamp="2026-01-01T00:00:00+00:00") == doc   # deterministic


def test_sbom_ignores_comments_and_blank_lines():
    assert sbom.parse_lock("# comment\n\nfastapi==1.0.0\n  # indented comment\n") == [("fastapi", "1.0.0")]
