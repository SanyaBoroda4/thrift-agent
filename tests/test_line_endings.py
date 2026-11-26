"""WO69 (2026-11-26): the dev PC's working tree had gone CRLF — 178 files, 13,789 changed lines for 1,349 real ones —
and a deploy/quiet.sh with CRLF breaks bash on the Mac ("$'\\r': command not found"): the 8:30 stop and the 2:00 PM
start would fail. Every tracked script and source file is LF, here and on the Mac (.gitattributes: * text=auto
eol=lf, *.sh text eol=lf)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECKED = (".sh", ".py", ".js", ".mjs", ".plist")


def _tracked() -> list[str]:
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def test_no_tracked_script_or_source_file_holds_a_carriage_return():
    files = [p for p in _tracked() if p.endswith(CHECKED) and (ROOT / p).is_file()]
    assert len(files) > 100                                    # the scan really ran over the repository
    bad = [f"{p} ({(ROOT / p).read_bytes().count(b'\r')} CR)" for p in files if b"\r" in (ROOT / p).read_bytes()]
    assert not bad, "CR line endings (convert to LF; .gitattributes keeps them LF):\n" + "\n".join(bad)


def test_the_repository_keeps_lf_in_every_checkout():
    rules = [ln.split() for ln in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    assert ["*", "text=auto", "eol=lf"] in rules and ["*.sh", "text", "eol=lf"] in rules
    out = subprocess.run(["git", "check-attr", "eol", "--", "deploy/quiet.sh", "thrift_agent/quiet.py"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    assert out.count("eol: lf") == 2


def test_every_tracked_shell_script_parses():
    """`bash -n` on each tracked .sh: a CR, or any other syntax slip, fails here before the Mac's launchd runs it."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash here")
    scripts = [p for p in _tracked() if p.endswith(".sh")]
    assert "deploy/quiet.sh" in scripts
    bad = {}
    for p in scripts:
        r = subprocess.run([bash, "-n", p], cwd=ROOT, capture_output=True, text=True)
        if r.returncode != 0:
            bad[p] = (r.stderr or r.stdout).strip()[:300]
    assert not bad, bad
