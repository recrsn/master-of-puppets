"""Verify an installation from a Git checkout against the requested full commit SHA."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import urlopen

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import moplib


def verify(commit, skills_root):
    def git(*args):
        return subprocess.check_output(["git", "-C", SCRIPTS, *args])

    if git("rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError("checkout HEAD differs from the requested SHA")
    installed = json.loads(Path(moplib.SOURCE).read_text())["commit"]
    if installed != commit:
        raise ValueError(f"installed commit {installed} differs from {commit}")

    files = git("ls-tree", "--full-tree", "-rz", "--name-only", commit + ":skills").rstrip(b"\0").split(b"\0")
    if not files[0]:
        raise ValueError("requested commit contains no skill files")
    for entry in files:
        name = os.fsdecode(entry)
        expected = git("show", f"{commit}:skills/{name}")
        path = skills_root / name
        if path.read_bytes() != expected:
            raise ValueError(f"installed skill file differs: {path}")
    for name in moplib.FILES:
        path = Path(moplib.DIR, name)
        if path.read_bytes() != git("show", f"{commit}:skills/master-of-puppets/scripts/{name}"):
            raise ValueError(f"live helper differs: {path}")
    with urlopen(moplib.server_url("/health"), timeout=5) as response:
        health = response.read().decode().strip()
        if response.status != 200 or not re.fullmatch(r"ok [0-9]+", health):
            raise ValueError(f"unexpected health response: HTTP {response.status} {health!r}")
    print(f"Verified {installed}, {len(files)} skill files, {len(moplib.FILES)} live helpers, HTTP 200 {health}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", help="full SHA the sender requested")
    parser.add_argument("skills_root", type=Path, help="active directory containing the three installed role skills")
    args = parser.parse_args()
    try:
        verify(args.commit, args.skills_root)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Verification failed: {error}")
