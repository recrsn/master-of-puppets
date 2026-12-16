#!/usr/bin/env python3
"""Verify an installation from a Git checkout against the requested full commit SHA."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent


def state_dir():
    explicit = os.environ.get("MOP_STATE_DIR")
    if explicit:
        return Path(os.path.expanduser(explicit))
    return Path.home() / ".local" / "state" / "master-of-puppets"


def verify(commit, skills_roots):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(SCRIPTS), *args])

    if isinstance(skills_roots, (str, Path)):
        skills_roots = [Path(skills_roots)]
    else:
        skills_roots = [Path(root) for root in skills_roots]
    if not skills_roots:
        raise ValueError("at least one skills_root is required")

    if git("rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError("checkout HEAD differs from the requested SHA")
    source_path = state_dir() / "source.json"
    installed = json.loads(source_path.read_text())["commit"]
    if installed != commit:
        raise ValueError(f"installed commit {installed} differs from {commit}")

    files = git("ls-tree", "--full-tree", "-rz", "--name-only", commit + ":skills").rstrip(b"\0").split(b"\0")
    if not files[0]:
        raise ValueError("requested commit contains no skill files")
    expected_files = [(os.fsdecode(entry), git("show", f"{commit}:skills/{os.fsdecode(entry)}")) for entry in files]
    for skills_root in skills_roots:
        for name, expected in expected_files:
            path = skills_root / name
            if path.read_bytes() != expected:
                raise ValueError(f"installed skill file differs: {path}")
    roots_note = f" across {len(skills_roots)} roots" if len(skills_roots) > 1 else ""
    print(f"Verified {installed}, {len(files)} skill files{roots_note}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", help="full SHA the sender requested")
    parser.add_argument("skills_roots", nargs="+", type=Path,
                        help="active directory(ies) containing the installed role skills")
    args = parser.parse_args()
    try:
        verify(args.commit, args.skills_roots)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Verification failed: {error}")
