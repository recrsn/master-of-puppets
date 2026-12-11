#!/usr/bin/env python3
"""The one shared master-of-puppets dashboard: renders the page and serves it live.

Usage: python3 -I server.py [port]   (default: dashboardPort in config.json, else 4720)
Run it in the background. There is one dashboard per machine: when a dashboard
already answers on the port, this prints "already serving" and exits 0.

Inputs ($MACHINE_LEASE_DIR, default ~/.local/state/machine-leases):
  leases.json, roster.json, ledger.jsonl, config.json, projects/*.json and
  dashboard/<coordinator>-state.json (one per coordinator).
The page is rendered in memory when an input changes and every 30 s (ETAs and
heartbeat age). Every 5 s the server samples the host (CPU, load, memory, swap, disk).
Pages share one shell (dashboard.html) with host values and the page links in the header:
  /            "Needs you" first (grouped, alarms first), the work list, then the lease lanes
  /events      coordinators, then the event log (ledger.jsonl), newest first
  /config      machine limits, lease classes and project settings, editable
  /rules       machine and project memory (rules and notes), editable
  POST /park   {"action": "park"|"unpark", "coord", "name", "until"?} from the Park and Unpark
               buttons: runs `coordinator.py park|unpark ... --notify`, so the coordinator is told.
  POST /queue  {"action": "up"|"unwait"|"move", "cls", "id", "to"} from the page's Move up, Cancel and drag
               buttons: runs `coordinator.py <action> CLASS --id ID --notify`, which tells each
               affected coordinator.
  POST /decide {"coord", "id", "choice"} from a decision's option buttons: runs
               `coordinator.py decision answer --id ID --choice N --notify` as C, so the
               coordinator gets the user's answer. Only the option number crosses the post.
  POST /handoff {"coord"} from a coordinator's Hand off button: runs `coordinator.py handoff` as that
               coordinator, so another session may register its name for 2 minutes.
  POST /config {"cmd": "set-machine"|"set-class"|"remove-class"|"set-project", "args", "reason"?} from
               the Config page: runs `coordinator.py config <cmd> ...` as user, which records the
               change and tells every live coordinator and member.
  POST /memory {"action": "add"|"update"|"remove", "scope", "id"?, "text"?, "kind"?, "reason"?} from
               the Rules page: runs `coordinator.py memory <action> ...` as user, which tells them too.
  Posts: same-origin JSON with X-Requested-By only.
  POST /run    {"script": "coordinator"|"puppet", "argv", "env"} from coordinator.py and puppet.py, which are
               thin clients: the server is the one reader and writer of the state dir. It runs the command
               in-process (mutations under one lock) and streams SSE `out`, `err` and `exit` events.
  POST /restart {"source"} from install: restart from that skill copy once no command holds the lock.
  Client posts: JSON with X-MOP-Client and no Origin.
  /stream      text/event-stream: `update` (a page changed) and `host` (JSON sample)
  /host.json   the latest host sample
  /health      "ok <version>"
"""
import datetime as dt
import glob
import hashlib
import html
import http.server
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

# python3 -I keeps the script's own directory off sys.path; moplib is its sibling.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True  # no __pycache__ in the shared state dir
from moplib import (  # noqa: E402
    CLASS_NAME, MEMORY, PRS_STATE, RULES, RULE_ID_RE, load_machine, load_project, load_rulebook,
    parse_applies, registry, rules_path, rules_present, rules_project_path, rules_revision, run_pr_poller,
)
import coordinator as coordinator_cmds  # noqa: E402
import moplib  # noqa: E402
import puppet as puppet_cmds  # noqa: E402

DIR = os.path.expanduser(os.environ.get("MACHINE_LEASE_DIR") or "~/.local/state/machine-leases")
DEFAULT_REGISTRY = {
    "BUILD": {"description": "builds, typecheck, lint/format, tests, codegen", "defaultGiB": 0, "defaultCpus": 0, "maxMinutes": 0, "settle": {}},
    "E2E": {"description": "local servers/stacks and interacting with them", "defaultGiB": 0, "defaultCpus": 0, "maxMinutes": 0, "settle": {"BUILD": 60}},
}
RUNNING = '<span class="dot ontrack live" role="img" aria-label="Running"></span>'  # queue-position slot of a running lease
LIVE_MINUTES = 40
FORCE_EVERY = 30
HOST_EVERY = 5
e = html.escape


def automerge_flag(value):
    """The PR row's auto-merge flag: on or queued(...); nothing for off or merged. A record cached before
    moplib.automerge_state holds a bool, and merged and closed PRs are not fetched again."""
    value = {True: "on", False: "off"}.get(value, value) if isinstance(value, bool) else value
    return "" if value in (None, "off", "merged") else f"auto-merge {value}"


def load(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def machine_config():
    return load(os.path.join(DIR, "config.json"), {})


def configured_port():
    try:
        return int(machine_config().get("dashboardPort", 4720))
    except (TypeError, ValueError):
        return 4720


PORT = int(sys.argv[1]) if __name__ == "__main__" and len(sys.argv) > 1 else configured_port()


# ---------------------------------------------------------------- host sampling

def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def linux_cpu_ticks():
    # guest and guest_nice are already included in user and nice.
    fields = moplib.proc_text("stat").partition("\n")[0].split()
    if fields[:1] != ["cpu"] or len(fields) < 5:
        return None
    ticks = fields[1:9]
    if not all(value.isdigit() for value in ticks):
        return None
    counts = list(map(int, ticks))
    return sum(counts), sum(counts[3:5])  # total, idle including I/O wait


def sample_host(prev_swapouts, interval):
    """One host sample. An unavailable measurement is None."""
    cur = moplib.swapouts()
    cfg = machine_config()
    out = {"at": time.strftime("%H:%M:%S")}
    cores = os.cpu_count() or 1
    if sys.platform.startswith("linux"):
        before = linux_cpu_ticks()
        time.sleep(1)
        after = linux_cpu_ticks()
        cpu = None
        if before and after:
            total, idle = after[0] - before[0], after[1] - before[1]
            if total > 0 and 0 <= idle <= total:
                cpu = round(100 * (total - idle) / total, 1)
        out["cpuPct"] = cpu
        mem = moplib.linux_memory_kib()
        total, available = mem.get("MemTotal"), mem.get("MemAvailable")
        swap, free = mem.get("SwapTotal"), mem.get("SwapFree")
        out["memTotalGiB"] = round(total / 2**20, 1) if total else None
        out["memFreePct"] = round(100 * available / total) if total and available is not None else None
        out["memUsedGiB"] = round((total - available) / 2**20, 1) if total and available is not None else None
        out["swapTotalGiB"] = round(swap / 2**20, 1) if swap is not None else None
        out["swapUsedGiB"] = round((swap - free) / 2**20, 1) if swap is not None and free is not None else None
    else:
        m = re.search(r"([\d.]+)% idle", run(["top", "-l", "2", "-n", "0", "-s", "1"]).split("CPU usage")[-1])
        out["cpuPct"] = round(100 - float(m.group(1)), 1) if m else None
        total = moplib.total_gib()
        free_pct = moplib.memory_free_pct()
        out["memTotalGiB"] = round(total, 1)
        out["memFreePct"] = free_pct
        out["memUsedGiB"] = round(total * (100 - free_pct) / 100, 1) if free_pct is not None else None
        m = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", run(["sysctl", "-n", "vm.swapusage"]))
        out["swapTotalGiB"] = round(float(m.group(1)) / 1024, 1) if m else None
        out["swapUsedGiB"] = round(float(m.group(2)) / 1024, 1) if m else None
    out["load1"] = round(os.getloadavg()[0], 2)
    out["maxLoad"] = round(cores * float(cfg.get("loadPerCore", 2.5)), 1)
    out["cores"] = cores
    out["reserveGiB"] = cfg.get("reserveGiB", 6)
    out["swapoutsPer12s"] = (round((cur - prev_swapouts) * 12 / interval)
                             if cur is not None and prev_swapouts is not None and cur >= prev_swapouts else None)
    out["maxSwapouts"] = cfg.get("maxSwapouts", 200)
    du = shutil.disk_usage("/")
    out["diskFreeGiB"] = round(du.free / 2**30, 1)
    out["diskTotalGiB"] = round(du.total / 2**30, 1)
    out["diskFloorGiB"] = cfg.get("diskFloorGiB", 4)
    out["diskAlarmGiB"] = cfg.get("diskAlarmGiB", 10)
    return out, cur


SEV_ORDER = {"critical": 0, "serious": 1, "warning": 2, "ok": 3}
STALE_MINUTES = 30
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
KIND_LABEL = {"warn": "Blocked", "work": "In progress", "ok": "On track", "done": "Done"}
KIND_DOT = {"warn": "blocked", "work": "progress", "ok": "ontrack", "done": "done"}
# Needs you groups, in order: key, label, dot, color of the "ago" time
NEED_GROUPS = [("alarm", "Alarms", "blocked", "danger"), ("decision", "Decisions", "decision", "t2"),
               ("blocked", "Blocked", "blocked", "t2"), ("stale", "Stale ({}+ min)", "stale", "warn"),
               ("revisit", "Revisit", "stale", "warn")]
NEED_CAP = 8  # rows shown per Needs you group before "Show N more" (alarms are never capped)
EVENT_ROWS = 200
PAGES = (("/", "Dashboard"), ("/events", "Events"), ("/config", "Config"), ("/rules", "Rules"))


def fmt(v, unit=""):
    return "?" if v is None else f"{v:g}{unit}" if isinstance(v, (int, float)) else f"{v}{unit}"


def host_tiles(h):
    """Four host tiles: id, label, value, short value, sub, meter percent, severity. Sent with each host event."""
    if not h or h.get("error"):
        why = (h or {}).get("error", "waiting for the first sample")
        return [{"id": k, "label": label, "value": "…", "short": "…", "sub": why, "pct": 0, "sev": "ok"}
                for k, label in (("cpu", "CPU"), ("memory", "Memory"), ("swap", "Swap"), ("disk", "Disk"))]

    f = fmt
    load_ratio = (h["load1"] / h["maxLoad"]) if h.get("maxLoad") else 0
    mem_pct = 100 - h["memFreePct"] if h.get("memFreePct") is not None else 0
    swap_pct = 100 * h["swapUsedGiB"] / h["swapTotalGiB"] if h.get("swapTotalGiB") and h.get("swapUsedGiB") is not None else 0
    disk_pct = 100 * (1 - h["diskFreeGiB"] / h["diskTotalGiB"]) if h.get("diskTotalGiB") else 0
    outs, max_outs = h.get("swapoutsPer12s"), h.get("maxSwapouts", 200)
    return [
        {"id": "cpu", "label": "CPU", "value": f(h.get("cpuPct"), "%"), "pct": h.get("cpuPct") or 0,
         "short": f(h.get("cpuPct"), "%"),
         "sub": f"load {f(h['load1'])} of {f(h['maxLoad'])} · {h['cores']} cores",
         "sev": "critical" if load_ratio >= 1 else "warning" if load_ratio >= 0.8 else "ok"},
        {"id": "memory", "label": "Memory", "value": f"{f(h.get('memUsedGiB'))} GiB", "pct": mem_pct,
         "short": f"{mem_pct:.0f}%",
         "sub": f"of {f(h['memTotalGiB'])} GiB · {f(h.get('memFreePct'), '%')} free · reserve {f(h['reserveGiB'])} GiB",
         "sev": "critical" if mem_pct >= 90 else "warning" if mem_pct >= 80 else "ok"},
        {"id": "swap", "label": "Swap", "value": f"{f(h.get('swapUsedGiB'))} GiB", "pct": swap_pct,
         "short": f"{swap_pct:.0f}%",
         "sub": f"of {f(h.get('swapTotalGiB'))} GiB · {f(outs)} swap-outs/12 s (max {max_outs})",
         "sev": "critical" if outs is not None and outs >= max_outs else "warning" if outs is not None and outs >= max_outs / 2 else "ok"},
        {"id": "disk", "label": "Disk", "value": f"{f(h['diskFreeGiB'])} GiB free", "pct": disk_pct,
         "short": f"{f(h['diskFreeGiB'])}G free",
         "sub": f"of {f(h['diskTotalGiB'])} GiB · alarm below {f(h['diskAlarmGiB'])} · blocks below {f(h['diskFloorGiB'])} GiB",
         "sev": "critical" if h["diskFreeGiB"] < h["diskFloorGiB"]
                else "warning" if h["diskFreeGiB"] < h["diskAlarmGiB"] else "ok"},
    ]


# ---------------------------------------------------------------- rendering

# Lucide-style 24 px stroke icons for the lease request line
ICON = {
    "time": '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    "cpus": '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/>'
            '<path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/>',
    "gib": '<path d="M2 7a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z"/><path d="M6 19v-3M10 19v-3M14 19v-3M18 19v-3M7 9v3M12 9v3M17 9v3"/>',
}


def icon(name, label):
    return (f'<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" role="img" aria-label="{label}"><title>{label}</title>{ICON[name]}</svg>')


def local(t):
    return t.astimezone().strftime("%H:%M")


def parse(iso):
    return dt.datetime.fromisoformat(iso)


def holders(leases, cls):
    return leases.get(cls) or []


def since(t, now):
    mins = int((now - t).total_seconds() // 60)
    return f"{mins} min" if mins < 90 else f"{mins // 60} h {mins % 60} min"


def ago(t, now):
    return since(t, now) + " ago"


def ago_short(t, now):
    mins = int((now - t).total_seconds() // 60)
    return "now" if mins < 1 else f"{mins}m" if mins < 60 else f"{mins // 60}h {mins % 60}m"


def sleep_badge(c, parked, now):
    """A sleeping coordinator: no heartbeat or watchers; it wakes on new work, unpark or a message."""
    since = f" {ago_short(parse(c['sleptAt']), now)}" if c.get("sleptAt") else ""
    return (f'<span class="zzz" title="No heartbeat or watchers. Wakes on new work, unpark or a message.">'
            f'Sleeping{since}{f" · {parked} parked" if parked else ""}</span>')


def link(item):
    return f'<a href="{e(item["href"])}">{e(item["label"])}</a>'


def dom_id(*parts):
    """A stable element id; the page script keeps open rows open across body swaps by it."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", "-".join(str(p) for p in parts))


def host_mini(t):
    """Compact host value for the header; the page script repaints it on each host event."""
    return (
        f'<span class="hs" data-host="{t["id"]}" data-sev="{t["sev"]}" title="{e(t["label"] + " " + t["value"] + " · " + t["sub"])}">'
        f'<span class="t3">{e(t["label"])}</span><span class="hv" data-k="short">{e(t["short"])}</span></span>'
    )


def shell(current, host, main):
    """A full page: the shared header (brand, live dot, host values, page links) and main."""
    links = "".join(f'<a class="mode" href="{path}"{' aria-current="page"' if path == current else ""}>{label}</a>'
                    for path, label in PAGES)
    header = (
        '<header class="top"><div class="top-l"><span class="brand">Master of puppets</span>'
        f'<span class="live" title="Live · updated {time.strftime("%H:%M:%S")}"></span></div><div class="top-r">'
        f'<div class="minis" id="minis">{"".join(host_mini(t) for t in host_tiles(host))}</div>'
        f'<nav class="modes">{links}</nav></div></header>'
    )
    with open(PAGE) as f:
        return f.read().replace("{{BODY}}", header + main)


def open_button(href):
    if not href or href.startswith("#"):
        return ""
    label = ("Open session" if href.startswith(("claude://", "codex://", "t3-thread://"))
             else "Open task" if "/code/tasks/" in href else "Open")
    return f'<a class="btn" href="{e(href)}">{label}</a>'


def meta_line(*parts):
    parts = [p for p in parts if p]
    return f'<span class="row-m">{" · ".join(e(p) for p in parts)}</span>' if parts else ""


def actions(html_):
    return f'<div class="acts">{html_}</div>' if html_ else ""


def render_page(host):
    now = dt.datetime.now(dt.timezone.utc)
    sources = {
        os.path.basename(p)[: -len("-state.json")]: load(p, {})
        for p in sorted(glob.glob(os.path.join(DIR, "dashboard", "*-state.json")))
    }
    leases = load(os.path.join(DIR, "leases.json"), {})
    roster = load(os.path.join(DIR, "roster.json"), {})
    registry = machine_config().get("classes") or DEFAULT_REGISTRY
    classes = list(registry)
    budget = leases.get("budget") or {}
    capacity = budget.get("capacity") or {}  # None for a class = unbounded
    queue = leases.get("queue", {})
    projects = {os.path.basename(p)[:-5]: load(p, {}) for p in glob.glob(os.path.join(DIR, "projects", "*.json"))}
    coords = roster.get("coordinators", {})
    members = roster.get("members", {})

    def est_minutes(cls, q):
        """Entry estimate, else the project's median recorded run (3+ runs), else the class maximum."""
        if q.get("minutes"):
            return q["minutes"]
        runs = sorted(((projects.get(q.get("project") or "") or {}).get("classes", {}).get(cls) or {}).get("runMinutes", []))
        return runs[len(runs) // 2] if len(runs) >= 3 else (registry[cls].get("maxMinutes") or 20)  # 0: no limit; 20 min only for the ETA

    eta = {}
    for cls in classes:
        cur = holders(leases, cls)
        ends = sorted(max(now, parse(h["expiresAt"])) for h in cur)
        out = {h["id"]: ("running", None, max(now, parse(h["expiresAt"]))) for h in cur}
        clock = now
        for q in queue.get(cls, []):
            if q.get("hold"):
                out[q["id"]] = ("hold", None, None)
                continue
            while capacity.get(cls) is not None and len(ends) >= max(1, capacity[cls]):
                clock = max(clock, ends.pop(0))
            start = max(now, clock)
            end = start + dt.timedelta(minutes=est_minutes(cls, q))
            ends = sorted(ends + [end])
            out[q["id"]] = ("queued", start, end)
        eta[cls] = out

    def eta_text(cls, entry_id):
        kind, start, end = eta[cls].get(entry_id, (None, None, None))
        if kind == "running":
            return f"ends by {local(end)}"
        if kind == "hold":
            return "on hold"
        if kind == "queued":
            return f"~{local(start)}–{local(end)}"
        return ""

    def task_eta(task_id):
        parts = []
        for cls in classes:
            for h in holders(leases, cls) + queue.get(cls, []):
                name = h.get("holder", "")
                if task_id and (name == task_id or name.startswith(task_id + " ")):
                    parts.append(f"{cls} {eta_text(cls, h['id'])}")
        return "; ".join(parts)

    def settle_left(cls):
        return max([0] + [
            secs - (now - parse(h["grantedAt"])).total_seconds()
            for other, spec in registry.items()
            for secs in [(spec.get("settle") or {}).get(cls, 0)] if secs
            for h in holders(leases, other)
        ])

    def coord_live(c):
        return bool(c.get("heartbeat") and now - parse(c["heartbeat"]) < dt.timedelta(minutes=LIVE_MINUTES))

    def session_of(coord, task_id):
        src = sources.get(coord, {})
        row = next((t for t in src.get("tasks", []) if t.get("id") == task_id), {})
        return row.get("session", "")

    def row(rid, dot, title, when, body, ago_cls="t3", title_cls="t1"):
        """One quiet 36 px row; a click opens its detail. A <details id> so it stays open across body swaps."""
        ago_html = (f'<span class="row-ago {ago_cls}" title="last change {local(when)}">{ago_short(when, now)}</span>'
                    if when else "")
        return (f'<details class="row" id="{rid}"><summary class="row-h"><span class="dot {dot}"></span>'
                f'<span class="row-t {title_cls}">{e(title)}</span>{ago_html}</summary><div class="row-b">{body}</div></details>')

    tasks = {(coord, t.get("id", "")): t for coord, src in sources.items() for t in src.get("tasks", [])}
    member_of = {(coord, m.get("name")): m for coord, mlist in members.items() for m in mlist}
    # Older dashboards guessed a desktop URL from a hosted thread's identity.
    for key, task in tasks.items():
        member = member_of.get(key, {})
        sid = member.get("sessionId")
        if sid and coordinator_cmds.needs_host_link(member.get("tool"), sid, member.get("host")):
            if task.get("session") in (f"claude://claude.ai/epitaxy/{sid}", f"codex://threads/{sid}"):
                task.pop("session")
    scouts = {k: m for k, m in member_of.items() if m.get("role") == "scout"}
    scout_rows = {k: tasks.pop(k, {}) for k in scouts}  # scouts have their own section, not the work board

    today = dt.datetime.now().date()

    def park_state(coord, name):
        """None unless parked; else the deadline (a date or None) and whether it has passed."""
        m = member_of.get((coord, name)) or {}
        if m.get("status") != "paused":
            return None
        try:
            until = dt.date.fromisoformat(m["parkedUntil"]) if m.get("parkedUntil") else None
        except ValueError:
            until = None
        return {"until": until, "revisit": bool(until and today > until)}

    def parked_away(coord, name):
        """Parked with no deadline, or before it: kept out of Needs you and the work board."""
        p = park_state(coord, name)
        return bool(p and not p["revisit"])

    def kind_of(t):
        return t.get("kind") if t.get("kind") in ("warn", "work", "ok", "done") else "work"

    def last_update(coord, name):
        m = member_of.get((coord, name)) or {}
        last = m.get("updatedAt") or m.get("joinedAt") or m.get("enrolledAt")
        return parse(last) if last else None

    def priority_of(coord, task_id):
        return (member_of.get((coord, task_id)) or {}).get("priority", 0)

    streams = roster.get("streams", {})

    def stream_of(coord, task_id):
        t = tasks.get((coord, task_id)) or {}
        return t.get("stream") or (member_of.get((coord, task_id)) or {}).get("stream") or ""

    def stream_label(slug):
        return (streams.get(slug) or {}).get("label") or slug

    # ---- needs you: everything that needs a person, one row per task, grouped by why
    needs = {}

    def need(key, sev, reason, **card):
        n = needs.get(key)
        if n is None:
            n = needs[key] = {"sev": sev, "reasons": [], "asks": [], "id": "", "title": "", "status": "", "coord": "", "when": None,
                              "href": "", "stream": ""}
            n.update(card)
        elif SEV_ORDER[sev] < SEV_ORDER[n["sev"]]:
            n["sev"] = sev
        if reason not in n["reasons"]:
            n["reasons"].append(reason)
        return n

    def task_need(coord, task_id, sev, reason):
        t = tasks[(coord, task_id)]
        return need(("task", coord, task_id), sev, reason, id=task_id, title=t.get("name", ""), status=t.get("latest", ""),
                    coord=coord, when=last_update(coord, task_id), href=t.get("session", ""), stream=stream_of(coord, task_id))

    tiles = host_tiles(host)
    for t in tiles:
        if t["sev"] != "ok":
            need(("host", t["id"]), t["sev"], f"Host {t['label'].lower()}", title=f"Host {t['label'].lower()} {t['value']}", status=t["sub"])
    for cls in classes:
        for h in holders(leases, cls):
            if parse(h["expiresAt"]) < now:
                need(("lease", h["id"]), "critical", f"Expired {cls} lease",
                     id=h["id"], title=f"Expired {cls} lease · {h.get('holder', '')}", coord=h.get("coordinator", ""),
                     when=parse(h["expiresAt"]))
    for cls, hold in (leases.get("admission") or {}).items():
        need(("admission", cls), "serious", f"{cls} admission hold",
             title=f"{cls} admission hold · {hold.get('reason', '')}", coord=hold.get("by", ""), when=parse(hold["at"]))
    for cls in classes:
        for q in queue.get(cls, []):
            if moplib.stalled(q):
                st = q["stall"]
                need(("stall", cls, q["id"]), "serious", f"Stalled {cls} request",
                     id=q["id"], title=f"Stalled {cls} request · {q.get('holder', '')}",
                     status=f"Passed over by the auto grant: {st.get('reason', '')}", coord=q.get("coordinator", ""),
                     when=parse(st.get("since")) if st.get("since") else None)
    for name, c in coords.items():
        if not coord_live(c) and c.get("status") != "idle":
            hb = f"Last heartbeat {ago(parse(c['heartbeat']), now)}" if c.get("heartbeat") else "No heartbeat"
            need(("coord", name), "critical", "Stale coordinator", title=f"Stale coordinator {name}", status=hb, coord=name,
                 href=(sources.get(name, {}).get("coordinator") or {}).get("href", ""),
                 when=parse(c["heartbeat"]) if c.get("heartbeat") else None)
    for (coord, task_id), t in tasks.items():
        if kind_of(t) == "warn" and not parked_away(coord, task_id):
            task_need(coord, task_id, "warning", f"Blocked · {t['phase']}" if t.get("phase") else "Blocked")
    for coord, src in sources.items():
        for i, d in enumerate(src.get("decisions", [])):
            if isinstance(d, str):
                task, sep, text = d.partition(":")
                d = {"task": task.strip(), "text": text.strip()} if sep and " " not in task.strip() else {"text": d}
            task = d.get("task", "")
            if parked_away(coord, task):
                continue
            if (coord, task) in tasks:
                n = task_need(coord, task, "serious", "Decision needed")
            else:
                n = need(("decision", coord, i), "serious", "Decision needed", id=task, title=d.get("text", ""), coord=coord,
                         href=session_of(coord, task))
            n["asks"].append({"text": d.get("text", ""), "coord": coord, "id": d.get("id", ""), "options": d.get("options") or []})
            if d.get("href"):
                n["href"] = d["href"]
    scout_info = {}
    for (coord, name), m in scouts.items():
        st = moplib.scout_state(name)
        stale, last = moplib.scout_stale(m, st, now)
        scout_info[(coord, name)] = (st, stale, last)
        if m.get("status") in ("done", "paused", "pending"):
            continue
        card = dict(id=name, title=f"Scout {name} · {m.get('targetClass', '')}: {m.get('targets', '')}", coord=coord, when=last,
                    href=scout_rows.get((coord, name), {}).get("session", ""))
        for a in st.get("openAlerts") or []:
            if a.get("severity") == "P0":
                need(("scout", coord, name), "critical", f"P0 {a.get('kind', 'alert')} · {a.get('text', '')[:80]}", **card)
        if stale:
            need(("scout", coord, name), "warning", f"Scout stale · no tick for {since(last, now)}" if last else "Scout stale · never ticked", **card)
        if st.get("pausedSince"):
            need(("scout", coord, name), "warning", f"Scout paused since {local(parse(st['pausedSince']))}", **card)
    for coord, mlist in members.items():
        for m in mlist:
            if m.get("role") == "scout":
                continue
            last = last_update(coord, m.get("name"))
            if m.get("status") in ("done", "paused", "idle") or not last or now - last <= dt.timedelta(minutes=STALE_MINUTES):
                continue
            if m.get("status") == "pending":
                need(("member", coord, m["name"]), "warning", f"Not joined · enrolled {ago(last, now)}", id=m["name"],
                     title=m.get("task", ""), status=f"Enrolled by {m.get('parent') or coord}", coord=coord, when=last,
                     stream=m.get("stream", ""))
            elif (coord, m["name"]) in tasks:
                task_need(coord, m["name"], "warning", f"No update for {since(last, now)}")
            else:
                need(("member", coord, m["name"]), "warning", f"No update for {since(last, now)}", id=m["name"],
                     title=m.get("task", ""), coord=coord, when=last, stream=m.get("stream", ""))
    for (coord, name), m in member_of.items():
        p = park_state(coord, name)
        if p and p["revisit"]:
            why = f"Revisit · parked until {p['until'].strftime('%b %-d')}"
            if (coord, name) in tasks:
                task_need(coord, name, "warning", why)
            else:
                need(("member", coord, name), "warning", why, id=name, title=m.get("task", ""), coord=coord,
                     when=last_update(coord, name), stream=m.get("stream", ""))

    def group_of(key, n):
        if key[0] in ("host", "lease", "admission", "stall", "coord", "scout"):
            return "alarm"
        if n["asks"]:
            return "decision"
        if any(r.startswith("Blocked") for r in n["reasons"]):
            return "blocked"
        if any(r.startswith("Revisit") for r in n["reasons"]):
            return "revisit"
        return "stale"

    def need_order(item):
        """Alarms worst first; inside every group, oldest change first."""
        n = item[1]
        return (SEV_ORDER[n["sev"]] if item[0][0] in ("host", "lease", "admission", "stall", "coord", "scout") else 0,
                n["when"] is None, n["when"] or now)

    groups = []
    for gkey, label, dot, ago_cls in NEED_GROUPS:
        items = sorted(((k, n) for k, n in needs.items() if group_of(k, n) == gkey), key=need_order)
        if items:
            groups.append({"key": gkey, "label": label.format(STALE_MINUTES), "dot": dot, "ago": ago_cls,
                           "items": items})
    need_count = len(needs)
    worst = "danger" if any(n["sev"] == "critical" for n in needs.values()) else "warn" if needs else "ok"

    def park_buttons(coord, name):
        """Park (optional deadline) for any member; Unpark when it is parked."""
        if (coord, name) not in member_of:
            return ""
        attrs = f'data-coord="{e(coord)}" data-name="{e(name)}"'
        out = f'<button type="button" class="ghost" data-park="park" {attrs}>Park</button>'
        if park_state(coord, name):
            out += f'<button type="button" class="ghost" data-park="unpark" {attrs}>Unpark</button>'
        return out

    def dismiss_button(coord, name, done=False):
        """Dismiss a task (Archive when done): removes its row and member record."""
        attrs = f'data-coord="{e(coord)}" data-name="{e(name)}"'
        return f'<button type="button" class="ghost" data-dismiss="{"Archive" if done else "Dismiss"}" {attrs}>{"Archive" if done else "Dismiss"}</button>'

    def ask_html(a, title):
        """The question (unless it is the row title), then one button per suggested answer (only for a decision with an id)."""
        out = f'<p class="t1">{e(a["text"])}</p>' if a["text"] and a["text"] != title else ""
        if a["id"] and a["options"]:
            attrs = f'data-coord="{e(a["coord"])}" data-id="{e(a["id"])}"'
            out += '<div class="opts">' + "".join(
                f'<button type="button" class="btn" data-decide="{i}" {attrs}>{e(o)}</button>'
                for i, o in enumerate(a["options"], 1)) + "</div>"
        return out

    def need_row(g, key, n):
        title = n["title"] or n["reasons"][0]
        prio = priority_of(n["coord"], n["id"]) if n["id"] else 0
        meta = meta_line(n["id"], n["coord"], stream_label(n["stream"]) if n["stream"] else "",
                         *[r for r in n["reasons"] if r != title], f"Priority {prio}" if prio else "",
                         f"last change {local(n['when'])}" if n["when"] else "")
        body = (meta + "".join(ask_html(a, title) for a in n["asks"])
                + (f'<p class="t2">{e(n["status"])}</p>' if n["status"] else "")
                + actions(open_button(n["href"]) + park_buttons(n["coord"], n["id"])
                                + (dismiss_button(n["coord"], n["id"]) if n["id"] and (n["coord"], n["id"]) in tasks else "")))
        return row(dom_id("n", *key), g["dot"], title, n["when"], body, g["ago"])

    def need_group(g):
        rows = [need_row(g, key, n) for key, n in g["items"]]
        cap = len(rows) if g["key"] == "alarm" else NEED_CAP
        more = ""
        if len(rows) > cap:
            more = (f'<details class="more" id="more-{g["key"]}"><summary class="ghost" data-more="{len(rows) - cap}"></summary>'
                    f'{"".join(rows[cap:])}</details>')
        return (f'<details class="grp" id="grp-{g["key"]}" data-fold><summary class="grp-h"><span class="grp-l">{e(g["label"])}</span>'
                f'<span class="n">{len(rows)}</span></summary>{"".join(rows[:cap])}{more}</details>')

    # ---- work board: tasks not under Needs you, grouped by stream; newest change first
    def task_row(coord, t):
        tid = t.get("id", "")
        kind = kind_of(t)
        p = park_state(coord, tid)
        prio = priority_of(coord, tid)
        last = last_update(coord, tid)
        parked = (f"Parked until {p['until'].strftime('%b %-d')}" if p["until"] else "Parked · no deadline") if p else ""
        meta = meta_line(tid, coord, t.get("phase") or KIND_LABEL[kind], f"Priority {prio}" if prio else "", parked,
                         f"last change {local(last)}" if last else "")
        when = task_eta(tid) or t.get("eta", "")
        links = t.get("links", [])
        body = (meta + (f'<p class="t2">{e(t["latest"])}</p>' if t.get("latest") else "")
                + (f'<span class="mono sm t2">{e(when)}</span>' if when else "")
                + (f'<div class="links">{"".join(link(l) for l in links)}</div>' if links else "")
                + actions(open_button(t.get("session", "")) + park_buttons(coord, tid)
                                + dismiss_button(coord, tid, kind == "done")))
        dot = KIND_DOT[kind] + (" live" if kind in ("work", "ok") and not p else "")
        return row(dom_id("t", coord, tid), dot, t.get("name") or tid, last, body, title_cls="t2")

    def newest_first(x):
        last = last_update(x[0], x[1].get("id", ""))
        return (-priority_of(x[0], x[1].get("id", "")), -(last.timestamp() if last else 0))

    def task_list(items, key):
        open_ = sorted(((c, t) for c, t in items if kind_of(t) != "done"), key=newest_first)
        done = sorted(((c, t) for c, t in items if kind_of(t) == "done"), key=newest_first)
        out = "".join(task_row(c, t) for c, t in open_)
        if done:
            out += (f'<details class="done" id="{dom_id("done", key)}"><summary class="grp-h"><span class="dot done"></span>'
                    f'<span class="grp-l">Done</span><span class="n">{len(done)}</span></summary>'
                    f'{"".join(task_row(c, t) for c, t in done)}</details>')
        return out

    rest = [(coord, t) for (coord, tid), t in tasks.items() if ("task", coord, tid) not in needs and not parked_away(coord, tid)]
    in_stream = {}  # slug -> (open tasks, tasks under Needs you)
    for (coord, tid), t in tasks.items():
        slug = stream_of(coord, tid)
        if kind_of(t) != "done" and not parked_away(coord, tid):
            total, waiting = in_stream.get(slug, (0, 0))
            in_stream[slug] = (total + 1, waiting + (("task", coord, tid) in needs))
    shown = [slug for slug, st in streams.items() if st.get("status") != "closed" or slug in in_stream]
    shown += [slug for slug in in_stream if slug and slug not in streams]
    board = ""
    if shown:
        for slug in shown + [""]:
            items = [(coord, t) for coord, t in rest if stream_of(coord, t.get("id", "")) == slug]
            total, waiting = in_stream.get(slug, (0, 0))
            if not slug and not items:
                continue
            st = streams.get(slug, {})
            head = (
                f'<summary class="grp-h"><span class="grp-l">{e(stream_label(slug)) if slug else "No stream"}</span>'
                f'<span class="n">{total}</span>'
                + (f'<span>{e(st["coordinator"])}</span>' if st.get("coordinator") else "")
                + (f'<span class="warn">{waiting} under Needs you</span>' if waiting else "")
                + ('<span>closed</span>' if st.get("status") == "closed" else "") + "</summary>"
                + (f'<p class="grp-goal">{e(st["goal"])}</p>' if st.get("goal") else "")
            )
            body = task_list(items, slug or "none") or f'<p class="none">{"All open tasks are under Needs you." if total else "No tasks."}</p>'
            board += f'<details class="grp" id="stream-{e(slug or "none")}" data-fold>{head}{body}</details>'
    else:
        board = task_list(rest, "all")
    board = board or '<p class="none">No tasks.</p>'
    work_count = sum(1 for _, t in rest if kind_of(t) != "done")

    # ---- parked: out of Needs you and the board until unparked or past their deadline
    parked_rows = []
    for (coord, name), m in member_of.items():
        if not parked_away(coord, name):
            continue
        until = park_state(coord, name)["until"]
        t = tasks.get((coord, name)) or {"id": name, "name": m.get("task", ""), "latest": ""}
        parked_rows.append(((until is None, until or today, name), task_row(coord, t)))
    parked_rows.sort(key=lambda r: r[0])
    parked_html = (
        f'<section class="sec" id="parked"><details class="grp" id="fold-parked" data-fold><summary class="sec-h"><h2>Parked</h2>'
        f'<span class="n">{len(parked_rows)}</span></summary>'
        '<p class="grp-goal">Out of Needs you; a task returns there as Revisit after its date.</p>'
        f'{"".join(r for _, r in parked_rows)}</details></section>'
        if parked_rows else ""
    )

    # ---- leases: one lane per class, running then queued entries
    leases_on = roster.get("leases") == "on" or any(holders(leases, c) or queue.get(c) for c in classes)
    lease_panel = ""
    if leases_on:
        def lane_status(cls):
            cur, cap = holders(leases, cls), capacity.get(cls)
            ready = [q for q in queue.get(cls, []) if not q.get("hold")]
            queued = f" · {len(ready)} queued" if ready else ""
            if any(parse(h["expiresAt"]) < now for h in cur):
                text, color = "Expired" + queued, "danger"
            elif cur:
                full = cap is not None and len(cur) >= max(1, cap)
                text = (f"Running {len(cur)}/{cap}" if cap and cap > 1 else "Running") + queued
                color = "warn" if full and ready else "t2"
            else:
                text, color = ("Free" + queued, "t3") if ready else ("Free", "ok")
            left = settle_left(cls)
            if left > 0:
                text = f"Settling {int(left)} s · " + text
            return text, color

        def qbutton(action, cls, entry_id, label):
            return (f'<button type="button" class="ghost{" cancel" if action == "unwait" else ""}" data-q="{action}" '
                    f'data-cls="{e(cls)}" data-id="{e(entry_id)}">{label}</button>')

        def requested(minutes, x):
            """Requested time, cores and memory as icon-led HTML; a figure the entry lacks is left out."""
            parts = [(icon("time", "Requested time"), f"{minutes:g}m")]
            parts += [(icon(k, label), f"{fmt(x[k])}{unit}") for k, label, unit in (("cpus", "Cores", ""), ("gib", "Memory", " GiB"))
                      if x.get(k) is not None]
            return "".join(f"<span>{svg}{e(text)}</span>" for svg, text in parts)

        def lane_entries(cls):
            """(pos, holder, duration, duration color, request, detail, commands, buttons) for each held and queued entry."""
            out = []
            for h in holders(leases, cls):
                end = parse(h["expiresAt"])
                left = int((end - now).total_seconds() // 60)
                dur, color = (("expired", "danger") if left < 0 else (f"{left}m left", "t2"))
                mins = h.get("minutes") or (end - parse(h["grantedAt"])).total_seconds() / 60
                out.append((RUNNING, h, dur, color, requested(round(mins), h), eta_text(cls, h["id"]), (f"{h['resource']} · " if h.get("resource") else "") + (h.get("commands") or ""), ""))
            pos = 0
            for q in queue.get(cls, []):
                pos += 0 if q.get("hold") else 1
                buttons = (qbutton("up", cls, q["id"], "Move up") if pos > 1 and not q.get("hold") else "") + qbutton("unwait", cls, q["id"], "Cancel")
                prio = f"priority {q['priority']} · " if q.get("priority") else ""
                start = eta[cls][q["id"]][1]
                stall = q["stall"].get("reason", "") if moplib.stalled(q) else ""
                dur = "hold" if q.get("hold") else "stalled" if stall else f"~{local(start)}"
                out.append(("–" if q.get("hold") else str(pos), q, dur, "warn" if stall else "t3", requested(est_minutes(cls, q), q),
                            f"{prio}" + (f"stalled, passed over: {stall}" if stall else eta_text(cls, q["id"])), "", buttons))
            return out

        desk_lanes = ""
        for cls in classes:
            text, color = lane_status(cls)
            cap = capacity.get(cls)
            desc = (f'{registry[cls].get("description", "")} · capacity {cap if cap is not None else "∞"}'
                    f' · peak ~{fmt((budget.get("peakGiB") or {}).get(cls))} GiB'
                    f' · ~{fmt((budget.get("peakCpus") or {}).get(cls))} cores')
            entries = lane_entries(cls)
            rows = "".join(
                f'<details class="row q" id="{dom_id("q", cls, h["id"])}"'
                + (f' draggable="true" data-drag="{e(cls)}" data-id="{e(h["id"])}" data-pos="{pos}"' if pos.isdigit() else "")
                + f'><summary class="row-h"><span class="q-pos">{pos}</span>'
                f'<span class="q-t"><span class="row-t {"t1" if pos == RUNNING else "t2"}">{e(h.get("holder", ""))}</span>'
                f'<span class="q-req">{req}</span></span>'
                f'<span class="row-ago {dcolor}">{e(dur)}</span></summary><div class="row-b">'
                + meta_line(h.get("coordinator", ""), detail)
                + (f'<span class="mono sm t2 wrap">{e(commands)}</span>' if commands else "")
                + f'<span class="mono sm t3 wrap">{e(h["id"])}</span>{actions(buttons)}</div></details>'
                for pos, h, dur, dcolor, req, detail, commands, buttons in entries)
            desk_lanes += (f'<div class="lane"><div class="lane-h" title="{e(desc)}"><b>{e(cls)}</b><span class="{color}">{e(text)}</span></div>'
                           f'{rows}</div>')
        ends = [end for cls in classes for kind, _, end in eta[cls].values() if kind == "queued"]
        clears = f"Queue clears ~{local(max(ends))}" if ends else "Queue empty"
        lease_panel = (
            f'<section class="sec leases" id="leases"><div class="sec-h"><h2>Leases</h2>'
            f'<span class="n">{clears}</span></div>{desk_lanes}</section>'
        )

    # ---- coordinators (top of the Events page)
    coord_rows = ""
    for name in sorted(set(coords) | set(sources)):
        c, src = coords.get(name, {}), sources.get(name, {})
        live = coord_live(c)
        mlist = members.get(name, [])
        pending = sum(1 for m in mlist if m.get("status") == "pending")
        paused = sum(1 for m in mlist if m.get("status") == "paused")
        href = (src.get("coordinator") or {}).get("href", "")
        label = (f'<a class="c-n" href="{e(href)}" title="Open coordinator session">{e(name)}</a>' if href
                 else f'<span class="c-n">{e(name)}</span>')
        state = (sleep_badge(c, paused, now) if c.get("status") == "idle"
                 else f'<span class="{"ok" if live else "danger"}">{"live" if live else "stale"}</span>')
        owned = [slug for slug, st in streams.items() if st.get("coordinator") == name and st.get("status") != "closed"]
        h = c.get("handoff") or {}
        if h.get("to"):
            handoff = f'<p class="c-s">Handoff: {e(name)}-new ({e(h["to"]["tool"])}) waits for your answer under Needs you</p>'
        elif h and parse(h["until"]) > now:
            handoff = f'<p class="c-s">Handoff open until {e(local(parse(h["until"])))}: the next session may register {e(name)}</p>'
        elif c:
            handoff = (f'<button type="button" class="ghost" data-handoff="{e(name)}" title="Let another session register this name '
                       f'in the next 2 minutes; you confirm it here">Hand off</button>')
        else:
            handoff = ""
        links, notes = [link(l) for l in src.get("links", [])], src.get("notes", [])
        coord_rows += (
            f'<div class="coord" id="coord-{e(name)}"><div class="c-h">{label}{state}'
            + ('<span class="t3">general</span>' if c.get("general") else "")
            + f'<span class="c-m">{len(mlist) - pending} members{f" · {pending} pending" if pending else ""} · {e(src.get("updated", "?"))}</span></div>'
            + (f'<p class="c-s">{e(c["focus"])}</p>' if c.get("focus") else "")
            + (f'<p class="c-s">Streams: {e(", ".join(f"{stream_label(s)} ({in_stream.get(s, (0, 0))[0]})" for s in owned))}</p>' if owned else "")
            + (f'<div class="links">{"".join(links)}</div>' if links else "")
            + (f'<ul class="notes">{"".join(f"<li>{e(n)}</li>" for n in notes)}</ul>' if notes else "")
            + handoff + "</div>"
        )
    coord_rows = coord_rows or '<p class="none">None</p>'

    # ---- event log: the ledger, newest first
    ledger = []
    try:
        for line in reversed(open(os.path.join(DIR, "ledger.jsonl")).read().splitlines()[-EVENT_ROWS:]):
            try:
                ledger.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass

    def entry(x):
        try:
            at = parse(x.get("at", "")).astimezone().strftime("%b %-d %H:%M")
        except (TypeError, ValueError):
            at = str(x.get("at", ""))[:16]
        return (f'<div class="entry"><span class="mono sm t3">{e(" · ".join(p for p in (at, x.get("by", "")) if p))}</span>'
                f'<p class="t2">{e(x.get("text", ""))}</p></div>')

    ledger_html = "".join(entry(x) for x in ledger) or '<div class="entry t3">Empty</div>'

    sleepers = "".join(
        f'<div class="sleeper"><b>{e(n)}</b>{sleep_badge(c, sum(1 for m in members.get(n, []) if m.get("status") == "paused"), now)}'
        f'<span class="t3">{e(c.get("focus", ""))}</span></div>'
        for n, c in sorted(coords.items()) if c.get("status") == "idle")
    sleepers_html = f'<section class="sec"><div class="sec-h"><h2>Sleeping</h2></div><div class="sleepers">{sleepers}</div></section>' if sleepers else ""
    # ---- pull requests: the shared poller's prs-state.json, open and blocked first
    pr_state = load(PRS_STATE, {})
    pr_polled = pr_state.get("at")
    pr_stale = not pr_polled or time.time() - pr_polled > 3 * (pr_state.get("pollS") or 30) + 60

    def pr_dot(p):
        if p.get("error") or p.get("checks") == "fail" or p.get("merge") in ("DIRTY", "BLOCKED") and p.get("review") == "CHANGES_REQUESTED":
            return "blocked"
        if p.get("state") != "OPEN":
            return "done"
        return "ontrack" if p.get("merge") == "CLEAN" and p.get("review") in ("APPROVED", "none") else "progress"

    def pr_rank(item):
        p = item[1]
        return ({"blocked": 0, "progress": 1, "ontrack": 2, "done": 3}[pr_dot(p)], -(p.get("changedAt") or 0))

    def pr_row(ref, p):
        changed = dt.datetime.fromtimestamp(p["changedAt"], dt.timezone.utc) if p.get("changedAt") else None
        checked = dt.datetime.fromtimestamp(p["checkedAt"], dt.timezone.utc) if p.get("checkedAt") else None
        state = p.get("state") or "?"
        flags = ["draft" if p.get("draft") else "", f"base {p['base']}" if p.get("base") else "",
                 f"merge {p['merge'].lower()}" if p.get("merge") else "", f"review {p['review']}" if p.get("review") else "",
                 f"checks {p['checks']}" if p.get("checks") else "", automerge_flag(p.get("automerge"))]
        body = (meta_line(state, *flags, ", ".join(p.get("who") or []), f"checked {ago_short(checked, now)}" + ("" if ago_short(checked, now) == "now" else " ago") if checked else "")
                + (f'<p class="danger">{e(p["error"])}</p>' if p.get("error") else "")
                + (f'<div class="links">{link({"href": p["url"], "label": "Open PR"})}</div>' if p.get("url") else ""))
        return row(dom_id("pr", ref), pr_dot(p), f"{ref} {p.get('title', '')}".strip(), changed, body, title_cls="t2")

    def scout_row(coord, name):
        m = scouts[(coord, name)]
        st, stale, last = scout_info[(coord, name)]
        opened = st.get("openAlerts") or []
        counts = " ".join(f"{n} {sev}" for sev in moplib.SCOUT_SEVERITIES if (n := sum(1 for a in opened if a.get("severity") == sev)))
        flags = [x for x in ("stale" if stale else "", "paused" if st.get("pausedSince") else "",
                             "pending" if m.get("status") == "pending" else "") if x]
        meta = meta_line(name, coord, m.get("targetClass", ""), f"tick {m.get('tickMin', 15):g} min",
                         f"until {m['end']}" if m.get("end") else "long-running", f"last tick {local(last)}" if last else "never ticked",
                         counts or "no open alerts", *flags)
        alerts = "".join(f'<p class="{"danger" if a.get("severity") == "P0" else "t2"}"><span class="mono sm">{e(a.get("severity", ""))} '
                         f'{e(a.get("fingerprint", ""))}</span> {e(a.get("text", ""))} · since {e(local(parse(a["firstSeen"])))}</p>'
                         for a in sorted(opened, key=lambda a: a.get("severity", "P9")) if a.get("firstSeen"))
        summary, state = st.get("summary") or {}, st.get("state") or {}
        body = (meta + (f'<p class="t2">{e(m.get("targets", ""))}</p>' if m.get("targets") else "") + alerts
                + (f'<p class="t2">State {e(local(parse(state["at"])))}: {e(state.get("text", ""))}</p>' if state.get("at") else "")
                + (f'<p class="t3">Daily summary {e(local(parse(summary["at"])))}: {e(summary.get("text", ""))}</p>' if summary.get("at") else "")
                + actions(open_button(scout_rows.get((coord, name), {}).get("session", ""))))
        sev = min((a.get("severity", "P2") for a in opened), default="")
        dot = "blocked" if stale or sev == "P0" or st.get("pausedSince") else "progress" if sev else "ontrack live"
        title = name + (f" · {m['targetClass']}" if m.get("targetClass") else "") + (f" · {counts}" if counts else "")
        return row(dom_id("scout", coord, name), dot, title, last, body, title_cls="t2")

    scout_keys = sorted(scouts, key=lambda k: (not scout_info[k][1], k))
    scouts_html = (
        f'<section class="sec" id="scouts"><details class="grp" id="fold-scouts" data-fold open><summary class="sec-h"><h2>Scouts</h2>'
        f'<span class="n">{len(scout_keys)}</span>'
        + (f'<span class="warn">{sum(1 for k in scout_keys if scout_info[k][1])} stale</span>' if any(scout_info[k][1] for k in scout_keys) else "")
        + "</summary>" + "".join(scout_row(c, n) for c, n in scout_keys) + "</details></section>"
        if scout_keys else ""
    )

    pr_items = sorted(pr_state.get("prs", {}).items(), key=pr_rank)
    pr_open = sum(1 for _, p in pr_items if p.get("state") == "OPEN")
    pr_html = (
        f'<section class="sec" id="prs"><details class="grp" id="fold-prs" data-fold open><summary class="sec-h"><h2>Pull requests</h2>'
        f'<span class="n">{pr_open} open · {len(pr_items)} watched</span>'
        + ('<span class="warn">poller stopped</span>' if pr_stale else "") + "</summary>"
        + ("".join(pr_row(ref, p) for ref, p in pr_items) or '<p class="none">None watched.</p>') + "</details></section>"
        if pr_items else ""
    )
    desk = (
        '<main class="desk"><div class="col-main">'
        f'<section class="sec needs"><div class="sec-h"><h2>Needs you</h2><span class="n {worst}">{need_count}</span></div>'
        + ("".join(need_group(g) for g in groups) or '<p class="none">None</p>')
        + f'</section><section class="sec"><div class="sec-h"><h2>Work</h2><span class="n">{work_count}</span></div>{board}</section>'
        f'{scouts_html}{pr_html}{parked_html}{sleepers_html}</div><aside class="col-side">{lease_panel}</aside></main>'
    )
    events = (
        '<main class="page"><section class="sec"><div class="sec-h"><h2>Coordinators</h2></div>'
        f'<div class="coords">{coord_rows}</div></section>'
        f'<section class="sec"><div class="sec-h"><h2>Events</h2><span class="n">latest {len(ledger)}</span></div>'
        f'<div class="log">{ledger_html}</div></section></main>'
    )
    return {"/": shell("/", host, desk), "/events": shell("/events", host, events),
            "/config": shell("/config", host, render_config()), "/rules": shell("/rules", host, render_rules())}


# ---------------------------------------------------------------- config and rules pages

# set-machine fields: config key, label, flag, type, hint
MACHINE_FIELDS = [
    ("reserveGiB", "Reserve memory", "--reserve-gib", float, "GiB kept free of leases"),
    ("reserveCpus", "Reserve cores", "--reserve-cpus", float, "cores kept free of leases"),
    ("sizeMargin", "Size margin", "--size-margin", float, "fraction a request may be below the observed peak"),
    ("diskFloorGiB", "Disk floor", "--disk-floor-gib", float, "GiB free; below it no lease is granted"),
    ("diskAlarmGiB", "Disk alarm", "--disk-alarm-gib", float, "GiB free; below it the host check raises the alarm"),
    ("maxSwapouts", "Max swap-outs", "--max-swapouts", int, "per swap interval"),
    ("swapIntervalS", "Swap interval", "--swap-interval-s", int, "seconds"),
    ("loadPerCore", "Load per core", "--load-per-core", float, "load average limit per core"),
    ("dashboardPort", "Dashboard port", "--dashboard-port", int, "takes effect when the server restarts"),
]
CLASS_FIELDS = [
    ("description", "Description", "--description", str, ""),
    ("defaultGiB", "Default memory", "--default-gib", float, "GiB; 0 = not memory-bound"),
    ("defaultCpus", "Default cores", "--default-cpus", float, "0 = not CPU-bound"),
    ("maxMinutes", "Max minutes", "--max-minutes", int, "0 = no limit"),
    ("autoAcquire", "Auto acquire", "--auto-acquire", ("off", "on"), "on: the server grants the head entry when every gate passes"),
]
PROJECT_FIELDS = [
    ("name", "Name", "--name", str, ""),
    ("baseBranch", "Base branch", "--base-branch", str, ""),
    ("mergeMethod", "Merge method", "--merge-method", ("merge", "squash", "rebase", "auto"), "auto: the merge queue or repository default"),
    ("leasesDefault", "Leases", "--leases-default", ("on", "off"), "default for new members"),
]
PROJECT_CLASS_FIELDS = [
    ("maxMinutes", "Max minutes", "--max-minutes", int, ""),
    ("minutesMode", "Minutes", "--minutes", ("learn", "fixed"), "learn: suggest from recorded runs"),
    ("peakMode", "Peak", "--peak", ("learn", "fixed"), ""),
    ("defaultGiB", "Default memory", "--default-gib", float, "GiB"),
    ("defaultCpus", "Default cores", "--default-cpus", float, ""),
]
PAIRS = re.compile(r"^\s*([A-Z][A-Z0-9_-]{0,23})\s*=\s*(\d{1,6})\s*$")


def known_projects():
    """{key: project} for configured projects whose stored root is an existing absolute path;
    only these can be edited, since the coordinator finds a project by its root."""
    out = {}
    for path in sorted(glob.glob(os.path.join(DIR, "projects", "*.json"))):
        raw = load(path, {})
        root = raw.get("root") or ""
        if raw.get("configured") and os.path.isabs(root) and os.path.isdir(root):
            key = os.path.basename(path)[:-5]
            out[key] = load_project(key, root)
    return out


def input_html(name, label, value, kind, hint=""):
    """One labelled form field. kind: int, float, str, or a tuple of choices."""
    shown = "" if value is None else value if isinstance(value, str) else fmt(value)
    if isinstance(kind, tuple):
        ctl = (f'<select name="{e(name)}">'
               + "".join(f'<option{" selected" if c == value else ""}>{e(c)}</option>' for c in kind) + "</select>")
    elif kind is str:
        ctl = f'<input name="{e(name)}" value="{e(shown)}">'
    else:
        step = "1" if kind is int else "any"
        ctl = f'<input name="{e(name)}" type="number" step="{step}" min="0" value="{e(shown)}">'
    return (f'<label class="f{" wide" if name == "description" else ""}"><span class="f-l">{e(label)}</span>{ctl}'
            + (f'<span class="f-h">{e(hint)}</span>' if hint else "") + "</label>")


def form_html(post, fields, hidden=None, extra="", button="Save"):
    """A form the page script posts as JSON with only the changed fields (hidden ones always)."""
    keep = "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in (hidden or {}).items())
    return (f'<form class="cfg" data-post="{e(post)}">{keep}<div class="fields">{fields}</div>'
            f'<div class="f-acts"><input name="__reason" class="reason" placeholder="Reason (optional)" aria-label="Reason">'
            f'<button class="btn" type="submit">{button}</button>{extra}</div></form>')


def render_config():
    machine = load_machine()
    classes = registry(machine)
    slots = machine.get("maxSlots") or {}
    out = ['<main class="page"><p class="t3">Saving runs <span class="mono">coordinator.py config</span>, which records '
           'the change in Events and tells every live coordinator and member.</p>']
    fields = "".join(input_html(k, label, machine.get(k), kind, hint) for k, label, _, kind, hint in MACHINE_FIELDS)
    fields += "".join(input_html(f"maxSlots.{c}", f"Max slots · {c}", slots.get(c, 0), int, "0 = no cap") for c in classes)
    out.append(f'<section class="sec"><div class="sec-h"><h2>Machine</h2></div>'
               f'{form_html("/config", fields, {"cmd": "set-machine"})}</section>')

    rows = ""
    for name, c in classes.items():
        fields = "".join(input_html(k, label, ("on" if c.get(k) else "off") if k == "autoAcquire" else c.get(k), kind, hint)
                         for k, label, _, kind, hint in CLASS_FIELDS)
        settle = ", ".join(f"{o}={v}" for o, v in (c.get("settle") or {}).items())
        fields += input_html("settle", "Settle", settle, str, "OTHER=SECONDS, …: after a grant, OTHER waits")
        remove = (f'<button type="button" class="ghost cancel" data-remove-class="{e(name)}">Remove class</button>')
        rows += (f'<div class="card"><div class="card-h mono">{e(name)}</div>'
                 f'{form_html("/config", fields, {"cmd": "set-class", "name": name}, remove)}</div>')
    add = (input_html("name", "Name", "", str, "upper case, for example BROWSER")
           + "".join(input_html(k, label, None, kind, hint) for k, label, _, kind, hint in CLASS_FIELDS))
    rows += (f'<div class="card"><div class="card-h">New class</div>'
             f'{form_html("/config", add, {"cmd": "set-class"}, button="Add class")}</div>')
    out.append(f'<section class="sec"><div class="sec-h"><h2>Lease classes</h2><span class="n">{len(classes)}</span></div>{rows}</section>')

    projects = known_projects()
    rows = ""
    for key, proj in projects.items():
        fields = "".join(input_html(k, label, proj.get(k), kind, hint) for k, label, _, kind, hint in PROJECT_FIELDS)
        body = form_html("/config", fields, {"cmd": "set-project", "project": key})
        for cls, pc in proj["classes"].items():
            cf = "".join(input_html(k, label, pc.get(k), kind, hint) for k, label, _, kind, hint in PROJECT_CLASS_FIELDS)
            body += (f'<div class="sub-h mono">{e(cls)}</div>'
                     + form_html("/config", cf, {"cmd": "set-project", "project": key, "class": cls}))
        rows += (f'<details class="card" id="{dom_id("proj", key)}"><summary class="card-h">'
                 f'<span>{e(proj.get("name") or key)}</span><span class="mono t3 wrap">{e(proj["root"])}</span></summary>{body}</details>')
    out.append(f'<section class="sec"><div class="sec-h"><h2>Projects</h2><span class="n">{len(projects)}</span></div>'
               + (rows or '<p class="none">None</p>') + "</section></main>")
    return "".join(out)


def render_md_rules(projects):
    scopes = [("fleet", "Fleet (cross-machine)", rules_path("fleet")[0], None),
              ("machine", "Machine (host-local)", rules_path("machine")[0], None)]
    seen = {"fleet", "machine"}
    for path in sorted(glob.glob(os.path.join(RULES, "projects", "*.md"))):
        key = os.path.basename(path)[:-3]
        p = projects.get(key) or {}
        scopes.append((key, p.get("name") or key, path, p.get("root")))
        seen.add(key)
    for k, p in projects.items():
        if k not in seen:
            scopes.append((k, p.get("name") or k, rules_project_path(k)[0], p["root"]))
    rev = rules_revision()
    out = [f'<main class="page"><p class="t3">Markdown rulebooks (<span class="mono">rules-rev {e(rev)}</span>). '
           'Saving runs <span class="mono">coordinator.py rules</span>, or edit <span class="mono">rules/*.md</span> directly. '
           'Limits are not rules: set them on Config.</p>']
    for key, label, path, root in scopes:
        entries = load_rulebook(path)
        editable = key in ("fleet", "machine") or bool(root)
        scope_arg = key if key in ("fleet", "machine") else "project"
        rows = ""
        by_cat = {}
        for x in entries:
            by_cat.setdefault(x.get("category") or "General", []).append(x)
        for cat, items in by_cat.items():
            rows += f'<h3 class="t2" style="margin:12px 0 6px">{e(cat)}</h3>'
            for x in items:
                applies = ", ".join(parse_applies(x.get("applies", "all")))
                meta = meta_line(x.get("id", ""), x.get("status", "active"), f"applies={applies}", x.get("by", ""), (x.get("updated") or "")[:10])
                if editable:
                    fields = (f'<label class="f"><span class="f-l">Title</span><input name="title" value="{e(x.get("title", ""))}"></label>'
                              + f'<label class="f"><span class="f-l">Category</span><input name="category" value="{e(x.get("category", "General"))}"></label>'
                              + f'<label class="f"><span class="f-l">Applies</span><input name="applies" value="{e(applies)}"></label>'
                              + f'<label class="f wide"><span class="f-l">Body</span><textarea name="body" data-always rows="3">{e(x.get("body", ""))}</textarea></label>')
                    body = form_html("/rules-edit", fields, {"action": "update", "scope": scope_arg, "project": key if scope_arg == "project" else "", "id": x.get("id", "")})
                else:
                    body = f'<p class="t2"><strong>{e(x.get("title", ""))}</strong><br>{e(x.get("body", ""))}</p>'
                rows += f'<div class="card">{meta}{body}</div>'
        if editable:
            fields = ('<label class="f"><span class="f-l">ID</span><input name="id" placeholder="r-short-slug"></label>'
                      + '<label class="f"><span class="f-l">Title</span><input name="title"></label>'
                      + '<label class="f"><span class="f-l">Category</span><input name="category" value="General"></label>'
                      + '<label class="f"><span class="f-l">Applies</span><input name="applies" value="all"></label>'
                      + '<label class="f wide"><span class="f-l">Body</span><textarea name="body" rows="3"></textarea></label>')
            rows += f'<div class="card"><div class="card-h">New rule</div>{form_html("/rules-edit", fields, {"action": "add", "scope": scope_arg, "project": key if scope_arg == "project" else ""}, button="Add")}</div>'
        else:
            rows += '<p class="none">Read only: this project has no stored root.</p>'
        out.append(f'<section class="sec"><div class="sec-h"><h2>{e(label)}</h2><span class="n">{len(entries)}</span>'
                   + (f'<span class="mono sm t3 wrap">{e(root)}</span>' if root else "") + f"</div>{rows}</section>")
    return "".join(out) + "</main>"


def render_rules():
    projects = known_projects()
    if rules_present():
        return render_md_rules(projects)
    scopes = [("machine", "Machine", None)]
    for path in sorted(glob.glob(os.path.join(MEMORY, "*.json"))):
        key = os.path.basename(path)[:-5]
        if key != "machine" and (load(path, {}).get("entries") or key in projects):
            scopes.append((key, (projects.get(key) or {}).get("name") or key, (projects.get(key) or {}).get("root")))
    scopes += [(k, p.get("name") or k, p["root"]) for k, p in projects.items() if k not in {s[0] for s in scopes}]
    out = ['<main class="page"><p class="t3">Saving runs <span class="mono">coordinator.py memory</span>, which records '
           'the change in Events and tells every live coordinator and member. Limits are not rules: set them on Config.</p>']
    for key, label, root in scopes:
        entries = load(os.path.join(MEMORY, f"{key}.json"), {}).get("entries", [])
        editable = key == "machine" or bool(root)
        rows = ""
        for x in entries:
            meta = meta_line(x.get("id", ""), x.get("kind", "rule"), x.get("by", ""), x.get("at", "")[:10])
            if editable:
                fields = (input_html("kind", "Kind", x.get("kind", "rule"), ("rule", "note"))
                          + f'<label class="f wide"><span class="f-l">Text</span><textarea name="text" data-always rows="3">{e(x.get("text", ""))}</textarea></label>')
                remove = f'<button type="button" class="ghost cancel" data-remove-rule="{e(x.get("id", ""))}" data-scope="{e(key)}">Remove</button>'
                body = form_html("/memory", fields, {"action": "update", "scope": key, "id": x.get("id", "")}, remove)
            else:
                body = f'<p class="t2">{e(x.get("text", ""))}</p>'
            rows += f'<div class="card">{meta}{body}</div>'
        if editable:
            fields = (input_html("kind", "Kind", "rule", ("rule", "note"))
                      + '<label class="f wide"><span class="f-l">Text</span><textarea name="text" rows="3"></textarea></label>')
            rows += f'<div class="card"><div class="card-h">New entry</div>{form_html("/memory", fields, {"action": "add", "scope": key}, button="Add")}</div>'
        else:
            rows += '<p class="none">Read only: this project has no stored root.</p>'
        out.append(f'<section class="sec"><div class="sec-h"><h2>{e(label)}</h2><span class="n">{len(entries)}</span>'
                   + (f'<span class="mono sm t3 wrap">{e(root)}</span>' if root else "") + f"</div>{rows}</section>")
    return "".join(out) + "</main>"


def run_command(script, argv, env, emit, cancel):
    """Run one coordinator.py or puppet.py command in this thread. emit(kind, text) gets its stdout ("out")
    and stderr ("err"); a set cancel ends it at its next output or nap. Returns the exit code, or None when cancelled."""
    mod = {"coordinator": coordinator_cmds, "puppet": puppet_cmds}[script]
    moplib.RUN.env, moplib.RUN.cancel, moplib.RUN.out = env, cancel, emit
    try:
        try:
            code = mod.main(argv)
        except SystemExit as exc:
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
            code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
        else:
            if mod is coordinator_cmds:
                coordinator_cmds.flush_pending()
        return code or 0
    except moplib.ClientGone:
        return None
    except Exception:
        print(traceback.format_exc(), file=sys.stderr)
        return 1
    finally:
        if mod is coordinator_cmds:
            coordinator_cmds.flush_pending(send=False)
        for name in ("env", "cancel", "out"):
            moplib.RUN.__dict__.pop(name, None)


def background(work):
    """work for a server thread: its output goes to the server log, like a run's to its client."""
    def wrapped():
        moplib.RUN.out = lambda kind, text: (sys.stdout.real if kind == "out" else sys.stderr.real).write(text)
        work()
    return wrapped


def run_inline(argv, actor="dashboard"):
    """A coordinator.py command for a dashboard post, acting as actor (the user, or the coordinator a
    button is for): (exit code, non-empty output lines)."""
    chunks = []
    code = run_command("coordinator", argv, {"MOP_ACTOR": actor}, lambda kind, text: chunks.append(text), threading.Event())
    return code, [x for x in "".join(chunks).splitlines() if x.strip()] or [f"coordinator.py exit {code}"]


def coordinator(cmd, actor="user"):
    """Run coordinator.py with argv cmd; returns (ok, output lines). A JSON dump on success is
    left out: the page refreshes with the new values."""
    code, lines = run_inline(cmd, actor)
    return (True, ["Saved"]) if code == 0 else (False, lines)


def typed(kind, v):
    """v as a flag value of kind, else raise ValueError."""
    v = str(v).strip()
    if isinstance(kind, tuple):
        if v not in kind:
            raise ValueError(v)
        return v
    if kind is str:
        if len(v) > 500 or "\n" in v:
            raise ValueError(v)
        return v
    x = kind(v)
    if x < 0:
        raise ValueError(v)
    return str(x)


def config_action(cmd, args, reason):
    """Map a Config form post to `coordinator.py config CMD ...` as user."""
    if not isinstance(args, dict):
        return False, ["bad request"]
    argv = ["config", cmd] + (["--reason", reason] if reason else [])
    try:
        if cmd == "set-machine":
            flags = {k: (flag, kind) for k, _, flag, kind, _ in MACHINE_FIELDS}
            for k, v in args.items():
                if k.startswith("maxSlots."):
                    cls = k.split(".", 1)[1]
                    if cls not in registry():
                        raise ValueError(k)
                    argv += ["--max-slots", f"{cls}={int(v)}"]
                elif k in flags and str(v).strip():
                    argv += [flags[k][0], typed(flags[k][1], v)]
                else:
                    raise ValueError(k)
        elif cmd in ("set-class", "remove-class"):
            name = str(args.pop("name", ""))
            if not CLASS_NAME.match(name):
                return False, ["Class names are upper case, for example BROWSER or TEST-DB"]
            argv.append(name)
            if cmd == "set-class":
                flags = {k: (flag, kind) for k, _, flag, kind, _ in CLASS_FIELDS}
                if "settle" in args:
                    want = {}
                    for item in filter(None, (x.strip() for x in str(args.pop("settle")).split(","))):
                        m = PAIRS.match(item)
                        if not m:
                            return False, [f"Settle wants OTHER=SECONDS, got {item}"]
                        want[m.group(1)] = int(m.group(2))
                    have = (registry().get(name) or {}).get("settle") or {}
                    for other in set(have) | set(want):
                        if want.get(other, 0) != have.get(other, 0):
                            argv += ["--settle", f"{other}={want.get(other, 0)}"]
                for k, v in args.items():
                    if k not in flags or (flags[k][1] is not str and not str(v).strip()):
                        raise ValueError(k)
                    argv += [flags[k][0], typed(flags[k][1], v)]
        elif cmd == "set-project":
            proj = known_projects().get(str(args.pop("project", "")))
            if not proj:
                return False, ["Unknown project"]
            argv += ["--root", proj["root"]]
            cls = args.pop("class", None)
            fields = PROJECT_FIELDS
            if cls is not None:
                if cls not in proj["classes"]:
                    raise ValueError(cls)
                argv += ["--class", cls]
                fields = PROJECT_CLASS_FIELDS
            flags = {k: (flag, kind) for k, _, flag, kind, _ in fields}
            for k, v in args.items():
                if k not in flags or not str(v).strip():
                    raise ValueError(k)
                argv += [flags[k][0], typed(flags[k][1], v)]
        else:
            return False, ["bad request"]
    except (ValueError, TypeError):
        return False, ["bad request"]
    return coordinator(argv)


def rules_action(action, scope, project_key_name, rule_id, title, category, body, applies, reason):
    """Map a Markdown Rules form post to `coordinator.py rules ACTION ...` as user."""
    if action not in ("add", "update", "retire") or scope not in ("fleet", "machine", "project"):
        return False, ["bad request"]
    if not RULE_ID_RE.fullmatch(rule_id or ""):
        return False, ["Invalid rule id (use lowercase slug like r-short-name)"]
    argv = ["rules", action, "--scope", scope, "--id", rule_id] + (["--reason", reason] if reason else [])
    if scope == "project":
        proj = known_projects().get(project_key_name)
        if not proj:
            return False, ["This project has no stored root; its rules are read only"]
        argv += ["--project-root", proj["root"]]
    if action != "retire":
        if not title.strip() or not body.strip() or len(body) > 8000:
            return False, ["Title and body are required (body max 8000 chars)"]
        argv += ["--title", title.strip(), "--body", body.strip()]
        if category.strip():
            argv += ["--category", category.strip()]
        if applies.strip():
            argv += ["--applies", applies.strip()]
    return coordinator(argv)


MEMORY_ID = re.compile(r"^m-[0-9a-f]{1,32}$")


def memory_action(action, scope, entry_id, text, kind, reason):
    """Map a Rules form post to `coordinator.py memory ACTION ...` as user."""
    if action not in ("add", "update", "remove") or (action != "add" and not MEMORY_ID.match(entry_id)):
        return False, ["bad request"]
    argv = ["memory", action] + (["--reason", reason] if reason else [])
    if scope != "machine":
        proj = known_projects().get(scope)
        if not proj:
            return False, ["This project has no stored root; its rules are read only"]
        argv += ["--project-root", proj["root"]]
    if action != "add":
        argv += ["--id", entry_id]
    if action != "remove":
        if not text.strip() or len(text) > 8000:
            return False, ["Text is empty or too long"]
        argv += ["--text", text.strip()]
    if kind:
        if kind not in ("rule", "note") or action == "remove":
            return False, ["bad request"]
        argv += ["--kind", kind]
    return coordinator(argv)


def rules_action(action, scope, project_key_name, rule_id, title, category, body, applies, reason):
    """Map a Markdown Rules form post to `coordinator.py rules ACTION ...` as user."""
    if action not in ("add", "update", "retire") or scope not in ("fleet", "machine", "project"):
        return False, ["bad request"]
    if not RULE_ID_RE.fullmatch(rule_id or ""):
        return False, ["Invalid rule id (use lowercase slug like r-short-name)"]
    argv = ["rules", action, "--scope", scope, "--id", rule_id] + (["--reason", reason] if reason else [])
    if scope == "project":
        proj = known_projects().get(project_key_name)
        if not proj:
            return False, ["This project has no stored root; its rules are read only"]
        argv += ["--project-root", proj["root"]]
    if action != "retire":
        if not title.strip() or not body.strip() or len(body) > 8000:
            return False, ["Title and body are required (body max 8000 chars)"]
        argv += ["--title", title.strip(), "--body", body.strip()]
        if category.strip():
            argv += ["--category", category.strip()]
        if applies.strip():
            argv += ["--applies", applies.strip()]
    return coordinator(argv)


# ---------------------------------------------------------------- server

version = 0
pages = {}  # path -> rendered bytes
page_hash = None
host = {}
host_version = 0
changed = threading.Condition()


def inputs():
    paths = [os.path.join(DIR, n) for n in ("leases.json", "roster.json", "ledger.jsonl", "config.json")] + [PRS_STATE]
    paths += glob.glob(os.path.join(DIR, "projects", "*.json")) + glob.glob(os.path.join(DIR, "dashboard", "*-state.json"))
    paths += glob.glob(os.path.join(MEMORY, "*.json"))
    paths += glob.glob(os.path.join(RULES, "*.md"))
    paths += glob.glob(os.path.join(RULES, "projects", "*.md"))
    out = []
    for p in paths:
        try:
            out.append((p, os.stat(p).st_mtime_ns))
        except OSError:
            out.append((p, 0))
    return out


def rerender():
    global version, pages, page_hash
    try:
        out = {path: body.encode() for path, body in render_page(host).items()}
    except Exception as exc:  # keep serving the last good pages
        print(f"render failed: {exc!r}", file=sys.stderr, flush=True)
        return
    # The timestamp alone must not trigger an update.
    digest = hashlib.sha256(re.sub(rb"updated [0-9:]+", b"", b"".join(out[p] for p, _ in PAGES))).hexdigest()
    with changed:
        pages = out
        if digest != page_hash:
            page_hash = digest
            version += 1
            changed.notify_all()


def watcher():
    last, forced = None, 0.0
    while True:
        cur = inputs()
        if cur != last or time.time() - forced >= FORCE_EVERY:
            rerender()
            last, forced = cur, time.time()
        time.sleep(1)


def host_sampler():
    global host, host_version
    prev, last = moplib.swapouts(), time.monotonic()
    while True:
        try:
            started = time.monotonic()
            sample, prev_new = sample_host(prev, max(1.0, started - last))
        except Exception as exc:  # keep sampling; show the failure on the page
            sample, prev_new = {"at": time.strftime("%H:%M:%S"), "error": str(exc)[:200]}, prev
        prev, last = prev_new, started
        sample["tiles"] = host_tiles(sample)
        with changed:
            host = sample
            host_version += 1
            changed.notify_all()
        time.sleep(HOST_EVERY)


QUEUE_ACTIONS = ("up", "unwait", "move")
ENTRY_ID = re.compile(r"^[\w.:@-]{1,200}$")


def queue_action(action, cls, entry_id, to=None):
    """Run `coordinator.py up|unwait|move CLASS --id ID [--to N] --notify`; returns (ok, output lines)."""
    if (action not in QUEUE_ACTIONS or cls not in (machine_config().get("classes") or DEFAULT_REGISTRY)
            or not ENTRY_ID.match(entry_id) or (action == "move") != (type(to) is int and 1 <= to <= 999)):
        return False, ["bad request"]
    cmd = [action, cls, "--id", entry_id, "--notify"] + (["--to", str(to)] if action == "move" else [])
    code, lines = run_inline(cmd)
    return code == 0, lines


PARK_ACTIONS = ("park", "unpark")
NAME = re.compile(r"^[\w.:@-]{1,200}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def park_action(action, coord, name, until):
    """Run `coordinator.py park|unpark --name N [--until D] --notify` as coordinator C."""
    if action not in PARK_ACTIONS or not NAME.match(coord) or not NAME.match(name) or (until and not DATE.match(until)):
        return False, ["bad request"]
    cmd = [action, "--name", name, "--notify"]
    if action == "park" and until:
        cmd += ["--until", until]
    code, lines = run_inline(cmd, coord)
    return code == 0, lines


def dismiss_action(coord, name):
    """Run `coordinator.py dismiss --name N --notify` as coordinator C."""
    if not NAME.match(coord) or not NAME.match(name):
        return False, ["bad request"]
    code, lines = run_inline(["dismiss", "--name", name, "--notify"], coord)
    return code == 0, lines


DECISION_ID = re.compile(r"^[0-9a-f]{8}$")


def handoff_action(coord):
    """Run `coordinator.py handoff` as coordinator coord."""
    if not NAME.match(coord):
        return False, ["bad request"]
    code, lines = run_inline(["handoff"], coord)
    return code == 0, lines


def decide_action(coord, decision_id, choice):
    """Run `coordinator.py decision answer --id ID --choice N --notify` as C."""
    if not NAME.match(coord) or not DECISION_ID.match(decision_id) or not (isinstance(choice, int) and 1 <= choice <= 9):
        return False, ["bad request"]
    cmd = ["decision", "answer", "--id", decision_id,
           "--choice", str(choice), "--notify"]
    code, lines = run_inline(cmd, coord)
    return code == 0, lines


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def same_origin(self):
        """Only this page may post: the Host and Origin must be this server, and the custom
        header forces a CORS preflight, which this server never answers."""
        local = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
        origin = self.headers.get("Origin", "")
        return (self.headers.get("Host") in local and origin in {f"http://{h}" for h in local}
                and self.headers.get("X-Requested-By") == "dashboard"
                and self.headers.get("Content-Type", "").startswith("application/json"))

    def from_client(self):
        """coordinator.py and puppet.py only: the custom header forces a CORS preflight, which this
        server never answers, and a browser always sends Origin on a cross-site post."""
        return (self.headers.get("Host") in {f"localhost:{PORT}", f"127.0.0.1:{PORT}"} and not self.headers.get("Origin")
                and self.headers.get("X-MOP-Client") == "1" and self.headers.get("Content-Type", "").startswith("application/json"))

    def run_post(self, req):
        """POST /run: run the command in its own thread and stream its output as SSE: `out` and `err`
        (JSON strings), then `exit` (the code). A broken stream cancels the run."""
        script, argv, env = req.get("script"), req.get("argv"), req.get("env") or {}
        if (script not in ("coordinator", "puppet") or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv)
                or not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
            self.send(b"bad request", "text/plain", 400)
            return
        events, cancel = queue.Queue(), threading.Event()

        def emit(kind, text):
            if cancel.is_set():
                raise moplib.ClientGone()
            events.put((kind, text))

        def work():
            events.put(("exit", run_command(script, argv, {k: v for k, v in env.items() if k in moplib.CLIENT_ENV}, emit, cancel)))

        threading.Thread(target=work, daemon=True).start()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while True:
                try:
                    kind, data = events.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()
                if kind == "exit":
                    return
        except OSError:
            pass
        finally:
            cancel.set()  # ends the run, and the threads it started, at their next output or nap

    def restart_post(self, req):
        """POST /restart {"source"}: once no command holds the state lock, replace this process with
        source/server.py. Open runs end; their clients rerun the resumable ones."""
        path = os.path.join(str(req.get("source") or ""), "server.py")
        if not os.path.isabs(path) or not os.path.exists(path):
            self.send(b"no server.py there", "text/plain", 400)
            return
        self.send(b"restarting", "text/plain")

        def restart():
            moplib.STATE_LOCK.acquire()
            sys.stdout.flush()
            os.execv(sys.executable, [sys.executable, "-I", path] + sys.argv[1:])

        threading.Timer(0.5, restart).start()

    def do_POST(self):
        path = self.path.split("?")[0]
        if path in ("/run", "/restart"):
            if not self.from_client():
                self.send(b"forbidden", "text/plain", 403)
                return
            try:
                req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1 << 20)))
            except ValueError:
                self.send(b"bad request", "text/plain", 400)
                return
            if not isinstance(req, dict):
                self.send(b"bad request", "text/plain", 400)
                return
            (self.run_post if path == "/run" else self.restart_post)(req)
            return
        if path not in ("/queue", "/park", "/dismiss", "/decide", "/config", "/memory", "/rules-edit", "/handoff"):
            self.send_response(404)
            self.end_headers()
            return
        if not self.same_origin():
            self.send_response(403)
            self.end_headers()
            return
        try:
            req = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)))
            reason = str(req.get("reason") or "").strip()[:500]
            if path == "/config":
                ok, lines = config_action(str(req.get("cmd", "")), req.get("args"), reason)
            elif path == "/memory":
                ok, lines = memory_action(str(req.get("action", "")), str(req.get("scope", "")), str(req.get("id") or ""),
                                          str(req.get("text") or ""), str(req.get("kind") or ""), reason)
            elif path == "/rules-edit":
                ok, lines = rules_action(str(req.get("action", "")), str(req.get("scope", "")),
                                         str(req.get("project") or ""), str(req.get("id") or ""),
                                         str(req.get("title") or ""), str(req.get("category") or ""),
                                         str(req.get("body") or ""), str(req.get("applies") or ""), reason)
            elif path == "/decide":
                choice = req.get("choice")
                ok, lines = decide_action(str(req.get("coord", "")), str(req.get("id", "")),
                                          choice if type(choice) is int else None)
            elif path == "/handoff":
                ok, lines = handoff_action(str(req.get("coord", "")))
            elif path == "/dismiss":
                ok, lines = dismiss_action(str(req.get("coord", "")), str(req.get("name", "")))
            elif path == "/park":
                ok, lines = park_action(str(req.get("action", "")), str(req.get("coord", "")), str(req.get("name", "")),
                                        str(req.get("until") or ""))
            else:
                ok, lines = queue_action(str(req.get("action", "")), str(req.get("cls", "")), str(req.get("id", "")),
                                         req.get("to"))
        except (ValueError, AttributeError):
            ok, lines = False, ["bad request"]
        self.send(json.dumps({"ok": ok, "lines": lines}).encode(), "application/json", 200 if ok else 400)

    def send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in dict(PAGES):
            if not pages:
                rerender()
            self.send(pages.get(path, b"starting"), "text/html; charset=utf-8")
        elif path == "/host.json":
            self.send(json.dumps(host).encode(), "application/json")
        elif path == "/health":
            self.send(f"ok {version}".encode(), "text/plain")
        elif path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            seen, seen_host = version, -1
            try:
                while True:
                    with changed:
                        if seen == version and seen_host == host_version:
                            changed.wait(timeout=15)
                        cur, cur_host, sample = version, host_version, host
                    sent = False
                    if cur != seen:
                        self.wfile.write(f"event: update\ndata: {cur}\n\n".encode())
                        seen, sent = cur, True
                    if cur_host != seen_host and sample:
                        self.wfile.write(f"event: host\ndata: {json.dumps(sample)}\n\n".encode())
                        seen_host, sent = cur_host, True
                    if not sent:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
        else:
            self.send_response(404)
            self.end_headers()


def already_serving():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
            return r.read().startswith(b"ok")
    except OSError:
        return False


def main():
    os.makedirs(DIR, exist_ok=True)
    os.chdir(DIR)  # never a worktree: commands it runs (measure-peak) and drain checks count processes there
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        if already_serving():
            print(f"already serving: http://localhost:{PORT}/")
            return 0
        print(f"port {PORT} is in use by something else", file=sys.stderr)
        return 1
    server.daemon_threads = True
    sys.stdout, sys.stderr = moplib.RunOutput(sys.stdout, "out"), moplib.RunOutput(sys.stderr, "err")
    server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    threading.Thread(target=host_sampler, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=run_pr_poller, daemon=True).start()
    for work in (coordinator_cmds.auto_grants, coordinator_cmds.pool_upkeep, coordinator_cmds.vote_upkeep):
        threading.Thread(target=background(work), daemon=True).start()
    print(f"dashboard: http://localhost:{PORT}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
