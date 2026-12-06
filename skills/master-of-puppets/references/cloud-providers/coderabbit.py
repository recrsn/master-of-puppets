"""Optional hosted-task integration. See ../coderabbit-cloud.md."""
import json
import os
import subprocess


def session_link(session_id):
    return f"https://app.coderabbit.ai/code/tasks/{session_id}"


def cloud_state(task):
    """One line of state for a CodeRabbit cloud task, from the last record of `coderabbit code show --agent`."""
    try:
        r = subprocess.run(["coderabbit", "code", "show", task, "--agent"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=120,
                           env={**os.environ, "CODERABBIT_CLI_DISABLE_AUTO_UPDATE": "true"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"error {exc}"[:200]
    last = None
    for raw in r.stdout.splitlines():
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("status") != "beta_notice":
            last = rec
    if not last:
        return "error " + " ".join((r.stderr or "no record").split())[:200]
    if last.get("type") != "complete":
        return f"{last.get('type')} {last.get('status') or last.get('action')}: {' '.join(str(last.get('message', '')).split())[:160]}"
    t = last.get("task") or {}

    def val(v):
        return json.dumps(v, separators=(",", ":"))[:80] if isinstance(v, (dict, list)) else str(v)
    keys = ("status", "turnStatus", "patchStatus", "planStatus", "deliveryStatus", "pendingReason", "cancellationPending")
    parts = [f"{k}={val(t[k])}" for k in keys if t.get(k) not in (None, "", False)]
    if (t.get("prHealth") or {}).get("state"):
        parts.append(f"pr={t['prHealth']['state']}")  # PR lines report the rest; other PR health fields flap
    goal = (t.get("goalState") or {}).get("goal") or {}
    if goal.get("status"):
        parts.append(f"goal={goal['status']}")
    return " ".join(parts) or "shown"
