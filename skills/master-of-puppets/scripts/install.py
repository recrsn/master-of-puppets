#!/usr/bin/env python3
"""Install master-of-puppets skills, migrate state dir, and optionally deploy T3 workflows."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent
SKILLS_SRC = SCRIPTS.parents[1]
REPO_ROOT = SKILLS_SRC.parent
WORKFLOWS_SRC = SCRIPTS.parent / "references" / "hosts" / "t3-workflows"
LEGACY_HELPERS = ("moplib.py", "coordinator.py", "puppet.py", "server.py")


def resolve_state_dir(home=None, migrate=False):
    """Return the master-of-puppets state directory, migrating legacy machine-leases if requested."""
    explicit = os.environ.get("MOP_STATE_DIR")
    if explicit:
        return Path(os.path.expanduser(explicit))
    base = Path(os.path.expanduser("~") if home is None else home) / ".local" / "state"
    target = base / "master-of-puppets"
    legacy = base / "machine-leases"
    if migrate and legacy.exists() and not target.exists():
        base.mkdir(parents=True, exist_ok=True)
        os.rename(legacy, target)
        print(f"migrated {legacy} -> {target}")
    return target


def skill_roles(skills_src=SKILLS_SRC):
    roles = sorted(
        entry.name for entry in Path(skills_src).iterdir()
        if entry.is_dir() and (entry / "SKILL.md").is_file()
    )
    if not roles:
        raise SystemExit(f"no role skill directories found under {skills_src}")
    return roles


def detect_skill_roots(skills_src=SKILLS_SRC, home=None):
    """Return [(dst_root, mode, link_base)] for detected provider skill roots."""
    home_dir = Path(os.path.expanduser("~") if home is None else home).resolve()
    roots = []
    seen = set()

    def add(path, mode, link_base=None):
        key = os.path.realpath(path) if path.exists() else os.path.abspath(path)
        if key not in seen:
            seen.add(key)
            roots.append((path, mode, link_base))

    agents_skills = home_dir / ".agents" / "skills"
    claude_skills = home_dir / ".claude" / "skills"
    for root in (agents_skills, claude_skills):
        existing = root / "master-of-puppets"
        if not (root.is_dir() and (existing.is_symlink() or existing.is_dir())):
            continue
        if existing.is_symlink():
            raw = os.readlink(existing)
            resolved_parent = os.path.normpath(os.path.join(root, os.path.dirname(raw)))
            if root == claude_skills and agents_skills.is_dir() and os.path.realpath(resolved_parent) == os.path.realpath(agents_skills):
                add(root, "symlink", (agents_skills, not os.path.isabs(raw)))
            else:
                add(root, "symlink", (Path(skills_src), False))
        else:
            add(root, "copy")

    gemini_cfg = home_dir / ".gemini" / "config"
    if gemini_cfg.is_dir():
        add(gemini_cfg / "skills", "copy")

    t3_agy = home_dir / ".t3" / "userdata" / "providers" / "antigravity"
    if t3_agy.is_dir():
        for entry in sorted(t3_agy.iterdir()):
            sk = entry / "config" / "skills"
            if sk.is_dir():
                add(sk, "copy")

    return roots


def sync_skills_symlinks(skills_src, dst_root, link_base=None):
    base_dir, relative = link_base if link_base else (Path(skills_src), False)
    Path(dst_root).mkdir(parents=True, exist_ok=True)
    for role in skill_roles(skills_src):
        target_abs = Path(base_dir) / role
        target = os.path.relpath(target_abs, dst_root) if relative else str(target_abs)
        dst = Path(dst_root) / role
        if dst.is_symlink() and os.path.realpath(dst) == os.path.realpath(target_abs):
            print(f"up to date {dst}")
            continue
        if dst.is_symlink():
            dst.unlink()
        elif dst.exists():
            continue
        os.symlink(target, dst)
        print(f"linked {dst} -> {target}")


def sync_skills_dir(skills_src, dst_root):
    roles = skill_roles(skills_src)
    Path(dst_root).mkdir(parents=True, exist_ok=True)
    for role in roles:
        src = Path(skills_src) / role
        dst = Path(dst_root) / role
        if not dst.is_symlink() and dst.exists() and os.path.realpath(src) == os.path.realpath(dst):
            print(f"skipped {dst} (same as source)")
            continue
        tmp = Path(f"{dst}.{os.getpid()}.tmp")
        old = Path(f"{dst}.{os.getpid()}.old")
        if tmp.exists():
            shutil.rmtree(tmp)
        shutil.copytree(src, tmp, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if dst.is_symlink():
            dst.unlink()
            os.replace(tmp, dst)
        elif dst.is_dir():
            if old.exists():
                shutil.rmtree(old)
            os.replace(dst, old)
            try:
                os.replace(tmp, dst)
            except OSError:
                os.replace(old, dst)
                raise
            shutil.rmtree(old)
        else:
            os.replace(tmp, dst)
        print(f"synced {dst}")


def install_via_npx(repo_root=REPO_ROOT, skills_src=SKILLS_SRC, agents=("claude-code", "codex")):
    roles = skill_roles(skills_src)
    cmd = ["npx", "-y", "skills", "add", str(repo_root)]
    for role in roles:
        cmd.extend(["--skill", role])
    cmd.append("-g")
    for agent in agents:
        cmd.extend(["-a", agent])
    cmd.append("-y")
    subprocess.check_call(cmd)


def deploy_workflows(home=None):
    home_dir = Path(os.path.expanduser("~") if home is None else home)
    wf_dir = home_dir / ".t3" / "workflows"
    mop_dir = wf_dir / "mop"
    mop_dir.mkdir(parents=True, exist_ok=True)
    copies = [
        (WORKFLOWS_SRC / "mop" / "core.ts", mop_dir / "core.ts", 0o600),
        (WORKFLOWS_SRC / "mop" / "coord.py", mop_dir / "coord.py", 0o644),
        (WORKFLOWS_SRC / "coordinator.ts", wf_dir / "coordinator.ts", 0o600),
    ]
    for src, dst, mode in copies:
        if not src.is_file():
            continue
        shutil.copyfile(src, dst)
        os.chmod(dst, mode)
        print(f"deployed {dst}")


def git_head(path):
    out = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else None


def check_rollback(state_dir, here):
    source_file = Path(state_dir) / "source.json"
    if not source_file.is_file():
        return None
    try:
        prev = json.loads(source_file.read_text())
    except (OSError, ValueError):
        return None
    old, new = prev.get("commit"), git_head(here)
    if not (old and new) or old == new:
        return None
    out = subprocess.run(
        ["git", "-C", str(here), "merge-base", "--is-ancestor", new, old],
        capture_output=True,
    )
    if out.returncode != 0:
        return None
    return f"this copy is at {new[:12]}, older than installed {old[:12]} (from {prev.get('path')})"


def cleanup_legacy_helpers(state_dir):
    for name in LEGACY_HELPERS:
        p = Path(state_dir) / name
        if p.is_file() or p.is_symlink():
            p.unlink()
            print(f"removed legacy helper {p}")


def run_install(
    home=None,
    copy_skills=(),
    sync_skills=True,
    via_npx=False,
    workflows=None,
    force=False,
):
    state_dir = resolve_state_dir(home=home, migrate=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    if not force:
        reason = check_rollback(state_dir, SCRIPTS)
        if reason:
            raise SystemExit(f"refusing rollback: {reason} (pass --force to override)")

    head = git_head(SCRIPTS)
    print(f"installing {(head or 'local')[:12]} from {REPO_ROOT}")
    cleanup_legacy_helpers(state_dir)

    if via_npx:
        install_via_npx(REPO_ROOT, SKILLS_SRC)

    if sync_skills:
        for root, mode, link_base in detect_skill_roots(SKILLS_SRC, home=home):
            if mode == "symlink":
                sync_skills_symlinks(SKILLS_SRC, root, link_base=link_base)
            else:
                sync_skills_dir(SKILLS_SRC, root)
        for extra in copy_skills:
            sync_skills_dir(SKILLS_SRC, Path(os.path.expanduser(extra)))

    home_dir = Path(os.path.expanduser("~") if home is None else home)
    should_deploy_wf = workflows if workflows is not None else (home_dir / ".t3" / "workflows" / "coordinator.ts").is_file()
    if should_deploy_wf:
        deploy_workflows(home=home)

    source_data = {
        "commit": head,
        "path": str(REPO_ROOT),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (state_dir / "source.json").write_text(json.dumps(source_data, indent=2) + "\n")
    return state_dir


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--via-npx", action="store_true", help="Run npx skills add for claude-code and codex before syncing copies")
    p.add_argument("--copy-skills", action="append", default=[], metavar="DIR", help="Sync real copies of all role skills into DIR")
    p.add_argument("--no-sync-skills", action="store_true", help="Skip syncing detected skill roots")
    wf = p.add_mutually_exclusive_group()
    wf.add_argument("--workflows", dest="workflows", action="store_true", default=None, help="Deploy T3 workflow coordinator files into ~/.t3/workflows/")
    wf.add_argument("--no-workflows", dest="workflows", action="store_false", help="Skip deploying T3 workflow files")
    p.add_argument("--force", action="store_true", help="Allow installing an older commit")
    args = p.parse_args(argv)
    run_install(
        copy_skills=args.copy_skills,
        sync_skills=not args.no_sync_skills,
        via_npx=args.via_npx,
        workflows=args.workflows,
        force=args.force,
    )


if __name__ == "__main__":
    main()
