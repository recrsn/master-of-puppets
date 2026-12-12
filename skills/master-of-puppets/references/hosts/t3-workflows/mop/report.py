#!/usr/bin/env python3
"""Backwards-compatible intake shim forwarding legacy report.py calls to coord.py / mop-<space>."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent


def load_config():
    return json.loads((ROOT / "local.json").read_text())


def t3(config, *args):
    out = subprocess.check_output(
        [config.get("cli", "t3"), "workflow", *args, "--json"], timeout=30
    )
    return json.loads(out)


def load_state(config):
    path = "mop/" + config["space"] + "/state"
    rows = t3(config, "store", "list", path)
    return next(
        (r["value"] for r in rows if r["key"] == path),
        {"revision": 0, "puppets": {}, "rules": []},
    )


def resolve_member(state, thread):
    if not thread:
        return None, None
    for name, info in state.get("puppets", {}).items():
        if info.get("thread") == thread:
            return name, info
    return None, None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "kind",
        choices="whoami topics join update blocker decision alert verify merge deploy receipt idle leave done".split(),
    )
    for arg in ("id", "task", "sha", "topic", "priority", "pr", "requirements", "note"):
        p.add_argument("--" + arg)
    p.add_argument("--waiting", action="store_true")
    a = p.parse_args()

    cfg = load_config()
    thread = os.environ.get("T3CODE_THREAD_ID")
    state = load_state(cfg)
    member, info = resolve_member(state, thread)

    if a.kind == "whoami":
        print(
            json.dumps(
                {
                    "member": member,
                    "role": (info or {}).get("role"),
                    "status": (info or {}).get("status"),
                    "topics": (info or {}).get("topics", []),
                    "thread": thread,
                    "routingFile": cfg.get("routingFile") or str(ROOT / "ROUTING.md"),
                }
            )
        )
        return

    if a.kind == "topics":
        topics = sorted(
            {
                t
                for info_item in state.get("puppets", {}).values()
                if info_item.get("status") == "active"
                for t in info_item.get("topics", [])
            }
        )
        print(json.dumps({"topics": topics, "revision": state.get("revision", 0)}))
        return

    sender = member or thread or "caller"
    parts = [f"[{a.kind}]"]
    if a.priority:
        parts.append(f"priority={a.priority}")
    if a.topic:
        parts.append(f"topic={a.topic}")
    if a.task:
        parts.append(f"task={a.task}")
    if a.pr:
        parts.append(f"pr={a.pr}")
    if a.sha:
        parts.append(f"sha={a.sha}")
    if a.waiting:
        parts.append("waiting=true")
    if a.requirements:
        parts.append(f"requirements={a.requirements}")
    if a.note:
        parts.append(a.note.strip())

    payload = {"from": sender, "message": " ".join(parts)}
    if thread:
        payload["fromThread"] = thread
    if a.pr and a.pr.startswith("https://"):
        pr = {"url": a.pr}
        if a.sha:
            pr["head"] = a.sha
        if a.requirements:
            pr["requirements"] = a.requirements
        payload["pr"] = pr

    raw_key = f"{sender}:{a.id}" if a.id else None
    key = (
        raw_key
        if raw_key and len(raw_key) <= 160 and all(c.isascii() and (c.isalnum() or c in "._:-") for c in raw_key)
        else "rep-"
        + hashlib.sha256(
            json.dumps([payload, int(time.time() * 1000)], sort_keys=True).encode()
        ).hexdigest()[:24]
    )

    res = t3(cfg, "start", "mop-" + cfg["space"], "--key", key, "--input", json.dumps(payload))
    run = res["run"]
    print(
        json.dumps(
            {
                "run": run["runId"],
                "key": key,
                "state": run["status"],
                "intake": (run.get("result") or {}).get("status"),
                "note": "Forwarded via stateless coordinator (prefer coord.py send).",
            }
        )
    )


if __name__ == "__main__":
    main()
