"""Thin CLI for the stateless decision-model T3 workflow coordinator."""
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


def start_and_wait(config, workflow, key, payload, wait=False):
    res = t3(config, "start", workflow, "--key", key, "--input", json.dumps(payload))
    run = res["run"]
    if wait:
        for delay in (0.3, 0.7, 1.5, 3, 5):
            if run["status"] not in ("running", "queued"):
                break
            time.sleep(delay)
            run = t3(config, "show", run["runId"])["run"]
    out = {"runId": run["runId"], "status": run["status"], "result": run.get("result")}
    if run.get("detail") and run["status"] != "completed":
        out["detail"] = run["detail"]
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s_send = sub.add_parser("send", help="Send a plain message to the coordinator")
    s_send.add_argument("message")
    s_send.add_argument("--from", dest="sender", default=None)
    s_send.add_argument("--thread", default=None)
    s_send.add_argument("--env", dest="from_env", default=None)
    s_send.add_argument("--pr-url", default=None)
    s_send.add_argument("--pr-head", default=None)
    s_send.add_argument("--pr-base", default=None)
    s_send.add_argument("--pr-project", default=None)
    s_send.add_argument("--pr-req", default=None)
    s_send.add_argument("--key", default=None)
    s_send.add_argument("--wait", action="store_true")

    s_pup = sub.add_parser("puppet", help="Add, update, park, unpark, or remove a puppet")
    s_pup.add_argument("op", choices=["upsert", "park", "unpark", "remove"])
    s_pup.add_argument("name")
    s_pup.add_argument("--thread", default=None)
    s_pup.add_argument("--env", default=None)
    s_pup.add_argument("--role", choices=["goal", "ws", "scout"], default=None)
    s_pup.add_argument("--topics", default=None, help="Comma-separated routing topics")
    s_pup.add_argument("--project", default=None)
    s_pup.add_argument("--notes", default=None)

    s_rule = sub.add_parser("rule", help="Add or remove a structured routing rule")
    s_rule.add_argument("op", choices=["add", "remove"])
    s_rule.add_argument("id")
    s_rule.add_argument("--match", default=None)
    s_rule.add_argument(
        "--target",
        default=None,
        help="Target route: 'master' or a registered puppet name (not an action name)",
    )
    s_rule.add_argument("--severity", choices=["P0", "P1", "P2"], default=None)
    s_rule.add_argument("--priority", type=int, default=None)

    sub.add_parser("state", help="Print live puppets, rules, and ROUTING.md path")

    s_out = sub.add_parser("outbox", help="Inspect, acknowledge, or flush queued Master outbox items")
    s_out.add_argument("op", choices=["list", "ack", "flush"])
    s_out.add_argument("ids", nargs="*", help="Outbox item IDs (for ack/flush)")
    s_out.add_argument("--all", action="store_true", help="Include acked items (list) or all pending items (ack)")
    s_out.add_argument("--delete", action="store_true", help="Delete store key on ack instead of marking acked")
    s_out.add_argument("--wait", action="store_true", help="Wait for flush workflow to finish")

    a = p.parse_args()
    cfg = load_config()
    wf = "mop-" + cfg["space"]

    if a.cmd == "state":
        path = "mop/" + cfg["space"] + "/state"
        rows = t3(cfg, "store", "list", path)
        state = next((r["value"] for r in rows if r["key"] == path), {"revision": 0, "puppets": {}, "rules": []})
        routing_file = cfg.get("routingFile") or str(ROOT / "ROUTING.md")
        print(json.dumps({"routingFile": routing_file, "state": state}, indent=2))
        return

    if a.cmd == "outbox":
        prefix = "mop/" + cfg["space"] + "/outbox/master/"
        rows = t3(cfg, "store", "list", prefix)
        items = [r["value"] for r in rows if isinstance(r.get("value"), dict) and r["key"].startswith(prefix)]
        items.sort(key=lambda x: x.get("createdAt", 0))
        if a.op == "list":
            shown = items if a.all else [x for x in items if x.get("status") == "pending"]
            print(json.dumps({"pending": sum(1 for x in items if x.get("status") == "pending"), "items": shown}, indent=2))
            return
        if a.op == "ack":
            targets = (
                [x["id"] for x in items if x.get("status") == "pending"]
                if a.all
                else list(a.ids)
            )
            if not targets:
                print(json.dumps({"acked": []}))
                return
            by_id = {x.get("id"): x for x in items}
            acked = []
            for item_id in targets:
                if item_id not in by_id:
                    continue
                key = prefix + item_id
                if a.delete:
                    subprocess.check_call([cfg.get("cli", "t3"), "workflow", "store", "delete", key], timeout=30)
                else:
                    updated = dict(by_id[item_id], status="acked", ackedAt=int(time.time() * 1000))
                    subprocess.check_call(
                        [cfg.get("cli", "t3"), "workflow", "store", "set", key, json.dumps(updated)],
                        timeout=30,
                    )
                acked.append(item_id)
            print(json.dumps({"acked": acked, "deleted": bool(a.delete)}))
            return
        if a.op == "flush":
            targets = list(a.ids) or [x["id"] for x in items if x.get("status") == "pending"]
            if not targets:
                print(json.dumps({"status": "empty", "flushed": 0}))
                return
            key = "outbox-flush-" + hashlib.sha256(
                json.dumps([targets, int(time.time() * 1000)], sort_keys=True).encode()
            ).hexdigest()[:24]
            res = start_and_wait(cfg, wf + "-outbox-flush", key, {"ids": targets}, wait=a.wait)
            print(json.dumps(res))
            return

    if a.cmd == "send":
        from_thread = a.thread or os.environ.get("T3CODE_THREAD_ID")
        sender = a.sender or from_thread or "caller"
        payload = {"from": sender, "message": a.message}
        if from_thread:
            payload["fromThread"] = from_thread
        if a.from_env:
            payload["fromEnvironment"] = a.from_env
        if a.pr_url:
            pr = {"url": a.pr_url}
            if a.pr_head:
                pr["head"] = a.pr_head
            if a.pr_base:
                pr["base"] = a.pr_base
            if a.pr_project:
                pr["project"] = a.pr_project
            if a.pr_req:
                pr["requirements"] = a.pr_req
            payload["pr"] = pr
        key = a.key or "msg-" + hashlib.sha256(
            json.dumps([payload, int(time.time() * 1000)], sort_keys=True).encode()
        ).hexdigest()[:24]
        res = start_and_wait(cfg, wf, key, payload, wait=a.wait)
        print(json.dumps(res))
        return

    if a.cmd == "puppet":
        op_map = {
            "upsert": "upsert_puppet",
            "park": "park_puppet",
            "unpark": "unpark_puppet",
            "remove": "remove_puppet",
        }
        payload = {"kind": op_map[a.op], "name": a.name}
        if a.thread:
            payload["thread"] = a.thread
        if a.env is not None:
            payload["environment"] = None if a.env == "" else a.env
        if a.role:
            payload["role"] = a.role
        if a.topics is not None:
            payload["topics"] = [t.strip() for t in a.topics.split(",") if t.strip()]
        if a.project:
            payload["project"] = a.project
        if a.notes is not None:
            payload["notes"] = a.notes
        key = "state-" + hashlib.sha256(
            json.dumps([payload, int(time.time() * 1000)], sort_keys=True).encode()
        ).hexdigest()[:24]
        res = start_and_wait(cfg, wf + "-state", key, payload, wait=True)
        print(json.dumps(res))
        if res["status"] != "completed":
            sys.exit(2)
        return

    if a.cmd == "rule":
        payload = {"kind": "add_rule" if a.op == "add" else "remove_rule", "id": a.id}
        if a.op == "add":
            if not a.match or not a.target:
                raise SystemExit("rule add requires --match and --target")
            if a.target != "master":
                path = "mop/" + cfg["space"] + "/state"
                rows = t3(cfg, "store", "list", path)
                state = next((r["value"] for r in rows if r["key"] == path), {"puppets": {}})
                puppets = state.get("puppets") if isinstance(state, dict) else {}
                if a.target not in (puppets or {}):
                    raise SystemExit(
                        f"rule add: --target {a.target!r} must be 'master' or a registered puppet name"
                    )
            payload["match"] = a.match
            payload["target"] = a.target
            if a.severity:
                payload["severity"] = a.severity
            if a.priority is not None:
                payload["priority"] = a.priority
        key = "state-" + hashlib.sha256(
            json.dumps([payload, int(time.time() * 1000)], sort_keys=True).encode()
        ).hexdigest()[:24]
        res = start_and_wait(cfg, wf + "-state", key, payload, wait=True)
        print(json.dumps(res))
        if res["status"] != "completed":
            sys.exit(2)


if __name__ == "__main__":
    main()
