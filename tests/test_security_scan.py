"""The CI secret scan must pass on this repository and must catch a planted credential."""
import subprocess

from scripts import check_secrets


def test_repository_has_no_committed_credentials():
    assert check_secrets.scan() == []


def test_scan_detects_a_planted_key(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "leak.txt").write_text("token = " + "ghp_" + "A" * 36 + "\n")
    subprocess.run(["git", "add", "leak.txt"], cwd=tmp_path, check=True)
    hits = check_secrets.scan(tmp_path)
    assert hits and hits[0][0] == "leak.txt" and hits[0][2] == "github_token"
