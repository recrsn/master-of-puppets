"""Submit and inspect user requests on a trusted workflow host."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def execute(config, data):
    def cli(*args):
        return json.loads(subprocess.check_output(
            [config.get("cli", "t3"), "workflow", *args, "--json"], timeout=30))

    def read(key):
        path = "mop/" + config["space"] + "/" + key
        return next((row["value"] for row in cli("store", "list", path)
                     if row["key"] == path), {})

    kind = data["kind"]
    master = data["thread"] == config["master"]
    require(master or any(m["thread"] == data["thread"] for m in config["members"].values()),
            "Unregistered caller")
    host = data["host"]
    if config.get("masterEnvironment"):
        require(kind in ("ack", "complete") and host == "local", "Use the master host for intake")
        owner = data.get("owner")
        topic = data.get("topic")
        task = data.get("task")
        rules = read("rules")
        live = read("roster")["members"].get(owner, {})
        member = config["members"].get(owner, {})
        require(owner and topic and rules["routes"].get(topic) == owner
                and member.get("role") == "owner" and owner not in rules["parked"]
                and member["thread"] == live.get("thread") == data["thread"]
                and live.get("status") in ("active", "idle", "waiting")
                and (not task or config["tasks"].get(task, {}).get("owner") == owner),
                "Route changed or unavailable. Hold and report the gap to the master.")
        require(len(data["note"]) <= 2000 and data["note"].strip(), "Supply concise evidence")
        payload = {k: data[k] for k in ("kind", "id", "owner", "topic", "note")}
        key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        return {"packet": dict(environmentId=config["masterEnvironment"], threadId=config["master"],
                               clientRequestId="reply-" + key, mode="queue",
                               message="Linked request reply. Verify sender and record on master. "
                                       + json.dumps(payload))}
    if kind == "routes":
        require(master, "Only the master can select a route")
        rules = read("rules")
        if host != "local":
            catalog = rules.get("linked", {}).get(host)
            target = config.get("linkedHosts", {}).get(host)
            require(catalog and target and target["environmentId"] == catalog["environmentId"],
                    "Unknown or changed linked environment")
            return catalog
        members = read("roster")["members"]
        return {topic: dict(owner=owner, tasks=[k for k, t in config["tasks"].items()
                                               if t["owner"] == owner],
                            status=members.get(owner, {}).get("status"),
                            parked=owner in rules["parked"], revision=rules["revision"])
                for topic, owner in rules["routes"].items()}
    if kind == "status":
        row = read("roster").get("requests", {}).get(data["id"])
        require(row and row["host"] == host and (master or (host == "local" and row["thread"] == data["thread"])), "Unknown request")
        return dict(row, runs={k: cli("show", row[k])["run"]["status"]
                               for k in ("dispatch", "priorityRun", "completion") if k in row})
    require(master == (host != "local" or kind in ("user_request", "priority")), "Wrong caller role")
    attempt = data.pop("attempt")
    key = hashlib.sha256(json.dumps([data, attempt], sort_keys=True).encode()).hexdigest()
    result = cli("start", "mop-" + config["space"] + "-requests",
                 "--key", key, "--input", json.dumps(data))
    for delay in (0.2, 0.5, 1, 2):
        run = result["run"]
        if run["status"] not in ("running", "queued"):
            break
        time.sleep(delay)
        result = cli("show", run["runId"])
    run = result["run"]
    return dict(run=run["runId"], state=run["status"], result=run.get("result"))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind", choices=["routes", "status", "user_request", "priority",
                                    "delivered", "ack", "complete"])
    p.add_argument("id", nargs="?")
    p.add_argument("--host", default="local")
    p.add_argument("--sequence", type=int)
    p.add_argument("--priority", choices=["P0", "P1", "P2"])
    for flag in ("owner", "topic", "note", "task", "sender", "environment"):
        p.add_argument("--" + flag)
    p.add_argument("--message-id", dest="messageId")
    p.add_argument("--attempt", type=int, default=1)
    a = p.parse_args()
    config = json.loads((ROOT / "local.json").read_text())
    thread = os.environ.get("T3CODE_THREAD_ID")
    require(thread, "Run inside the originating thread")
    require(a.kind == "routes" or a.id, "Supply a request ID")
    if a.kind == "delivered":
        require(a.host != "local" and a.sequence, "Supply --host and --sequence")
        a.note = "Transport accepted"
    require(a.kind in ("routes", "status") or a.note, "Supply --note")
    require(a.kind != "user_request" or (a.topic and a.owner and a.priority),
            "Supply --topic, --owner and --priority")
    require(a.kind != "priority" or (a.sequence and a.priority), "Supply --sequence and --priority")
    data = dict(thread=thread, **{k: v for k, v in vars(a).items() if v is not None})
    result = execute(config, data)
    print(json.dumps(result))
    if "run" in result and (result["state"] != "completed" or
                            (result["result"] or {}).get("status") in ("rejected", "duplicate")):
        sys.exit(2)


if __name__ == "__main__":
    main()
