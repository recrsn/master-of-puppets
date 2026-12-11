"""Shared state for the master-of-puppets helpers coordinator.py and puppet.py.

Both CLIs import this module. It holds the state paths, JSON I/O, the state lock,
the event log and ledger, machine and project config, the roster, the lease state
and memory budget, the drain check, direct message delivery to Claude and Codex
sessions, and the read-only commands both CLIs offer (roster, whoami, memory list,
inbox, ledger, events, who, sizes).

State lives in $MACHINE_LEASE_DIR (default ~/.local/state/machine-leases), not beside
these files, so every session that runs any copy shares one state.
"""
import contextlib
import datetime as dt
from functools import lru_cache
import hashlib
import importlib.util
from pathlib import Path
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import http.client
import urllib.error
import urllib.request
import uuid

DIR = os.path.expanduser(os.environ.get("MACHINE_LEASE_DIR") or "~/.local/state/machine-leases")
STATE = os.path.join(DIR, "leases.json")
CONFIG = os.path.join(DIR, "config.json")
PROJECTS = os.path.join(DIR, "projects")
ROSTER = os.path.join(DIR, "roster.json")
LEDGER = os.path.join(DIR, "ledger.jsonl")
LIVE_MINUTES = 40
TOOLS = ("claude", "codex", "antigravity", "t3")  # t3: another provider in a T3 Code thread, known by the thread id
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
PEAKS = os.path.join(DIR, "peaks")
LOG = os.path.join(DIR, "events.log")
INBOX = os.path.join(DIR, "inbox.jsonl")
FILES = ("moplib.py", "coordinator.py", "puppet.py")  # the live helpers that install copies
OBSOLETE = ("lease.py",)  # helpers that earlier versions installed; install removes them
SOURCE = os.path.join(DIR, "source.json")  # the skill copy that install last copied from
STALL_MINUTES = 20  # default stallMinutes: how long the head entry may wait for its own coordinator before the auto grant passes over it
RECLAIM_MINUTES = 10  # default reclaimMinutes (pool classes: 0): grace after expiry before the server releases an idle lease
CLASS_NAME = re.compile(r"^[A-Z][A-Z0-9_-]{0,23}$")
DEFAULT_REGISTRY = {
    "BUILD": {"description": "builds, typecheck, lint/format, tests, codegen", "defaultGiB": 0, "defaultCpus": 0, "maxMinutes": 0, "settle": {}},
    "E2E": {"description": "local servers/stacks and interacting with them", "defaultGiB": 0, "defaultCpus": 0, "maxMinutes": 0, "settle": {"BUILD": 60}},
}
MACHINE_DEFAULTS = {
    "reserveGiB": 6,
    "reserveCpus": 2,
    "sizeMargin": 0.25,
    "diskFloorGiB": 4,
    "diskAlarmGiB": 10,
    "maxSwapouts": 200,
    "swapIntervalS": 12,
    "loadPerCore": 2.5,
    "dashboardPort": 4720,
    "maxSlots": {},
}
PROJECT_DEFAULTS = {"baseBranch": "main", "mergeMethod": "squash", "leasesDefault": "off"}
SAMPLES_KEPT = 5
SAMPLES_TRUSTED = 3
MINUTES_KEPT = 10
MEMORY = os.path.join(DIR, "memory")
RULES = os.path.join(DIR, "rules")
WORKFLOWS = os.path.join(DIR, "workflows")
RULE_SCOPES = ("fleet", "machine", "project")
RULE_ROLES = ("all", "coordinator", "puppet", "scout", "master", "governor", "helper")
RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


# ---------------------------------------------------------------- server and clients
# The dashboard server is the one reader and writer of the state dir. coordinator.py and puppet.py send
# their arguments to its POST /run and print the output it streams back (SSE). The server runs each
# command in-process, one thread per run; mutations take STATE_LOCK.

STATE_LOCK = threading.RLock()
BOOT = uuid.uuid4().hex[:12]  # this process's start, for op_live
RUN = threading.local()  # per run in the server: env (the client's), cancel (an Event), out (emit(kind, text))
CLIENT_ENV = ("CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "XDG_RUNTIME_DIR", "CLAUDE_CODE_TMPDIR",
              "MOP_CLIENT_PID", "MOP_CLIENT_PGID",  # the client process, for session_pids
              "MOP_FOLLOW_OFFSETS",  # where a resumed run's follow starts
              "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID",  # who calls: session_identity
              "T3CODE_THREAD_ID",  # the caller's T3 Code thread, a route that outlives renames: routes_to
              "CLAUDE_CODE_ENTRYPOINT", "__CFBundleIdentifier", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",  # where it runs: detect_host
              "ANTIGRAVITY_SOURCE_METADATA")  # an Antigravity ACP session (T3 Code): session_or_none. Never a T3_ACP_MCP_* value
PATH_FLAGS = ("--file", "--worktree", "--root", "--path", "--project-root")
RESUMABLE = ("watch", "await-grant", "calm-wait", "measure-peak")  # rerun after a server restart
SERVER_LOG = os.path.join(DIR, "server.log")


class ClientGone(BaseException):
    """The client of a run disconnected. A BaseException, so `except Exception` does not stop it unwinding the run."""


def cenv(name):
    """The calling client's environment variable inside a server run, else this process's."""
    env = getattr(RUN, "env", None)
    return env.get(name) if env is not None else os.environ.get(name)


def nap(seconds):
    """time.sleep that ends a server run when its client is gone."""
    cancel = getattr(RUN, "cancel", None)
    if cancel is None:
        time.sleep(seconds)
    elif cancel.wait(seconds):
        raise ClientGone()


def session_or_none():
    """(session id, tool) of the calling Claude session or Codex thread, or (None, None). A T3 Code thread whose
    provider sets neither variable (Antigravity ACP, others) is known by its T3 thread id."""
    ids = {"claude": cenv("CLAUDE_CODE_SESSION_ID"), "codex": cenv("CODEX_THREAD_ID")}
    if ids["claude"] and ids["codex"]:  # one inherited the other's: a Codex thread started from a Claude session, or back
        tool = agent_tool(cenv("MOP_CLIENT_PID") or str(os.getpid())) or "codex"
        return ids[tool], tool
    for tool, sid in ids.items():
        if sid:
            return sid, tool
    thread = cenv("T3CODE_THREAD_ID")
    if thread:
        return thread, "antigravity" if cenv("ANTIGRAVITY_SOURCE_METADATA") else "t3"
    return None, None


def adopt_thread_identity():
    """After an in-place provider switch in a T3 Code thread (Claude to Antigravity ACP, for example), the
    session id changes but the thread does not. Move each live roster entry whose t3Thread is the caller's
    thread to the caller's new session id and tool, so the coordinator or member keeps its name. Runs before
    every command; writes only on a change. Skipped when the caller carries both a Claude and a Codex id: a
    child that one started from the other's shell inherits the thread variable and is not that thread."""
    thread = cenv("T3CODE_THREAD_ID")
    if not thread or (cenv("CLAUDE_CODE_SESSION_ID") and cenv("CODEX_THREAD_ID")):
        return
    sid, tool = session_or_none()
    if not sid:
        return
    def moved(roster):
        entries = list(roster["coordinators"].items()) + [(m["name"], m) for ms in roster["members"].values() for m in ms]
        return [(n, e) for n, e in entries if thread in (e.get("t3Thread"), e.get("sessionId")) and e.get("status") != "done"
                and e.get("sessionId") != sid]  # sessionId: a thread launched by T3 Code joined under its thread id
    roster = read_json(ROSTER) or {}
    if not roster or not moved(roster) or not STATE_LOCK.acquire(timeout=5):
        return  # a busy lock never fails the command: the next one moves it
    try:
        roster = load_roster()
        changed = moved(roster)
        for name, e in changed:
            log(f"identity {name}: session {str(e.get('sessionId'))[:12]} ({e.get('tool')}) -> {sid[:12]} ({tool}), "
                f"same T3 thread")
            print(f"identity: {name} now runs as {tool} session {sid} (same T3 Code thread)", file=sys.stderr)
            e["priorSessionId"], e["sessionId"], e["tool"] = e.get("sessionId"), sid, tool
            e["t3Thread"] = thread
            if e.get("role") == "scout":  # the old session's ticks are this scout's own, not a twin's
                st = read_json(scout_path(name)) or {}
                if e["priorSessionId"] in (st.get("sessions") or {}):
                    st["sessions"].pop(e["priorSessionId"])
                    write_json(scout_path(name), st)
        if changed:
            save_roster(roster)
    finally:
        unlock()


def session_identity():
    """(session id, tool) of the calling Claude session or Codex thread; exits 2 without one."""
    sid, tool = session_or_none()
    if sid:
        return sid, tool
    print("no session identity: Claude Code sets CLAUDE_CODE_SESSION_ID and T3 Code sets T3CODE_THREAD_ID; in Codex, run the command as "
          "CODEX_THREAD_ID=<this thread's id> coordinator.py ... (references/hosts/ says where to find the id)", file=sys.stderr)
    sys.exit(2)


def caller():
    """The coordinator this run acts as: the dashboard's actor (MOP_ACTOR, which clients cannot send), else the
    coordinator whose session id is the caller's, or C-new while the caller waits for C's handoff. Exits 2 for
    an unregistered session."""
    actor = (getattr(RUN, "env", None) or {}).get("MOP_ACTOR")
    if actor:
        return actor
    sid, _ = session_identity()
    for name, c in ((read_json(ROSTER) or {}).get("coordinators") or {}).items():
        if c.get("sessionId") == sid:
            return name
        if (((c.get("handoff") or {}).get("to")) or {}).get("sessionId") == sid:
            return f"{name}-new"
    print("this session is not a registered coordinator: run coordinator.py register <name>", file=sys.stderr)
    sys.exit(2)


def mark(data):
    """Send the client a resume marker (a string) that it passes back as MOP_FOLLOW_OFFSETS on a rerun."""
    out = getattr(RUN, "out", None)
    if out is not None:
        out("mark", data)


def in_run(fn):
    """fn for a thread that a run starts: it writes to the run's client and ends with the run."""
    ctx = dict(RUN.__dict__)

    def wrapped(*args):
        RUN.__dict__.update(ctx)
        try:
            fn(*args)
        except BaseException:  # ClientGone, or a failure the client can no longer see
            return
    return wrapped


class RunOutput:
    """sys.stdout or sys.stderr in the server: a run's writes go to its client, other threads' to the real stream."""

    def __init__(self, real, kind):
        self.real, self.kind = real, kind

    def write(self, text):
        out = getattr(RUN, "out", None)
        if out is None:
            return self.real.write(text)
        out(self.kind, text)
        return len(text)

    def flush(self):
        if getattr(RUN, "out", None) is None:
            self.real.flush()

    def __getattr__(self, name):
        return getattr(self.real, name)


@contextlib.contextmanager
def captured():
    """Collect the current run's stdout in a StringIO; stderr still reaches the client."""
    buf, prev = io.StringIO(), getattr(RUN, "out", None)
    if prev is None:
        with contextlib.redirect_stdout(buf):
            yield buf
        return
    RUN.out = lambda kind, text: buf.write(text) if kind == "out" else prev(kind, text)
    try:
        yield buf
    finally:
        RUN.out = prev


def server_url(path):
    try:
        port = int((read_json(CONFIG) or {}).get("dashboardPort") or 4720)
    except (TypeError, ValueError):
        port = 4720
    return f"http://127.0.0.1:{port}{path}"


def server_up():
    import urllib.request
    try:
        with urllib.request.urlopen(server_url("/health"), timeout=2) as r:
            return r.read().startswith(b"ok")
    except OSError:
        return False


def server_source():
    """The skill copy the server runs from: source.json (written by install), else this file's directory."""
    src = (read_json(SOURCE) or {}).get("path")
    here = os.path.dirname(os.path.realpath(__file__))
    return src if src and os.path.exists(os.path.join(src, "server.py")) else here


def start_server(src=None):
    """Start the server in the background and wait up to 20 s for it to answer."""
    path = os.path.join(src or server_source(), "server.py")
    if not os.path.exists(path):
        return f"no server: {path} does not exist; run install from the skill copy"
    os.makedirs(DIR, exist_ok=True)
    subprocess.Popen([sys.executable, "-I", path], stdin=subprocess.DEVNULL, stdout=open(SERVER_LOG, "a"),
                     stderr=subprocess.STDOUT, start_new_session=True, cwd=DIR)
    for _ in range(40):
        if server_up():
            return f"server started from {path}"
        time.sleep(0.5)
    return f"server did not answer within 20 s; see {SERVER_LOG}"


def restart_server(src):
    """Ask a running server to restart from skill copy src (it waits for the state lock), or start one."""
    import urllib.request
    if not server_up():
        return start_server(src)
    req = urllib.request.Request(server_url("/restart"), json.dumps({"source": src}).encode(),
                                 {"Content-Type": "application/json", "X-MOP-Client": "1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
    except OSError as exc:
        return f"server restart failed: {exc}"
    time.sleep(1)
    for _ in range(40):
        if server_up():
            return f"server restarted from {os.path.join(src, 'server.py')}"
        time.sleep(0.5)
    return f"server did not come back within 20 s; see {SERVER_LOG}"


def absolute_paths(argv):
    """Path flags resolved against the client's working directory: the server runs elsewhere."""
    out = []
    for i, a in enumerate(argv):
        if i and argv[i - 1] in PATH_FLAGS:
            a = os.path.abspath(os.path.expanduser(a))
        elif a.split("=", 1)[0] in PATH_FLAGS and "=" in a:
            flag, value = a.split("=", 1)
            a = f"{flag}={os.path.abspath(os.path.expanduser(value))}"
        out.append(a)
    return out


def agent_tool(pid):
    """claude or codex: the nearest agent program among pid's ancestors, else None. The server runs it for a
    client: a Codex sandbox may forbid ps."""
    procs = {}
    for line in subprocess.run(["ps", "-axo", "pid=,ppid=,comm="], capture_output=True, text=True).stdout.splitlines():
        f = line.split(None, 2)
        if len(f) == 3:
            procs[f[0]] = (f[1], os.path.basename(f[2]).lower())
    seen = set()
    while pid in procs and pid not in seen:
        seen.add(pid)
        ppid, name = procs[pid]
        if name in ("claude", "codex"):
            return name
        pid = ppid
    return None


def forward(script, argv):
    """forward_run, with a sandbox refusal reported in one line instead of a traceback."""
    try:
        return forward_run(script, argv)
    except PermissionError as exc:
        print(f"the sandbox blocked {script} ({exc.strerror}: {exc.filename or 'the lease server'}): run this "
              "command outside the sandbox only through the host’s authorized approval route (references/hosts/)", file=sys.stderr)
        return 77


def forward_run(script, argv):
    """Run `script argv` in the server and print its output as it streams; returns the exit code.
    Starts the server when none answers. A resumable command (watch, await-grant, ...) runs again
    after a server restart; any other command whose stream breaks exits 75."""
    import urllib.error
    import urllib.request
    env = {**{k: os.environ[k] for k in CLIENT_ENV if k in os.environ},
           "MOP_CLIENT_PID": str(os.getpid()), "MOP_CLIENT_PGID": str(os.getpgid(0))}
    resumable = bool(argv) and argv[0] in RESUMABLE
    started = False
    while True:
        body = json.dumps({"script": script, "argv": absolute_paths(argv), "env": env}).encode()
        req = urllib.request.Request(server_url("/run"), body, {"Content-Type": "application/json", "X-MOP-Client": "1"})
        try:
            resp = urllib.request.urlopen(req, timeout=60)
        except urllib.error.HTTPError as exc:
            print(f"server refused the command: HTTP {exc.code} {exc.read().decode(errors='replace')[:300]}", file=sys.stderr)
            return 1
        except OSError:
            if not started:
                started = True
                msg = start_server()
                if server_up():
                    print(msg, file=sys.stderr)
                    continue
                print(msg, file=sys.stderr)
                return 1
            if resumable:
                time.sleep(0.5)
                continue
            print("server down; start it: " + os.path.join(server_source(), "server.py"), file=sys.stderr)
            return 1
        event = None
        try:
            with resp:
                for raw in resp:
                    line = raw.decode().rstrip("\n")
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: ") and event:
                        data = json.loads(line[6:])
                        if event == "exit":
                            return data if isinstance(data, int) else 1
                        if event == "mark":
                            env["MOP_FOLLOW_OFFSETS"] = data
                            continue
                        stream = sys.stdout if event == "out" else sys.stderr
                        stream.write(data)
                        stream.flush()
        except (OSError, ValueError):
            pass
        if not resumable:
            print("server connection lost; the command may not have finished", file=sys.stderr)
            return 75
        started = False  # a restart is under way, or the server died: start one if none comes back
        time.sleep(0.5)


# ---------------------------------------------------------------- files and config


def read_json(path):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return None


# Live helper copies resolve bundled integrations from the installed release.
_scripts = Path(__file__).resolve().parent
if not (_scripts / "server.py").is_file():
    _scripts = Path(server_source())
CLOUD_PROVIDERS = {p.stem: p for p in (_scripts.parent / "references" / "cloud-providers").glob("*.py")}
MEMBER_TOOLS = TOOLS + tuple(sorted(CLOUD_PROVIDERS))


@lru_cache(maxsize=None)
def cloud_adapter(provider):
    spec = importlib.util.spec_from_file_location(provider, CLOUD_PROVIDERS[provider])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def load_machine():
    raw = read_json(CONFIG) or {}
    cfg = {**MACHINE_DEFAULTS, **raw}
    cfg["configured"] = bool(raw.get("configured"))
    return cfg


def registry(machine=None):
    """Lease classes: config.json "classes", else the default BUILD and E2E. A stored class
    takes the default registry's fields it lacks (a custom class: defaultCpus 0)."""
    machine = machine or load_machine()
    stored = machine.get("classes") or DEFAULT_REGISTRY
    return {n: json.loads(json.dumps({"defaultCpus": 0, "stallMinutes": STALL_MINUTES, **DEFAULT_REGISTRY.get(n, {}), **c}))
            for n, c in stored.items()}


def reclaim_minutes(cls, machine=None):
    """The class's reclaimMinutes: set, else 0 for a pool class (its resource has its own expiry
    handling, and its run may work on the resource from outside the worktree), else RECLAIM_MINUTES."""
    spec = registry(machine)[cls]
    if spec.get("reclaimMinutes") is not None:
        return spec["reclaimMinutes"]
    return 0 if spec.get("pool") else RECLAIM_MINUTES


def stalled(entry):
    """True when the auto grant passes over this queue entry: it waited too long for its own coordinator, or
    (createdShort) a pool resource made for it was under its minFreeGiB, so it waits for one that fits
    (clear_short) and blocks nobody meanwhile."""
    return bool((entry.get("stall") or {}).get("stalled")) or entry.get("createdShort") is not None


def queue_head(queue):
    """The entry the next grant goes to: the first ready entry (not on hold) that is not stalled."""
    return next((q for q in queue if not q.get("hold") and not stalled(q)), None)


def blocked_by(queue, entry_id):
    """The ready entry ahead of entry_id that it must wait for, or None when every ready entry ahead of it is
    stalled. A stalled entry keeps its place but blocks nobody, and its own coordinator can still take it."""
    for q in queue:
        if q.get("hold"):
            continue
        if q["id"] == entry_id:
            return None
        if not stalled(q):
            return q
    return None


def class_names(machine=None):
    return list(registry(machine))


def project_class_defaults(cls):
    reg = registry().get(cls, {})
    return {"maxMinutes": reg.get("maxMinutes", 0), "minutesMode": "fixed", "peakMode": "learn",
            "defaultGiB": reg.get("defaultGiB", 0), "defaultCpus": reg.get("defaultCpus", 0)}


def project_key(root):
    """Slug of the main checkout plus a short hash, shared by every worktree of a repository."""
    root = os.path.abspath(os.path.expanduser(root))
    out = subprocess.run(["git", "-C", root, "rev-parse", "--git-common-dir"], capture_output=True, text=True)
    base = root
    if out.returncode == 0 and out.stdout.strip():
        common = os.path.realpath(os.path.join(root, out.stdout.strip()))
        base = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    slug = re.sub(r"[^a-z0-9]+", "-", os.path.basename(base).lower()).strip("-") or "project"
    return f"{slug}-{hashlib.sha256(base.encode()).hexdigest()[:6]}", base


def load_project(key, root=None):
    raw = read_json(os.path.join(PROJECTS, f"{key}.json")) or {}
    proj = {**PROJECT_DEFAULTS, "key": key, "root": root, **raw}
    proj["configured"] = bool(raw.get("configured"))
    stored = proj.get("classes", {})
    proj["classes"] = {c: {**project_class_defaults(c), "samples": [], "cpuSamples": [], "runMinutes": [], **stored.get(c, {})} for c in class_names()}
    return proj


def save_project(proj):
    write_json(os.path.join(PROJECTS, f"{proj['key']}.json"), proj)


RESOURCES = {"gib": ("samples", "defaultGiB"), "cpus": ("cpuSamples", "defaultCpus")}


def class_peak(proj, cls, kind="gib"):
    """Expected peak GiB (kind gib) or cores (kind cpus) of a class run. GiB, learn: max of
    the last 5 samples, the default a floor until 3 exist; fixed: the default. Cores: always
    the set default (0 = no core charge); core samples only inform the coordinators' vote."""
    c = proj["classes"][cls] if proj else project_class_defaults(cls)
    samples_key, default_key = RESOURCES[kind]
    samples = c.get(samples_key, [])
    if kind == "cpus" or c.get("peakMode") == "fixed":
        return c[default_key]
    if len(samples) >= SAMPLES_TRUSTED:
        return max(samples)
    return max([c[default_key], *samples])


def observed_peak(proj, cls, kind="gib"):
    """The coordinator's own observation: max of the last 5 measured samples once 3
    exist in learn mode; else None (a default is a rule, not an observation)."""
    c = proj["classes"][cls] if proj else {}
    samples = c.get(RESOURCES[kind][0], [])
    if c.get("peakMode") == "fixed" or len(samples) < SAMPLES_TRUSTED:
        return None
    return max(samples)


def undersized(cls, key, gib, margin):
    """Refusal text when a requested GiB is below the observed peak of the class in project
    key by more than margin (a fraction), else None. A request without GiB is not checked:
    the coordinator charges its own figure. Cores are not checked: observed cores only
    inform the coordinators' vote on defaultCpus."""
    proj = load_project(key) if key else None
    seen = observed_peak(proj, cls)
    if not (gib and seen and gib < seen * (1 - margin)):
        return None
    return (f"undersized {cls}: {gib:g} GiB asked, {seen:g} GiB observed (margin {margin:.0%}); ask for at least "
            "the observed peak, or tell your coordinator why this run is smaller")


def typical_minutes(proj, cls):
    """Median of recorded run minutes, once 3 exist; else None."""
    runs = sorted((proj["classes"][cls] if proj else {}).get("runMinutes", []))
    return runs[len(runs) // 2] if len(runs) >= SAMPLES_TRUSTED else None


def suggested_minutes(proj, cls):
    """learn: p90 of the last 10 runs plus 25%, at least 5, at most the configured maximum (0: no maximum).
    A reference for members; it never limits a lease or sets its length. fixed (or fewer than 3 runs): None."""
    c = proj["classes"][cls] if proj else project_class_defaults(cls)
    runs = sorted(c.get("runMinutes", []))
    if c.get("minutesMode") != "learn" or len(runs) < SAMPLES_TRUSTED:
        return None
    p90 = runs[max(0, -(-9 * len(runs) // 10) - 1)]
    suggested = int(max(5, -(-p90 * 1.25 // 1)))
    return min(c["maxMinutes"], suggested) if c["maxMinutes"] else suggested


def length_limit(cls, key):
    """Max lease minutes of class cls in project key: the configured maximum (the registry
    default without one); 0 means no limit. Learned run times never lower it: runs cannot
    outlast the limit, so a limit learned from them could only shrink."""
    proj = load_project(key) if key else None
    return (proj["classes"][cls] if proj else project_class_defaults(cls))["maxMinutes"]


def over_limit(cls, key, minutes):
    """Refusal text when minutes is over the class limit, else None."""
    limit = length_limit(cls, key)
    if limit and minutes > limit:
        return f"{minutes} min is over the {limit}-min {cls} limit; split the run into parts of at most {limit} min"
    return None


def extension_refusal(held, cls, minutes):
    """Refusal text when held, expiring minutes from now, would run longer than the class
    limit, else None."""
    expires = now() + dt.timedelta(minutes=minutes)
    total = (expires - dt.datetime.fromisoformat(held["grantedAt"])).total_seconds() / 60
    limit = length_limit(cls, held.get("project"))
    if limit and total > limit:
        return f"the lease would run {total:.0f} min, over the {limit}-min {cls} limit; release it and queue the rest"
    return None


def extend_lease(held, cls, minutes):
    """Set held's expiry to minutes from now. The caller holds the lock, saves and logs.
    Returns (exit, text): 0 with the new expiry, 2 when the lease would then run
    longer than the class limit."""
    why = extension_refusal(held, cls, minutes)
    if why:
        return 2, why
    held["expiresAt"] = (now() + dt.timedelta(minutes=minutes)).isoformat()
    return 0, held["expiresAt"]


# ---------------------------------------------------------------- state, ledger and roster


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def lock():
    """The state lock: one mutation at a time. Only the server holds it; clients never write the state dir."""
    if not STATE_LOCK.acquire(timeout=30):
        sys.exit("state lock busy for 30 s")


def unlock():
    STATE_LOCK.release()


def log(line):
    with open(LOG, "a") as f:
        f.write(f"{now().isoformat()} {line}\n")


def note(by, text, pr=None):
    rec = {"at": now().isoformat(), "by": by, "text": text}
    if pr:
        rec["pr"] = pr
    with open(LEDGER, "a") as f:
        f.write(json.dumps(rec) + "\n")


def id_owner(lease_id, names):
    """The coordinator whose name prefixes lease_id ("<coordinator>-q-..."), longest name
    first, so claude-kb-q-x belongs to claude-kb, not to claude. None when none does."""
    for n in sorted(names, key=len, reverse=True):
        if lease_id.startswith(n + "-"):
            return n
    return None


def load_roster():
    roster = json.load(open(ROSTER)) if os.path.exists(ROSTER) else {}
    roster.setdefault("leases", "off")
    roster.setdefault("coordinators", {})
    roster.setdefault("members", {})
    roster.setdefault("streams", {})
    roster.setdefault("helpers", {})
    roster.setdefault("roles", {})
    return roster


def save_roster(roster):
    tmp = ROSTER + ".tmp"
    with open(tmp, "w") as f:
        json.dump(roster, f, indent=1)
    os.replace(tmp, ROSTER)


def asleep(coord):
    return bool(coord) and coord.get("status") == "idle"


def live(coord):
    """A sleeping (idle) coordinator stays live: it has no heartbeat schedule, but its
    session still takes messages and wakes on new work, so it keeps its PRs and name."""
    if not coord:
        return False
    if asleep(coord):
        return True
    age = now() - dt.datetime.fromisoformat(coord["heartbeat"])
    return age < dt.timedelta(minutes=LIVE_MINUTES)


def find_session(roster, session_id):
    for name, c in roster["coordinators"].items():
        if c.get("sessionId") == session_id:
            return {"role": "coordinator", "coordinator": name, "name": name, "live": live(c)}
    for coord, members in roster["members"].items():
        for m in members:
            if m.get("sessionId") == session_id:
                return {"role": "member", "coordinator": coord, "name": m["name"], "live": live(roster["coordinators"].get(coord))}
    for role, route in roster.get("roles", {}).items():
        if route.get("thread_id") == session_id:
            return {"role": role, "title": route.get("title", ""), "environment_id": route.get("environment_id")}
    for resource, route in roster.get("helpers", {}).items():
        if route.get("thread_id") == session_id:
            return {"role": "helper", "resource": resource, "title": route.get("title", ""), "access": route.get("access", "unspecified")}
    return None


# ---------------------------------------------------------------- lease state and budget


def load():
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    queue = state.setdefault("queue", {})
    resources = state.setdefault("resources", {})
    for c in class_names():
        state.setdefault(c, [])
        queue.setdefault(c, [])
        resources.setdefault(c, [])
    return state


def order(queue):
    """Higher priority first. The sort is stable, so entries of one priority keep their order (FIFO)."""
    queue.sort(key=lambda q: -q.get("priority", 0))


def task_priority(roster, coord, holder):
    """Priority of the member that a queue entry's holder names (its first word), else 0."""
    name = holder.partition(" ")[0]
    m = next((x for x in roster["members"].get(coord, []) if x["name"] == name), None)
    return (m or {}).get("priority", 0)


def queue_entry(state, roster, cls, id, coordinator=None, holder=None, minutes=None, gib=None, cpus=None,
                commands=None, worktree=None, priority=None, front=False, by=None, changed_by=None,
                prefer=None, resource=None, min_free=None):
    """Add queue entry id to class cls, or change the given fields of an existing one, and
    re-order the queue. The caller holds the lock and saves. changed_by names the
    coordinator in a priority change's event. Returns (exit, text):
    0 with the position, 2 when minutes is over the class limit, gib or cpus is over the
    whole budget, or a new entry lacks coordinator and holder."""
    queue = state["queue"][cls]
    existing = next((q for q in queue if q["id"] == id), None)
    b = budget(state, load_machine())
    for asked, limit, unit in ((gib, b["limitGiB"], "GiB"), (cpus, b["limitCpus"], "cores")):
        if asked and asked > limit:
            return 2, f"{asked:g} {unit} is over the whole {limit:g}-{unit} budget; split the run into smaller parts"
    if minutes:
        key = project_key(worktree)[0] if worktree else (existing or {}).get("project")
        why = over_limit(cls, key, minutes)
        if why:
            return 2, why
    if existing:
        if minutes:
            existing["minutes"] = minutes
        if gib:
            existing["gib"] = gib
        if cpus:
            existing["cpus"] = cpus
        if holder:
            existing["holder"] = holder
        if commands:
            existing["commands"] = commands
        if worktree:
            existing["project"] = project_key(worktree)[0]
            existing["worktree"] = worktree
        if prefer:
            existing["prefer"] = prefer
        if resource:
            existing["wantResource"] = resource
        if min_free:
            existing["minFreeGiB"] = min_free
            existing.pop("createdShort", None)  # a new floor: a new resource may meet it
        if priority is not None and priority != existing.get("priority", 0):
            existing["priority"] = priority
            log(f"priority {cls} {id} {priority}" + (f" by={changed_by}" if changed_by else ""))
            if changed_by and changed_by != existing["coordinator"]:
                say(changed_by, f"PRIORITY {cls} {id} {priority} by={changed_by}", existing["coordinator"])
        if by:
            log(f"request {cls} {existing['coordinator']} {id} changed {existing['holder']} by={by}")
            say(by, f"REQUEST {cls} {id} changed {existing['holder']}: check it and grant it with acquire when the host and budget allow",
                existing["coordinator"])
    else:
        if not (coordinator and holder):
            return 2, "a new queue entry needs --holder"
        if priority is None:
            priority = task_priority(roster, coordinator, holder)
        entry = {"coordinator": coordinator, "holder": holder, "id": id, "priority": priority,
                 "since": now().isoformat()}
        if minutes:
            entry["minutes"] = minutes
        if gib:
            entry["gib"] = gib
        if cpus:
            entry["cpus"] = cpus
        if commands:
            entry["commands"] = commands
        if worktree:
            entry["project"] = project_key(worktree)[0]
            entry["worktree"] = worktree
        if prefer:
            entry["prefer"] = prefer
        if resource:
            entry["wantResource"] = resource
        if min_free:
            entry["minFreeGiB"] = min_free
        if front:
            entry["priority"] = max([priority] + [q.get("priority", 0) for q in queue])
            queue.insert(0, entry)
        else:
            queue.append(entry)
        # A member's own request logs "request" and lands in its coordinator's inbox.
        verb = "request" if by else "wait"
        log(f"{verb} {cls} {coordinator} {id} {holder}" + (f" priority={entry['priority']}" if entry["priority"] else "")
            + (f" by={by}" if by else ""))
        if by:
            say(by, f"REQUEST {cls} {id} {holder}" + (f" priority {entry['priority']}" if entry["priority"] else "")
                + ": check it and grant it with acquire when the host and budget allow", coordinator)
    order(queue)
    return 0, f"position {[q['id'] for q in queue].index(id) + 1}"


def save(state, machine):
    state["budget"] = budget(state, machine)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE)


# ---------------------------------------------------------------- pooled resources


RESOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")


def pool_spec(cls, machine=None):
    """The pool of a class that leases named resources (a VM, a device, a seat), else None.
    Fields: create, start, stop, delete, recycle, health, clean, find (shell commands, each optional), max (resources
    that may exist, 0 = no cap), min (usable resources under which a delete after a failed restart alerts the
    coordinators, POOL-LOW; 0 = never), and minFreeGiB and minMemGiB (the health floors). A command reads MOP_CLASS, MOP_RESOURCE, MOP_RESOURCE_INFO
    (JSON), MOP_LEASE_ID and MOP_WORKTREE from its environment. When the request named
    preferences, it also reads MOP_PREFER (JSON) and MOP_PREFER_<KEY> for each. A create that fails after
    it made a resource prints the resource's JSON anyway and exits non-zero: the pool keeps it as failed
    (reason create), and the upkeep deletes it."""
    return registry(machine).get(cls, {}).get("pool")


def parse_prefer(items):
    """KEY=VALUE strings to a dict; raises ValueError on a malformed item."""
    prefer = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key) or not value:
            raise ValueError(f"{item!r} is not KEY=VALUE (key: letters, digits, _; value not empty)")
        prefer[key] = value
    return prefer


def prefer_matches(info, prefer):
    return all(str((info or {}).get(k)) == v for k, v in prefer.items())


def pool_env(cls, name="", info=None, lease_id=None, worktree=None, prefer=None):
    env = {**os.environ, "MOP_CLASS": cls, "MOP_RESOURCE": name, "MOP_RESOURCE_INFO": json.dumps(info or {})}
    if prefer:
        env["MOP_PREFER"] = json.dumps(prefer)
        for key, value in prefer.items():
            env["MOP_PREFER_" + key.upper()] = value
    for key, value in (("MOP_LEASE_ID", lease_id), ("MOP_WORKTREE", worktree)):
        if value:
            env[key] = value
    return env


def pool_run(cmd, env, timeout=3600):
    """Run a pool command in a shell. Returns (ok, stdout, error text)."""
    try:
        p = subprocess.run(cmd, shell=True, env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, "", str(e)
    return p.returncode == 0, p.stdout, (p.stderr or p.stdout).strip()[-300:]


def pool_info(out):
    """The JSON object a create command printed (the whole output, else its last JSON line),
    as (name, info without the name); (None, None) without a valid name."""
    candidates = [out] + list(reversed(out.strip().splitlines()))
    for text in candidates:
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("name"), str) and RESOURCE_NAME.match(data["name"]):
            return data["name"], {k: v for k, v in data.items() if k != "name"}
    return None, None


POOL_STUCK_MINUTES = 90  # longer than a pool command's one-hour timeout
BUSY_STATES = ("creating", "assigning", "stopping", "deleting", "recycling", "checking")
RECYCLE_TIMEOUT = 900  # seconds; a recycle that runs longer counts as unreachable, never as failed


HEALTH_TIMEOUT = 180  # seconds; a health check that runs longer counts as unreachable
CLEAN_TIMEOUT = 600  # seconds; a release cleanup that runs longer is stopped, and the health check runs
FIND_TIMEOUT = 120  # seconds; for the find command after a create died
HEALTH_MIN_FREE_GIB, HEALTH_MIN_MEM_GIB = 10, 2  # defaults for a pool's minFreeGiB and minMemGiB
# Why a resource is failed. The server's pool upkeep deletes a failed resource only for these reasons. Any other
# reason, or none (a resource failed before reasons existed), is quarantined: kept until a coordinator marks it
# again. The kept reasons: unreachable (not reset, so its files stay for a check), delete (its delete failed
# once), dead-<op> (an op whose process died: its remote command may still run).
FAIL_DELETE = ("create", "start", "health", "retire", "manual")


def set_state(res, state):
    """Change a resource's state and stamp when, for the idle and stuck checks. A state other than failed
    clears the failure reason."""
    res["state"], res["since"] = state, now().isoformat()
    if state != "failed":
        res.pop("failReason", None)
        res.pop("failDetail", None)


def host_hold(state, cls, reason):
    """Hold admission of cls for a fault on this Mac (health outcome host), unless a hold is set: no grant runs a
    health check that cannot pass, and no resource is quarantined for it. A coordinator clears it (admission
    clear) once the fault is fixed. The caller holds the lock and saves. Returns whether this call set it."""
    holds = state.setdefault("admission", {})
    if cls in holds:
        return False
    holds[cls] = {"by": "pool", "reason": reason, "at": now().isoformat()}
    return True


def host_held(cls, name, reason, tail):
    """Log and announce a hold that host_hold set, after the lock is released."""
    log(f"admission hold {cls} by=pool resource={name} reason={json.dumps(reason)} {tail}")
    say("pool", f"HOST-FAULT {cls}: {reason}. Admission of {cls} is on hold and no VM was marked; "
                f"after the fix, run admission clear {cls}")


def restart_tried(cls, name, token):
    """Whether resource name (claimed with token) was already restarted once for a failed env."""
    lock()
    try:
        res = op_current(load(), cls, name, token)
        return bool(res and res.get("restartedAt"))
    finally:
        unlock()


def failed_restart(cls, name, info, token):
    """Health outcome restart: the env failed but the resource's own checks pass. Run the stop command once,
    without the lock (the caller holds the resource claimed with token); the next grant that picks the stopped
    resource starts it and checks it again. Returns (stopped, error); stopped is None when it was restarted
    before or the class has no stop command, so failed_restart_end deletes it."""
    spec = pool_spec(cls) or {}
    if not spec.get("stop"):
        return None, "the class has no stop command"
    if restart_tried(cls, name, token):
        return None, "restarted once already"
    ok, _, err = pool_run(spec["stop"], pool_env(cls, name, info))
    return ok, err


def failed_restart_end(state, cls, res, stopped, detail):
    """Under the lock, after failed_restart: mark the resource stopped (restartedAt set, out of rotation until a
    grant starts it), or failed with reason health when it was restarted before or its stop failed (the pool
    upkeep deletes it). Returns (event, line): the log event and a POOL-LOW line for say when the pool falls
    under its min, else None."""
    if stopped:
        res["restartedAt"] = now().isoformat()
        end_op(res, "stopped")
        return "failed-restarted", None
    res.pop("restartedAt", None)
    mark_failed(res, "health", detail)
    floor = (pool_spec(cls) or {}).get("min") or 0
    usable = sum(r["state"] != "failed" and not r["name"].startswith("pending-") for r in state["resources"][cls])
    low = (f"POOL-LOW {cls}: {usable} usable of minimum {floor} after {res['name']} was retired for a failed env "
           f"({detail})") if usable < floor else None
    return "failed-retired", low


def mark_failed(res, reason, detail=""):
    """End any operation and mark the resource failed for reason: out of rotation, and deleted by the pool
    upkeep only when reason is in FAIL_DELETE."""
    end_op(res, "failed")
    res["failReason"], res["failDetail"] = reason, " ".join(str(detail or "").split())[:200]


def begin_op(res, kind, state, lease_id=None):
    """Claim a resource for one lifecycle step (create, start, stop, delete, assign): it takes
    the busy state and an op token. The caller holds the lock, saves, and later revalidates the
    token under the lock before it writes anything. Returns the token."""
    token = uuid.uuid4().hex
    res["op"] = {"kind": kind, "token": token, "pid": os.getpid(), "boot": BOOT, "for": lease_id}
    set_state(res, state)
    return token


def op_current(state, cls, name, token):
    """The resource called name when its op token is still token, else None: it was reset or
    removed while the command ran, and the caller must not write to it."""
    res = find_resource(state, cls, name)
    return res if res and (res.get("op") or {}).get("token") == token else None


def record_health(res, facts):
    """Keep a healthy check's free disk and memory on the resource (freeGiB, memAvailGiB, checkedAt), so a pick
    can skip a resource under a request's minFreeGiB without a check, and resource list shows them."""
    for key in ("freeGiB", "memAvailGiB"):
        if isinstance((facts or {}).get(key), (int, float)):
            res[key] = facts[key]
    res["checkedAt"] = now().isoformat()


def clear_short(state, cls, free):
    """A resource of cls passed its health check with free GiB free on disk: each queued entry that waits
    for a resource of at least that size (createdShort) is ready again and goes first."""
    if not isinstance(free, (int, float)):
        return
    for q in state["queue"].get(cls, []):
        if q.get("createdShort") is not None and q.get("minFreeGiB", 0) <= free:
            q.pop("createdShort")


def end_op(res, state):
    res.pop("op", None)
    res.pop("for", None)
    set_state(res, state)


def op_live(op):
    """Whether the process that began op still runs it: the server keeps its pid across a restart (exec), so its boot must match too."""
    pid = op.get("pid")
    return bool(pid) and pid_alive(pid) and (pid != os.getpid() or op.get("boot") == BOOT)


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def find_resource(state, cls, name):
    return next((r for r in state["resources"][cls] if r["name"] == name), None)


def stop_resource(cls, name):
    """Stop an unheld running resource when its class has a stop command. It claims the
    resource (op stop), runs the command without the lock, then marks it stopped, or free again
    when the stop failed. Returns True when it ran. A resource that is held, busy or not free is
    left alone."""
    spec = pool_spec(cls) or {}
    if not spec.get("stop"):
        return False
    lock()
    try:
        state, machine = load(), load_machine()
        res = find_resource(state, cls, name)
        if (res is None or res["state"] != "free" or res.get("op")
                or any(h.get("resource") == name for h in state[cls])):
            return False
        token, info = begin_op(res, "stop", "stopping"), res.get("info")
        save(state, machine)
    finally:
        unlock()
    ok, _, err = pool_run(spec["stop"], pool_env(cls, name, info))
    lock()
    try:
        state, machine = load(), load_machine()
        res = op_current(state, cls, name, token)
        if res:
            end_op(res, "stopped" if ok else "free")
            save(state, machine)
        log(f"resource {'stopped' if ok else 'stop-failed'} {cls} {name}" + ("" if ok else f" error={json.dumps(err)}")
            + ("" if res else " (reset while it ran)"))
    finally:
        unlock()
    return True


def json_tail(out):
    """The last line of a command's output that is a JSON object, else {}."""
    for line in reversed((out or "").strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def recycle_run(cls, name, info, lease_id=None, worktree=None):
    """Run the class's recycle command on resource name, without the lock. The command resets the resource
    and checks it, then prints one JSON line: {"freeGiB": N} with exit 0 when it is clean, or
    {"failed": "<reason>"} with a non-zero exit when it reached the resource and the reset or the check failed.
    Returns (outcome, detail): recycled (the JSON line, a dict: freeGiB and any facts for the holder), failed (the reason; the caller destroys the
    resource), unreachable (any other failure, such as a missing ssh key or a network fault: the resource is
    kept, never destroyed for it) or none (the class has no recycle command)."""
    spec = pool_spec(cls) or {}
    if not spec.get("recycle"):
        return "none", None
    ok, out, err = pool_run(spec["recycle"], pool_env(cls, name, info, lease_id, worktree), RECYCLE_TIMEOUT)
    tail = json_tail(out)
    if ok:
        return "recycled", tail
    if tail.get("failed"):
        return "failed", str(tail["failed"])
    return "unreachable", err or "no output"


def health_run(cls, name, info, lease_id=None, worktree=None):
    """Run the class's health command on resource name, without the lock, before a grant. The command prints
    one JSON line with exit 0: {"freeGiB": N, "memAvailGiB": M, ...}, or {"failed": "<reason>"} with a non-zero
    exit when it reached the resource and found it broken, {"stopped": "<reason>"} when the resource is stopped
    (start it, do not delete it), or {"hostError": "<reason>"} when this Mac cannot check any resource (for
    example expired credentials), or {"restart": "<reason>"} when its env failed but its own checks pass.
    Returns (outcome, detail): ok (the JSON line, a dict), failed (the reason: a failed check, or free disk or
    memory under the pool's minFreeGiB or minMemGiB), stopped, host, restart (failed_restart), unreachable
    (any other failure) or none (the class has no health command)."""
    spec = pool_spec(cls) or {}
    if not spec.get("health"):
        return "none", None
    ok, out, err = pool_run(spec["health"], pool_env(cls, name, info, lease_id, worktree), HEALTH_TIMEOUT)
    tail = json_tail(out)
    if not ok:
        for key, outcome in (("hostError", "host"), ("stopped", "stopped"), ("restart", "restart"), ("failed", "failed")):
            if tail.get(key):
                return outcome, str(tail[key])
        return "unreachable", err or "no output"
    for key, floor, what in (("freeGiB", spec.get("minFreeGiB", HEALTH_MIN_FREE_GIB), "disk on /"),
                             ("memAvailGiB", spec.get("minMemGiB", HEALTH_MIN_MEM_GIB), "memory")):
        value = tail.get(key)
        if not isinstance(value, (int, float)):
            return "failed", f"health printed no {key}"
        if value < floor:
            return "failed", f"only {value:g} GiB {what} free, under {floor:g} GiB"
    return "ok", tail


def delete_claimed(cls, name, token, info):
    """Delete a resource this caller claimed (begin_op delete, saved), without the lock held: run the class's
    delete command, then remove the resource from the pool, or mark it failed (reason delete, so the pool
    upkeep does not try again every minute) when delete failed or the class has none. Returns (outcome,
    error): deleted, failed, or reset (it was reset or removed while delete ran; nothing is written)."""
    spec = pool_spec(cls) or {}
    ok, err = False, "the class has no delete command"
    if spec.get("delete"):
        ok, _, err = pool_run(spec["delete"], pool_env(cls, name, info))
    lock()
    try:
        state, machine = load(), load_machine()
        res = op_current(state, cls, name, token)
        if res is None:
            return "reset", err
        if ok:
            state["resources"][cls].remove(res)
        else:
            mark_failed(res, "delete", err)
        save(state, machine)
        return ("deleted" if ok else "failed"), err
    finally:
        unlock()


def destroy_recycled(cls, name, token, info, reason, lease_id, coordinator):
    """Destroy a resource whose recycle failed (claimed with op delete, saved), log it and tell the lease's
    coordinator. Returns a line for the member."""
    tail = f"for={lease_id} coordinator={coordinator}"
    outcome, err = delete_claimed(cls, name, token, info)
    if outcome == "deleted":
        log(f"resource destroyed {cls} {name} reason={json.dumps(reason)} {tail}")
        say("pool", f"RECYCLE-DESTROYED {cls} {name} for {lease_id}: {reason}; deleted and removed from the pool", coordinator)
        return f"destroyed {name}: {reason}; removed from the {cls} pool"
    log(f"resource destroy-failed {cls} {name} reason={json.dumps(reason)} error={json.dumps(err)} {tail}")
    say("pool", f"RECYCLE-DESTROY-FAILED {cls} {name} for {lease_id}: recycle failed ({reason}), delete failed ({err}); "
                f"it is marked failed: check it, then resource remove {cls} --name {name} --delete", coordinator)
    return f"recycle of {name} failed ({reason}) and delete " + (
        f"failed ({err}); marked failed, ask your coordinator" if outcome == "failed" else "ran while it was reset; ask your coordinator")


def recycle_note(cls, name, outcome, detail, tail):
    """Log a recycle that kept the resource (recycled or unreachable). Returns a line for the member."""
    if outcome == "none":
        return f"{name} not recycled: {cls} has no recycle command"
    if outcome == "recycled":
        free, saved = (detail or {}).get("freeGiB"), (detail or {}).get("savedRef")
        log(f"resource recycled {cls} {name}" + (f" free={free} GiB" if free is not None else "")
            + (f" saved={saved} paths={(detail or {}).get('savedDirty')}" if saved else "") + f" {tail}")
        return f"recycled {name}" + (f": {free} GiB free" if free is not None else "") + (
            f"; the {(detail or {}).get('savedDirty')} changed paths found there are saved on it as {saved}" if saved else "")
    log(f"resource recycle-unreachable {cls} {name} kept error={json.dumps(detail)} {tail}")
    return f"could not reach {name} to recycle it ({detail}); kept unrecycled: check your ssh key (ssh-add)"


def recycle_released(cls, name, token, info, lease_id, coordinator, worktree=None):
    """After a release, recycle the resource this caller claimed (begin_op recycle, saved), without the lock
    held. A clean or unreachable recycle frees it; a failed one destroys it (delete, then out of the pool).
    Logs the outcome and returns a line for the member."""
    tail = f"for={lease_id} coordinator={coordinator}"
    outcome, detail = recycle_run(cls, name, info, lease_id, worktree)
    lock()
    try:
        state, machine = load(), load_machine()
        res = op_current(state, cls, name, token)
        if res is None:
            log(f"resource recycle-reset {cls} {name} {tail}")
            return f"{name} was reset while it was recycled; ask your coordinator"
        if outcome == "failed":
            token, info = begin_op(res, "delete", "deleting", lease_id), res.get("info")
        else:
            end_op(res, "free")  # also stamps the idle clock for the server's pool upkeep
        save(state, machine)
    finally:
        unlock()
    if outcome == "failed":
        return destroy_recycled(cls, name, token, info, detail, lease_id, coordinator)
    return recycle_note(cls, name, outcome, detail, tail)


def clean_run(cls, name, info, lease_id=None, worktree=None):
    """Run the class's clean command on resource name, without the lock: best effort, at most CLEAN_TIMEOUT.
    The command frees disk and prints one JSON line, {"freeBeforeGiB": B, "freeAfterGiB": A, ...}.
    Returns (ok, detail): the JSON line (a dict), else the error text. None without a clean command."""
    spec = pool_spec(cls) or {}
    if not spec.get("clean"):
        return None
    ok, out, err = pool_run(spec["clean"], pool_env(cls, name, info, lease_id, worktree), CLEAN_TIMEOUT)
    tail = json_tail(out)
    return (True, tail) if ok else (False, tail.get("failed") or err or "no output")


def health_released(cls, name, token, info, lease_id, coordinator, worktree=None):
    """After a release, run the class's clean command (best effort), then its health command, on the resource
    this caller claimed (begin_op health, state checking, saved), without the lock held. Healthy: free again. Failed (under the pool's floors, or a
    failed check): marked failed with reason health, and the server's pool upkeep deletes it. Stopped: marked
    stopped, and the next grant starts it. Host (this Mac cannot check it): free again, and the class's
    admission is held (host_hold). Unreachable: marked failed with reason unreachable, kept. Logs the outcome
    and returns a line for the member."""
    tail = f"for={lease_id} coordinator={coordinator}"
    cleaned, freed = clean_run(cls, name, info, lease_id, worktree) or (None, None), ""
    if cleaned[0]:
        before, after = cleaned[1].get("freeBeforeGiB"), cleaned[1].get("freeAfterGiB")
        freed = f"; cleaned {before} -> {after} GiB free"
        log(f"resource cleaned {cls} {name} before={before} GiB after={after} GiB detail={json.dumps(cleaned[1])} {tail}")
    elif cleaned[0] is False:  # best effort: the health check below decides
        freed = "; its cleanup failed"
        log(f"resource clean-failed {cls} {name} error={json.dumps(cleaned[1])} {tail}")
    outcome, detail = health_run(cls, name, info, lease_id, worktree)
    stopped, stop_err = failed_restart(cls, name, info, token) if outcome == "restart" else (None, None)
    lock()
    try:
        state, machine = load(), load_machine()
        res = op_current(state, cls, name, token)
        if res is None:
            log(f"resource health-reset {cls} {name} {tail}")
            return f"{name} was reset while its health was checked; ask your coordinator"
        held, event, low = False, None, None
        if outcome == "restart":
            event, low = failed_restart_end(state, cls, res, stopped, detail if stopped is not False else f"{detail}; stop failed: {stop_err}")
        elif outcome in ("ok", "none", "host"):
            if outcome != "host":
                res.pop("restartedAt", None)
            if outcome == "ok":
                record_health(res, detail)
                clear_short(state, cls, res.get("freeGiB"))
            end_op(res, "free")  # also stamps the idle clock for the server's pool upkeep
            held = outcome == "host" and host_hold(state, cls, detail)
        elif outcome == "stopped":
            end_op(res, "stopped")
        else:
            mark_failed(res, "unreachable" if outcome == "unreachable" else "health", detail)
        save(state, machine)
    finally:
        unlock()
    if outcome in ("ok", "none"):
        facts = detail or {}
        log(f"resource healthy {cls} {name} free={facts.get('freeGiB')} GiB mem={facts.get('memAvailGiB')} GiB {tail}")
        return f"{name} is healthy ({facts.get('freeGiB')} GiB disk, {facts.get('memAvailGiB')} GiB memory free{freed}); back in the pool"
    if event:
        log(f"resource {event} {cls} {name} detail={json.dumps(detail)}" + (f" stop={json.dumps(stop_err)}" if stopped is not True and stop_err else "") + f" {tail}")
        if low:
            say("pool", low)
        if event == "failed-restarted":
            return f"{name}'s env failed but the VM checks pass ({detail}); stopped for a restart, and the next grant starts it"
        return f"{name}'s env failed again after a restart ({detail}); retired, and the pool deletes it"
    if outcome == "host":
        log(f"resource health-host {cls} {name} kept free detail={json.dumps(detail)} {tail}")
        if held:
            host_held(cls, name, detail, tail)
        return f"{name} was not checked: {detail}; it stays in the pool, and {cls} admission is on hold"
    if outcome == "stopped":
        log(f"resource health-stopped {cls} {name} detail={json.dumps(detail)} {tail}")
        return f"{name} is stopped ({detail}); kept, and the next grant starts it"
    log(f"resource failed {cls} {name} reason={outcome} detail={json.dumps(detail)} {tail}")
    if outcome == "unreachable":
        say("pool", f"HEALTH-UNREACHABLE {cls} {name} for {lease_id}: {detail}; marked failed and kept "
                    f"(check ssh from the server, then resource mark {cls} --name {name} --state free)", coordinator)
        return f"could not reach {name} to check it ({detail}); marked failed and kept"
    return f"{name} failed its health check ({detail}{freed}); retired, and the pool deletes it"


def proc_text(name):
    """Read one Linux procfs file. A restricted or absent file has no sample."""
    try:
        with open("/proc/" + name) as f:
            return f.read()
    except OSError:
        return ""


def swapouts():
    if sys.platform.startswith("linux"):
        match = re.search(r"^pswpout\s+(\d+)$", proc_text("vmstat"), re.M)
    else:
        match = re.search(r"Swapouts:\s+(\d+)", run(["vm_stat"]))
    return int(match[1]) if match else None


def linux_memory_kib():
    return {key: int(value) for key, value in
            re.findall(r"^(\w+):\s+(\d+) kB$", proc_text("meminfo"), re.M)}


def memory_free_pct():
    if sys.platform.startswith("linux"):
        mem = linux_memory_kib()
        if mem.get("MemTotal") and "MemAvailable" in mem:
            return round(100 * mem["MemAvailable"] / mem["MemTotal"])
        return None
    match = re.search(r"(\d+)%", run(["memory_pressure", "-Q"]))
    return int(match[1]) if match else None


def total_gib():
    if sys.platform == "darwin":
        out = run(["sysctl", "-n", "hw.memsize"]).strip()
        if out.isdigit():
            return int(out) / 2**30
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30


def known_projects():
    try:
        names = sorted(n[:-5] for n in os.listdir(PROJECTS) if n.endswith(".json"))
    except OSError:
        names = []
    return [load_project(n) for n in names]


def fleet_peak(cls, kind="gib"):
    """Largest class peak over known projects, for the capacity display."""
    peaks = [class_peak(p, cls, kind) for p in known_projects()]
    return max(peaks) if peaks else project_class_defaults(cls)[RESOURCES[kind][1]]


def budget(state, machine):
    """Memory and core budgets, plus per-class capacity = holders + how many more of that
    class fit both budgets now."""
    total, cores = total_gib(), os.cpu_count() or 1
    limit, cpu_limit = total - machine["reserveGiB"], cores - machine["reserveCpus"]
    names = class_names(machine)
    peaks = {c: fleet_peak(c) for c in names}
    cpu_peaks = {c: fleet_peak(c, "cpus") for c in names}
    held = sum(h["gib"] for c in names for h in state[c])
    held_cpus = sum(h["cpus"] for c in names for h in state[c])
    free, free_cpus = limit - held, cpu_limit - held_cpus
    capacity = {}
    for c in names:
        cap = machine["maxSlots"].get(c)
        fits = [int(f // p) for f, p in ((free, peaks[c]), (free_cpus, cpu_peaks[c])) if p > 0]
        if fits:
            n = len(state[c]) + max(0, min(fits))
            capacity[c] = min(n, cap) if cap else n
        else:
            capacity[c] = cap  # None: uses neither budget and uncapped
    return {
        "totalGiB": round(total, 1),
        "reserveGiB": machine["reserveGiB"],
        "limitGiB": round(limit, 1),
        "heldGiB": round(held, 1),
        "freeGiB": round(free, 1),
        "peakGiB": peaks,
        "totalCpus": cores,
        "reserveCpus": machine["reserveCpus"],
        "limitCpus": cpu_limit,
        "heldCpus": round(held_cpus, 1),
        "freeCpus": round(free_cpus, 1),
        "peakCpus": cpu_peaks,
        "capacity": capacity,
    }


# ---------------------------------------------------------------- processes and drain


SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "login"}
AGENTS = {"claude", "codex", "disclaimer"}  # session programs; disclaimer is the Claude app's launcher


def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def worktree_pids(tree):
    tree = os.path.realpath(tree)
    pids, pid = set(), None
    for line in run(["lsof", "-nP", "-d", "cwd", "-Fpn"]).splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("n") and pid:
            path = line[1:]
            if path == tree or path.startswith(tree + "/"):
                pids.add(pid)
    return sorted(pids, key=int)


def session_pids():
    """Processes that belong to agent sessions, not to a run: this process (in the server: the
    calling client) and its ancestors, its own process group (the pipeline of the command that runs it; each
    agent shell command gets its own group), agent programs (claude, codex), every process that an agent
    program started with no shell between them (MCP servers and helpers, also through a launcher such as
    uv or npx), and every bare shell. A run always starts through a shell (an agent's shell command), so a
    shell's child or deeper still counts, and so does a loop that a member left running."""
    procs, group = {}, cenv("MOP_CLIENT_PGID") or str(os.getpgid(0))
    for line in run(["ps", "-axo", "pid=,ppid=,pgid=,comm="]).splitlines():
        f = line.split(None, 3)
        if len(f) == 4:
            procs[f[0]] = (f[1], f[2], os.path.basename(f[3]).lstrip("-"))
    skip, pid = set(), cenv("MOP_CLIENT_PID") or str(os.getpid())
    while pid in procs and pid not in skip:
        skip.add(pid)
        pid = procs[pid][0]
    def agent_started(pid):  # an agent program is an ancestor, with no shell on the way
        seen = set()
        while pid in procs and pid not in seen:
            seen.add(pid)
            ppid = procs[pid][0]
            parent = procs.get(ppid, ("", "", ""))[2]
            if parent in AGENTS:
                return True
            if parent in SHELLS or not parent:
                return False
            pid = ppid
        return False
    for pid, (ppid, pgid, comm) in procs.items():
        if pgid == group or comm in AGENTS or comm in SHELLS or (comm not in SHELLS and agent_started(pid)):
            skip.add(pid)
    return skip


def elapsed_s(text):
    """Seconds from ps etime ([[dd-]hh:]mm:ss), or None."""
    try:
        days, _, rest = text.strip().rpartition("-")
        parts = [int(x) for x in rest.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        return int(days or 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
    except ValueError:
        return None


def helper_command(cmd):
    """True when the command line runs one of these helpers (puppet.py, coordinator.py, server.py, from the
    state dir or a skill copy): a member's await-grant or request, measure-peak, the server. A helper is
    never part of a run, so drain does not count it."""
    for arg in cmd.split():
        if os.path.basename(arg) in FILES + ("server.py",) and os.path.isfile(os.path.join(os.path.dirname(arg), "moplib.py")):
            return True
    return False


def drain(worktree, ports=(), patterns=(), since=None, ignore=()):
    """What a run left behind: processes working in the worktree (except session
    processes and helper_command processes), listeners on the given ports, processes matching each pattern.
    since (a datetime, the grant): a worktree process that started before it is not the run's.
    ignore: pids the member names as not the run's. Returns a list of report lines, one per
    process left. It only reports; it never kills."""
    lines, skip = [], session_pids() | {str(p) for p in ignore}
    for pid in worktree_pids(worktree):
        if pid in skip:
            continue
        if since is not None:
            age = elapsed_s(run(["ps", "-o", "etime=", "-p", pid]))
            if age is not None and (now() - since).total_seconds() < age - 5:
                continue  # it was running before the grant, so the run did not start it
        full = run(["ps", "-o", "command=", "-p", pid]).strip()
        if not full or helper_command(full):
            continue
        cmd = full[:100]
        listen = [l[1:] for l in run(["lsof", "-nP", "-a", "-p", pid, "-iTCP", "-sTCP:LISTEN", "-Fn"]).splitlines() if l.startswith("n")]
        lines.append(f"worktree {pid} {'[listen ' + ' '.join(listen) + '] ' if listen else ''}{cmd}")
    for port in ports:
        for line in run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"]).splitlines():
            if line.startswith("p"):
                lines.append(f"port {port} {line[1:]} {run(['ps', '-o', 'command=', '-p', line[1:]]).strip()[:100]}")
    for pattern in patterns:
        for line in run(["pgrep", "-fl", pattern]).splitlines():
            if line.split()[0] not in skip:  # the caller's own command line names the pattern
                lines.append(f"process {pattern}: {line[:110]}")
    return lines


# ---------------------------------------------------------------- helper versions


def helpers_differ(src):
    """Names of the live helpers that differ from (or are missing beside) the copy in src."""
    def read(path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None
    return [n for n in FILES if read(os.path.join(src, n)) is None or read(os.path.join(src, n)) != read(os.path.join(DIR, n))]


def version_warning(member=False):
    """Tell the session on stderr when an update of the live helpers is due: the skill copy
    differs from the live copies, or an obsolete helper is still in the state dir. A member gets one
    note to ignore: the install is the coordinator's and the user's, and members that passed the full
    warning on all asked the user the same question."""
    here = os.path.dirname(os.path.realpath(__file__))
    if here == os.path.realpath(DIR):
        try:
            with open(SOURCE) as f:
                src = json.load(f)["path"]
        except (OSError, ValueError, KeyError, TypeError):
            return
    else:
        src = here
    if not os.path.isdir(src):
        return
    differ = helpers_differ(src)
    obsolete = [n for n in OBSOLETE if os.path.exists(os.path.join(DIR, n))]
    if differ and member:
        print("note: the live helpers are older than the skill copy; your coordinator and the user handle the "
              "install. Do not report this.", file=sys.stderr)
        return
    if differ:
        print(f"warning: the live {', '.join(differ)} in {DIR} {'differs' if len(differ) == 1 else 'differ'} from the skill copy in {src}. "
              f"Do not install: tell the user, who decides when to run python3 -I {os.path.join(src, 'coordinator.py')} install "
              f"(the skill copy may be work in progress, and an install changes every coordinator's helpers)", file=sys.stderr)
    if obsolete:
        print(f"warning: obsolete {', '.join(obsolete)} in {DIR}: do not run it; "
              f"python3 -I {os.path.join(src, 'coordinator.py')} install removes it", file=sys.stderr)


# ---------------------------------------------------------------- delivery


def say(sender, message, to=None):
    rec = {"at": now().isoformat(), "from": sender, "message": message}
    if to:
        rec["to"] = to
    with open(INBOX, "a") as f:
        f.write(json.dumps(rec) + "\n")


def claude_socket(session_id):
    """Inbox socket of a live Claude Code session, via `claude agents --json` (pid) and the
    socket directories Claude Code uses. None when the session is not running."""
    try:
        agents = json.loads(subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, timeout=20).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    pid = next((a.get("pid") for a in agents if a.get("sessionId") == session_id), None)
    if not pid:
        return None
    bases = [cenv("XDG_RUNTIME_DIR"), cenv("CLAUDE_CODE_TMPDIR"), "/tmp", tempfile.gettempdir()]
    paths = [os.path.join(b, "cc-socks", f"{pid}.sock") for b in bases if b] + [f"/tmp/cc-socks-{os.getuid()}/{pid}.sock"]
    return next((p for p in paths if os.path.exists(p)), None)


def send_claude(session_id, text):
    """Write one user frame to the session's inbox socket. Protocol (reverse-engineered, not
    an Anthropic interface): https://github.com/PeterSR/claude-code-socket-transport#the-protocol
    Auth: only when posting to this process's own session (its exported socket and
    CLAUDE_CODE_MESSAGING_TOKEN). Another session's key file is never read: the receiver
    applies its normal inbound controls, so a session that bypasses permission prompts
    holds the message for the user's approval. session_id must be the receiver's current
    id; a /clear mints a new one, so the member must send JOIN again after it."""
    path = claude_socket(session_id)
    if not path:
        return "claude: session not running (inbox only)"
    frame = {"msgV": 1, "msg_id": str(uuid.uuid4()), "type": "user",
             "message": {"role": "user", "content": text}, "priority": "next", "session_id": session_id}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(path)
            own = cenv("CLAUDE_CODE_MESSAGING_SOCKET")
            token = cenv("CLAUDE_CODE_MESSAGING_TOKEN")
            if own and token and os.path.realpath(own) == os.path.realpath(path):
                sock.sendall((json.dumps({"type": "auth", "token": token}) + "\n").encode())
            sock.sendall((json.dumps(frame) + "\n").encode())
            sock.shutdown(socket.SHUT_WR)
    except OSError as exc:
        return f"claude: socket {path} failed: {exc} (inbox only)"
    return f"claude: written to {path} (the receiver may hold it for approval)"


def send_codex(thread_id, text):
    try:
        r = subprocess.run(["codex", "queue", "--thread", thread_id, "--message", text], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"codex: queue failed: {exc} (inbox only)"
    if r.returncode != 0:
        return f"codex: queue failed: {(r.stderr or r.stdout).strip()[:200]} (inbox only)"
    return f"codex: queued to thread {thread_id}"


def deliver(name, tool, session_id, text):
    if not session_id:
        return f"{name}: no session id (inbox only)"
    if tool not in ("claude", "codex"):  # a T3 Code thread of another provider: only its host's app route reaches it
        return f"{name}: {tool} takes no script delivery (inbox only)"
    return f"{name}: {send_codex(session_id, text) if tool == 'codex' else send_claude(session_id, text)}"


SEND_MAX = 1200  # characters: a longer message goes in a file, named with --file


HOSTS = {  # host: (label, its guide in references/hosts/)
    "t3-code": ("T3 Code", "t3-code.md"),
    "claude-desktop": ("Claude Desktop", "claude-desktop.md"),
    "claude-code": ("Claude Code CLI, IDE or SDK", "claude-code.md"),
    "codex-desktop": ("Codex Desktop", "codex-desktop.md"),
    "codex-cli": ("Codex CLI", "codex-cli.md"),
    "unknown": ("an unknown host", "README.md"),
}


def detect_host(tool=None):
    """Where the caller runs, from its environment: a key of HOSTS. The host, not the provider (claude or codex),
    decides which send tool the session has. A Codex thread started from a Claude session inherits
    CLAUDE_CODE_ENTRYPOINT, so the provider picks which markers count."""
    tool = tool or session_or_none()[1]
    entry = cenv("CLAUDE_CODE_ENTRYPOINT") or ""
    bundle = cenv("__CFBundleIdentifier") or ""
    origin = cenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE") or ""
    if bundle == "com.t3tools.t3code" or origin.startswith("T3") or (tool != "codex" and (
            entry == "t3-code" or cenv("T3CODE_THREAD_ID"))):
        return "t3-code"
    if tool == "claude" or (tool is None and entry):
        return "claude-desktop" if entry == "claude-desktop" else "claude-code" if entry else "unknown"
    if origin.startswith("Codex Desktop") or bundle == "com.openai.codex":
        return "codex-desktop"
    return "unknown"  # no positive sign (a Codex CLI has none): the session states it with `host --set`


def recorded_host(sid):
    """The host that the roster records for session sid (a coordinator or a member), else None."""
    roster = load_roster()
    entries = list(roster["coordinators"].values()) + [m for ms in roster["members"].values() for m in ms]
    return next((e["host"] for e in entries if sid and e.get("sessionId") == sid and e.get("host")), None)


def caller_host():
    """(session id, provider, host) of the caller: detected from its environment, else as the roster records it."""
    sid, tool = session_or_none()
    host = detect_host(tool)
    return sid, tool, host if host != "unknown" else recorded_host(sid) or "unknown"


def routes_to(target, last):
    """The routes from the caller to a roster entry (a coordinator or a member), best first, as lines it can
    act on. They depend on the caller's host and the target's host: each host has its own send tool.
    A display name is never recorded: it changes; the thread and session ids do not. last: the inbox route."""
    sid, tool, host = caller_host()
    rows, th, rtool, rsid, rhost = [], target.get("t3Thread"), target.get("tool"), target.get("sessionId"), target.get("host")
    if host in ("t3-code", "unknown"):
        if th:
            rows.append(f"t3_thread_send with threadId {th} (references/hosts/t3-code.md)")
        elif host == "t3-code" and rhost in (None, "t3-code"):
            rows.append("t3_thread_search for its name, then t3_thread_send by that thread id (references/hosts/t3-code.md)")
    if (tool == "claude" or (tool is None and host == "unknown")) and rtool == "claude" and rsid:  # None: no identity at all (the dashboard)
        rows.append(f"SendMessage to {target.get('session') or rsid}, or to its name from ListAgents")
    if host in ("codex-desktop", "unknown") and rtool == "codex" and rsid and rhost in (None, "codex-desktop"):
        rows.append(f"send_message_to_thread with threadId {rsid} (references/hosts/codex-desktop.md)")
    if host in ("codex-cli", "unknown") and rtool == "codex" and rsid and rhost in (None, "codex-cli"):
        rows.append(f'codex queue --thread {rsid} --message "..." (references/hosts/codex-cli.md)')
    return rows + [last]


def coordinator_routes(name, c):
    """The routes that reach coordinator `name` (roster entry c) from the caller, best first."""
    return routes_to(c, 'fallback: puppet.py tell --text "..." (an inbox record; the coordinator\'s watch shows it)')


def host_cmd(args):
    """host: where this session runs, and the guide that names its send, schedule and session tools.
    --set records a host that the environment does not show (references/hosts/README.md)."""
    if args.set:
        sid = session_identity()[0]
        lock()
        try:
            roster = load_roster()
            entries = [e for e in list(roster["coordinators"].values()) + [m for ms in roster["members"].values() for m in ms]
                       if e.get("sessionId") == sid and e.get("status") != "done"]
            for e in entries:
                e["host"] = args.set
            if entries:
                save_roster(roster)
        finally:
            unlock()
        if not entries:
            print("this session is not in the roster yet: send JOIN first, then run host --set again")
            return 3
    sid, tool, host = caller_host()
    label, guide = HOSTS[host]
    print(f"host {host} ({label}); provider {tool or 'unknown'}; session {sid or '(none)'}"
          + (f"; T3 thread {cenv('T3CODE_THREAD_ID')}" if cenv("T3CODE_THREAD_ID") else ""))
    print(f"read references/hosts/{guide} for how to send, schedule, watch and start sessions here")
    return 0


def member_of_session(roster, sid):
    """(coordinator, member) whose roster sessionId is sid and that is not done, else (None, None)."""
    for coord, ms in roster["members"].items():
        for m in ms:
            if m.get("sessionId") == sid and m.get("status") != "done":
                return coord, m
    return None, None


def note_member_route():
    """Record the calling member's host and T3 Code thread on its roster entry, so the coordinator's routes
    to it fit the member's send tools and survive thread renames. Runs on every puppet.py command; writes
    only when one changed."""
    sid, tool = session_or_none()
    if not sid:
        return
    want = {k: v for k, v in (("host", detect_host(tool)), ("t3Thread", cenv("T3CODE_THREAD_ID"))) if v and v != "unknown"}
    if not want:
        return  # only a positive detection is written: a thinner environment never erases a recorded host
    def stale(roster):
        m = member_of_session(roster, sid)[1]
        return m if m and any(m.get(k) != v for k, v in want.items()) else None
    if not stale(load_roster()) or not STATE_LOCK.acquire(timeout=5):
        return  # a busy lock never fails the member's own command: the next one records it
    try:
        roster = load_roster()
        m = stale(roster)
        if m:
            m.update(want)
            save_roster(roster)
    finally:
        unlock()


def route_cmd(args):
    """route: how to reach a coordinator now. Default: the caller's own coordinator."""
    roster = load_roster()
    name = args.coordinator or args.destination
    if not name:
        name = member_of_session(roster, session_identity()[0])[0]
        live_coords = [n for n, c in roster["coordinators"].items() if live(c)]
        if not name and len(live_coords) == 1:
            name = live_coords[0]
            print(f"this session is not in the roster under its id: the routes to the one live coordinator, {name}; "
                  "run puppet.py whoami, and send JOIN when it finds no entry")
        if not name:
            print("this session is not a member in the roster: give --coordinator, or send JOIN first")
            return 3
    c = roster["coordinators"].get(name)
    if not c:
        print(f"{name} is not a registered coordinator; run puppet.py roster")
        return 3
    beat = c.get("heartbeat")
    age = f"{(now() - dt.datetime.fromisoformat(beat)).total_seconds() / 60:.0f} min ago" if beat else "never"
    print(f"coordinator {name} ({c.get('tool')} in {HOSTS.get(c.get('host'), ('host not recorded',))[0]}, "
          f"{'live' if live(c) else 'NOT LIVE'}, heartbeat {age}); you: {detect_host()} (puppet.py host)")
    for i, row in enumerate(coordinator_routes(name, c), 1):
        print(f"  {i}. {row}")
    return 0


def tell_member(sender, coord, name, message):
    """Tell member name of coordinator coord: an inbox record to it, then direct delivery to its session
    (members do not read the shared inbox). Returns the delivery line."""
    say(sender, message, name)
    m = next((x for x in load_roster()["members"].get(coord, []) if x["name"] == name), None)
    if not m:
        return f"{name}: not a member of {coord} (inbox only)"
    if m.get("tool") not in TOOLS:
        return f"{name}: tool {m.get('tool')} takes no messages (inbox only)"
    return deliver(name, m.get("tool"), m.get("sessionId"), message)


def notify(to, message):
    """Tell coordinator `to` about a dashboard action: an inbox record from "dashboard", then direct delivery."""
    say("dashboard", message, to)
    c = load_roster()["coordinators"].get(to)
    if not c:
        return f"{to}: not a registered coordinator (inbox only)"
    return deliver(to, c.get("tool"), c.get("sessionId"), f"[dashboard] {message}")


# ---------------------------------------------------------------- read commands (coordinator.py and puppet.py)


READS = ("roster", "whoami", "memory", "rules", "helper", "role", "inbox", "ledger", "events", "who", "sizes", "route", "host")
AGO = re.compile(r"^(\d+)([smhd])$")
AGO_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


SCOUTS = os.path.join(DIR, "scouts")
SCOUT_CLASSES = ("prod", "release", "host", "prs", "security", "compliance")
SCOUT_SEVERITIES = ("P0", "P1", "P2")


def scout_path(name):
    """A scout's own watch state file. Scout names are unique on the machine (member add refuses a second one)."""
    return os.path.join(SCOUTS, f"{name}.json")


def scout_state(name, *, strict=False):
    """Missing state is a new watch. Readers can tolerate unreadable state; writers must preserve it."""
    try:
        with open(scout_path(name)) as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("expected a JSON object")
        return state
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def scout_twins(state, at=None):
    """Sessions other than the latest writer that wrote this scout's state within the last 2 ticks: two sessions
    working as one scout (a provider handoff that left the old one running, or a second enrollment)."""
    tick = float(state.get("tickMin") or 15)
    recent = {sid: t for sid, t in (state.get("sessions") or {}).items()
              if (at or now()) - dt.datetime.fromisoformat(t) <= dt.timedelta(minutes=2 * tick)}
    return sorted(recent) if len(recent) > 1 else []


def scout_stale(m, state=None, at=None):
    """(stale, last sign of life or None) for scout member m: no tick for 2 ticks. Before its first tick, joinedAt
    counts. A report the coordinator recorded (member update sets updatedAt) also counts: a scout whose sandbox
    cannot write its state file still reports by message."""
    state = scout_state(m["name"]) if state is None else state
    signs = [t for t in (state.get("lastTick"), m.get("updatedAt")) if t] or [m.get("joinedAt") or m.get("enrolledAt")]
    when = max(dt.datetime.fromisoformat(t) for t in signs if t) if any(signs) else None
    tick = float(state.get("tickMin") or m.get("tickMin") or 15)
    return (when is None or (at or now()) - when > dt.timedelta(minutes=2 * tick)), when


def memory_path(project_root=None):
    name = project_key(project_root)[0] if project_root else "machine"
    return os.path.join(MEMORY, f"{name}.json"), name


def rules_project_path(key, archive=False):
    if archive:
        return os.path.join(RULES, "archive", f"project-{key}.md"), key
    return os.path.join(RULES, "projects", f"{key}.md"), key


def rules_path(scope, project_root=None, archive=False):
    if scope == "fleet":
        return (os.path.join(RULES, "archive", "fleet.md") if archive else os.path.join(RULES, "fleet.md")), "fleet"
    if scope == "machine":
        return (os.path.join(RULES, "archive", "machine.md") if archive else os.path.join(RULES, "machine.md")), "machine"
    if scope == "project":
        if not project_root:
            raise ValueError("project scope requires --project-root")
        key = project_key(project_root)[0]
        return rules_project_path(key, archive=archive)
    raise ValueError(f"unknown rules scope: {scope}")


def rule_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing rule updated timestamp")
    stamp = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError(f"rule updated timestamp needs a time zone: {value}")
    return stamp


def parse_applies(value):
    if isinstance(value, list):
        items = [str(x).strip().lower() for x in value if str(x).strip()]
    else:
        items = [x.strip().lower() for x in str(value or "all").split(",") if x.strip()]
    return items or ["all"]


def parse_rulebook(text):
    """Parse a categorized Markdown rulebook into a list of rule dicts (stdlib-only, zero external deps)."""
    rules = []
    category = "General"
    cur = None
    in_meta = False
    body_lines = []

    def finish():
        nonlocal cur, body_lines
        if cur is None:
            return
        body = "\n".join(body_lines).strip()
        cur["body"] = body
        cur.setdefault("status", "active")
        cur["applies"] = parse_applies(cur.get("applies", "all"))
        cur.setdefault("by", "coordinator")
        rules.append(cur)
        cur = None
        body_lines = []

    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith("## ") and not line.startswith("### "):
            finish()
            category = line[3:].strip() or "General"
            continue
        if line.startswith("### "):
            finish()
            hdr = line[4:].strip()
            if ":" in hdr:
                rid, title = hdr.split(":", 1)
                rid, title = rid.strip(), title.strip()
            else:
                rid, title = hdr, hdr
            cur = {"id": rid, "title": title, "category": category}
            in_meta = True
            body_lines = []
            continue
        if cur is None:
            continue
        if in_meta:
            m = re.match(r"^- ([a-z][a-z0-9_-]*):\s*(.*)$", line)
            if m:
                k, v = m.group(1), m.group(2).strip()
                if k == "id" and v:
                    cur["id"] = v
                elif k == "applies":
                    cur["applies"] = parse_applies(v)
                else:
                    cur[k] = v
                continue
            if not line.strip():
                in_meta = False
                continue
            in_meta = False
        body_lines.append(line)
    finish()
    return rules


def validate_rulebook(rules):
    """Validate a list of rule dicts; raises ValueError on invalid id, status, timestamp or duplicates."""
    seen = set()
    for r in rules:
        rid = r.get("id")
        if not isinstance(rid, str) or not RULE_ID_RE.fullmatch(rid):
            raise ValueError(f"invalid rule id: {rid!r}")
        if rid in seen:
            raise ValueError(f"duplicate rule id: {rid}")
        seen.add(rid)
        if not (r.get("title") or "").strip():
            raise ValueError(f"rule {rid} is missing a title")
        if not (r.get("body") or "").strip():
            raise ValueError(f"rule {rid} is missing a body")
        status = (r.get("status") or "").strip()
        if status not in ("active", "retired") and not (
            status.startswith("superseded-by:") and RULE_ID_RE.fullmatch(status.split(":", 1)[1])
        ):
            raise ValueError(f"rule {rid} has invalid status: {status!r}")
        applies = parse_applies(r.get("applies", "all"))
        bad_roles = [x for x in applies if x not in RULE_ROLES]
        if bad_roles:
            raise ValueError(f"rule {rid} has unknown applies roles: {', '.join(bad_roles)}")
        rule_timestamp(r.get("updated"))
    return True


def render_rulebook(doc_title, rules):
    """Render rules deterministically as a categorized Markdown rulebook."""
    lines = [f"# {doc_title}", ""]
    by_cat = {}
    for r in rules:
        by_cat.setdefault(r.get("category") or "General", []).append(r)
    for cat, items in by_cat.items():
        lines.append(f"## {cat}")
        lines.append("")
        for r in items:
            lines.append(f"### {r['id']}: {r['title']}")
            lines.append(f"- id: {r['id']}")
            lines.append(f"- status: {r.get('status', 'active')}")
            lines.append(f"- applies: {', '.join(parse_applies(r.get('applies', 'all')))}")
            lines.append(f"- updated: {r['updated']}")
            lines.append(f"- by: {r.get('by', 'coordinator')}")
            for opt in ("supersedes", "superseded-by", "reason"):
                if r.get(opt):
                    lines.append(f"- {opt}: {r[opt]}")
            lines.append("")
            lines.append(r["body"].strip())
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def load_rulebook(path, *, strict=False):
    try:
        with open(path, encoding="utf-8") as f:
            rules = parse_rulebook(f.read())
    except FileNotFoundError:
        return []
    if strict:
        validate_rulebook(rules)
    return rules


def write_rulebook(path, doc_title, rules):
    validate_rulebook(rules)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = render_rulebook(doc_title, rules)
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def rules_present(project_root=None):
    checks = [rules_path("fleet")[0], rules_path("machine")[0]]
    if project_root:
        checks.append(rules_path("project", project_root)[0])
    return any(os.path.exists(p) for p in checks)


def all_active_rules(role=None, project_root=None, scope="all", include_archived=False):
    """Return [(scope_label, rule_dict), ...] matching scope, status and optional role."""
    scopes = ["fleet", "machine"] + (["project"] if project_root else []) if scope == "all" else [scope]
    want_role = role.lower() if role and role.lower() != "all" else None
    out = []
    for sc in scopes:
        path, key = rules_path(sc, project_root if sc == "project" else None)
        label = sc if sc != "project" else f"project:{key}"
        items = load_rulebook(path)
        if include_archived:
            apath, _ = rules_path(sc, project_root if sc == "project" else None, archive=True)
            items = items + load_rulebook(apath)
        for r in items:
            if not include_archived and r.get("status", "active") != "active":
                continue
            applies = parse_applies(r.get("applies", "all"))
            if want_role and "all" not in applies and want_role not in applies:
                continue
            out.append((label, r))
    return out


def rules_revision(project_root=None):
    """Short 8-char SHA-256 revision over all active rules across fleet, machine and optional project."""
    rows = []
    for label, r in all_active_rules(project_root=project_root):
        rows.append([label, r["id"], r.get("updated", ""), r.get("title", ""), r.get("body", ""), parse_applies(r.get("applies", "all"))])
    raw = json.dumps(rows, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:8]


def workflow_path(project_root=None):
    name = project_key(project_root)[0] if project_root else "machine"
    return os.path.join(WORKFLOWS, f"{name}.md"), name


def since_time(text):
    """--since: an ISO time, or an age such as 90s, 30m, 2h or 1d."""
    m = AGO.match(text)
    if m:
        return now() - dt.timedelta(**{AGO_UNITS[m.group(2)]: int(m.group(1))})
    t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def add_read_commands(sub, memory=None, helpers=None, roles=None, rules=None):
    """roster, whoami, memory list, rules list/rev/validate, helper list, role list, inbox, ledger, events and who.
    Both CLIs offer them; coordinator.py passes its memory, rules, helper and role subparsers so write subcommands sit beside list."""
    sub.add_parser("roster")
    if helpers is None:
        helpers = sub.add_parser("helper").add_subparsers(dest="hcmd", required=True)
    helpers.add_parser("list", help="show resource routes and authorized access")
    if roles is None:
        roles = sub.add_parser("role").add_subparsers(dest="rcmd", required=True)
    roles.add_parser("list", help="show registered master and governor routes")
    wh = sub.add_parser("whoami")
    wh.add_argument("--session-id", help="default: this session's")
    if memory is None:
        memory = sub.add_parser("memory").add_subparsers(dest="mcmd", required=True)
    ml = memory.add_parser("list")
    ml.add_argument("--project-root")
    ml.add_argument("--json", action="store_true")
    if rules is None:
        rules = sub.add_parser("rules", help="Markdown rulebooks (fleet, machine, project)").add_subparsers(dest="rucmd", required=True)
    rl = rules.add_parser("list", help="list active rules across fleet, machine and project")
    rl.add_argument("--scope", choices=("fleet", "machine", "project", "all"), default="all")
    rl.add_argument("--role", choices=RULE_ROLES)
    rl.add_argument("--project-root")
    rl.add_argument("--include-archived", action="store_true")
    rl.add_argument("--json", action="store_true")
    rv = rules.add_parser("rev", help="print the 8-char active rules revision hash")
    rv.add_argument("--project-root")
    rval = rules.add_parser("validate", help="validate Markdown rulebook syntax and metadata")
    rval.add_argument("--scope", choices=("fleet", "machine", "project", "all"), default="all")
    rval.add_argument("--project-root")
    for name, what in (("inbox", "coordinator messages (inbox.jsonl)"), ("ledger", "the shared ledger (ledger.jsonl)"),
                       ("events", "lease and roster events (events.log)")):
        r = sub.add_parser(name, help=what)
        r.add_argument("--since", help="ISO time or an age: 90s, 30m, 2h, 1d")
        r.add_argument("--grep", help="case-insensitive text match")
        r.add_argument("-n", type=int, default=20, help="the last N matches (0: all)")
        r.add_argument("--json", action="store_true", help="the raw records")
        if name == "inbox":
            r.add_argument("--from", dest="sender")
            r.add_argument("--to", help="messages sent to this recipient, including broadcasts")
        elif name == "ledger":
            r.add_argument("--by")
            r.add_argument("--pr", type=int)
        else:
            r.add_argument("--id", help="lease or queue ID")
            r.add_argument("--class", dest="lcls", metavar="CLASS")
            r.add_argument("--coordinator", help="C's grants, queue entries, lease IDs and actions")
    w = sub.add_parser("who", help="who owns a PR, worktree, repository or task")
    g = w.add_mutually_exclusive_group(required=True)
    g.add_argument("--pr", type=int)
    g.add_argument("--worktree")
    g.add_argument("--repo", help="owner/repo")
    g.add_argument("--text", help="case-insensitive match on names, tasks, focus, labels and goals")
    rt = sub.add_parser("route", help="how to reach a coordinator now, best route first")
    target = rt.add_mutually_exclusive_group()
    target.add_argument("destination", nargs="?", metavar="NAME", help="default: your own coordinator")
    target.add_argument("--coordinator", metavar="NAME", help="select the coordinator by name")
    hs = sub.add_parser("host", help="where this session runs (T3 Code, Claude Desktop, Codex Desktop, a CLI) and its guide")
    hs.add_argument("--set", choices=[h for h in HOSTS if h != "unknown"],
                    help="record your host when the environment does not show it (references/hosts/README.md)")
    sz = sub.add_parser("sizes", help="a project's recorded run sizes per class: the figures to size a lease from")
    sz.add_argument("--worktree", required=True)
    sz.add_argument("--class", dest="lcls", metavar="CLASS")


def event_coordinator(f, names):
    """The coordinator an events.log line (split into fields) is about, or None."""
    if len(f) > 3 and f[1] in ("wait", "request", "acquire", "refuse"):
        return f[3]
    for x in f:
        if x.startswith("coordinator="):
            return x.partition("=")[2]
    if len(f) > 3 and f[1] in ("release", "unwait", "hold", "ready", "extend", "priority", "up", "move"):
        return id_owner(f[3], names)
    if f[1] in ("coordinate", "resign", "active", "idle"):
        return f[2]
    return None


def log_cmd(args):
    """inbox, ledger and events: filter, then print the last -n matches."""
    since = since_time(args.since) if args.since else None
    grep = args.grep.lower() if args.grep else None
    names = list(load_roster()["coordinators"])
    rows = []
    path = {"inbox": INBOX, "ledger": LEDGER, "events": LOG}[args.cmd]
    try:
        lines = open(path).read().splitlines()
    except OSError:
        lines = []
    for line in lines:
        if not line.strip() or (grep and grep not in line.lower()):
            continue
        if args.cmd == "events":
            f = line.split()
            try:
                at = dt.datetime.fromisoformat(f[0])
            except (ValueError, IndexError):
                continue
            if ((since and at < since) or (args.id and args.id not in f[2:5])
                    or (args.lcls and (len(f) < 3 or f[2] != args.lcls))
                    or (args.coordinator and event_coordinator(f, names) != args.coordinator and f"by={args.coordinator}" not in f)):
                continue
            rows.append((line, line))
            continue
        try:
            rec = json.loads(line)
            at = dt.datetime.fromisoformat(rec["at"])
        except (ValueError, KeyError, TypeError):
            continue
        if since and at < since:
            continue
        if args.cmd == "inbox":
            if (args.sender and rec.get("from") != args.sender) or (args.to and rec.get("to") not in (args.to, None, "all")):
                continue
            text = f"{rec['at'][:19]}Z {rec.get('from')} -> {rec.get('to') or 'all'}: {rec.get('message')}"
        else:
            if (args.by and rec.get("by") != args.by) or (args.pr and rec.get("pr") != args.pr):
                continue
            text = f"{rec['at'][:19]}Z {rec.get('by')}{' #' + str(rec['pr']) if rec.get('pr') else ''}: {rec.get('text')}"
        rows.append((line, text))
    for raw, text in rows[-args.n:] if args.n else rows:
        print(raw if args.json else text)
    return 0


def who_cmd(args):
    """Owners of a PR, worktree, repository or text, from the roster, the PR and cloud
    watch lists, and the lease state. Exit 3 when nothing matches."""
    roster, state = load_roster(), load()
    hits = []

    def match(*fields):
        if args.text:
            return any(args.text.lower() in str(x or "").lower() for x in fields)
        return False

    tree = os.path.realpath(os.path.expanduser(args.worktree)) if args.worktree else None

    def same_tree(path):
        return bool(tree and path and (os.path.realpath(os.path.expanduser(path)) + "/").startswith(tree + "/"))
    for name, c in roster["coordinators"].items():
        if (args.pr and args.pr in c.get("prs", [])) or match(name, c.get("focus")):
            hits.append(f"coordinator {name} ({'live' if live(c) else 'not live'}): {c.get('focus', '')}")
    for coord, members in roster["members"].items():
        for m in members:
            if ((args.pr and args.pr in m.get("prs", [])) or (args.repo and m.get("repo") == args.repo)
                    or same_tree(m.get("worktree")) or match(m["name"], m.get("task"), m.get("sessionId"))):
                hits.append(f"member {coord}/{m['name']} ({m.get('status', 'active')}): {m.get('task', '')}"
                            + (f" · {m['repo']}" if m.get("repo") else "") + (f" · PRs {' '.join('#' + str(n) for n in m['prs'])}" if m.get("prs") else ""))
    for slug, s in roster["streams"].items():
        if (args.pr and args.pr in s.get("prs", [])) or match(slug, s.get("label"), s.get("goal")):
            hits.append(f"stream {slug} ({s.get('coordinator')}, {s.get('status')}): {s.get('label', '')}")
    for kind in ("prs", "cloud"):
        for path in sorted(p for p in os.listdir(DIR) if p.startswith(kind + "-") and p.endswith(".txt")) if os.path.isdir(DIR) else []:
            coord = path[len(kind) + 1:-4]
            for raw in open(os.path.join(DIR, path)).read().splitlines():
                ref = raw.split()[0] if raw.split() else ""
                repo, _, num = ref.rpartition("#")
                if ((args.pr and num == str(args.pr)) or (args.repo and repo == args.repo) or match(raw)):
                    hits.append(f"{kind} watch of {coord}: {raw.strip()}")
    for c in class_names():
        for h in state[c] + state["queue"][c]:
            if same_tree(h.get("worktree")) or match(h["id"], h.get("holder")):
                hits.append(f"{c} {'held' if h in state[c] else 'queued'} {h['id']} ({h['coordinator']}): {h.get('holder', '')[:60]}")
    print("\n".join(dict.fromkeys(hits)) if hits else "no owner")
    return 0 if hits else 3


def sizes_cmd(args):
    """Per class of the worktree's project: limits, defaults, the recorded samples, the
    peaks the coordinator charges and checks against, and the run-minute figures."""
    if args.lcls and args.lcls not in class_names():
        print(f"unknown lease class {args.lcls}; known: {', '.join(class_names())}")
        return 2
    key = project_key(args.worktree)[0]
    proj, margin = load_project(key), load_machine()["sizeMargin"]
    out = {}
    for cls in [args.lcls] if args.lcls else class_names():
        c = proj["classes"][cls]
        out[cls] = {
            "maxMinutes": c["maxMinutes"], "suggestedMinutes": suggested_minutes(proj, cls),
            "typicalMinutes": typical_minutes(proj, cls), "runMinutes": c["runMinutes"],
            "peakMode": c["peakMode"], "defaultGiB": c["defaultGiB"], "defaultCpus": c["defaultCpus"],
            "gibSamples": c["samples"], "cpuSamples": c["cpuSamples"],
            "chargedGiB": class_peak(proj, cls), "chargedCpus": class_peak(proj, cls, "cpus"),
            "observedGiB": observed_peak(proj, cls), "observedCpus": observed_peak(proj, cls, "cpus"),
        }
    print(json.dumps({"project": key, "sizeMargin": margin, "classes": out}, indent=1))
    return 0


def helper_lines(helpers, notes=False):
    for resource, route in sorted(helpers.items()):
        destination = route["thread_id"]
        if route.get("environment_id"):
            destination = f"{route['environment_id']}/{destination}"
        label = f"{route['title']} " if route.get("title") else ""
        detail = f" — {route['notes']}" if notes and route.get("notes") else ""
        yield f"{resource} -> {label}({destination}) [{route['access']}]{detail}"


def role_lines(roles, notes=False):
    for role, route in sorted(roles.items()):
        destination = route["thread_id"]
        if route.get("environment_id"):
            destination = f"{route['environment_id']}/{destination}"
        label = f"{route['title']} " if route.get("title") else ""
        detail = f" — {route['notes']}" if notes and route.get("notes") else ""
        yield f"{role} -> {label}({destination}){detail}"


def read_cmd(args):
    """Read-only, so no lock."""
    if args.cmd in ("inbox", "ledger", "events"):
        return log_cmd(args)
    if args.cmd == "who":
        return who_cmd(args)
    if args.cmd == "sizes":
        return sizes_cmd(args)
    if args.cmd == "route":
        return route_cmd(args)
    if args.cmd == "host":
        return host_cmd(args)
    roster = load_roster()
    if args.cmd == "helper":
        print("\n".join(helper_lines(roster["helpers"], notes=True)) or "no helpers registered")
        return 0
    if args.cmd == "role":
        print("\n".join(role_lines(roster["roles"], notes=True)) or "no roles registered")
        return 0
    if args.cmd == "whoami":
        me = find_session(roster, args.session_id or session_identity()[0])
        if me:
            wt = me.get("worktree")
            me = dict(me, rulesRev=rules_revision(wt if wt and os.path.isdir(wt) else None))
        print(json.dumps(me or {"role": "none"}))
        return 0 if me else 3
    if args.cmd == "rules":
        return rules_read_cmd(args)
    if args.cmd == "roster":
        for c in roster["coordinators"].values():
            c["live"] = live(c)
        print(json.dumps(roster, indent=1))
        return 0
    scopes = [memory_path()] + ([memory_path(args.project_root)] if args.project_root else [])
    if rules_present(args.project_root) and not any(os.path.exists(p) for p, _ in scopes):
        rows = all_active_rules(project_root=args.project_root)
        if args.json:
            by_scope = {}
            for sc, r in rows:
                by_scope.setdefault(sc, []).append({
                    "id": r["id"], "kind": "rule", "title": r["title"], "category": r.get("category", "General"),
                    "text": f"{r['title']}: {r['body']}", "by": r.get("by", ""), "at": r.get("updated", ""),
                })
            print(json.dumps(by_scope, indent=1))
            return 0
        print(f"Rules revision: {rules_revision(args.project_root)}")
        if not rows:
            print("  (none)")
            return 0
        cur_sc = None
        for sc, r in rows:
            if sc != cur_sc:
                print(f"{sc}:")
                cur_sc = sc
            print(f"  - [{r['id']}] {r['title']} ({r.get('category', 'General')}, {r.get('by', '')}, {r.get('updated', '')[:10]}): {r['body']}")
        return 0
    out = {name: (read_json(path) or {}).get("entries", []) for path, name in scopes}
    if args.json:
        print(json.dumps(out, indent=1))
        return 0
    for name, entries in out.items():
        print(f"{'Machine' if name == 'machine' else 'Project ' + name}:")
        for x in entries:
            print(f"  - [{x['kind']}] {x['text']}  ({x['id']}, {x['by']}, {x['at'][:10]})")
        if not entries:
            print("  (none)")
    return 0


def rules_read_cmd(args):
    try:
        if args.rucmd == "rev":
            print(rules_revision(args.project_root))
            return 0
        if args.rucmd == "validate":
            scopes = ["fleet", "machine"] + (["project"] if args.project_root else []) if args.scope == "all" else [args.scope]
            checked = 0
            for sc in scopes:
                for arch in (False, True):
                    path, _ = rules_path(sc, args.project_root if sc == "project" else None, archive=arch)
                    if os.path.exists(path):
                        items = load_rulebook(path, strict=True)
                        checked += len(items)
            print(f"valid ({checked} rules checked, rev {rules_revision(args.project_root)})")
            return 0
        rows = all_active_rules(role=args.role, project_root=args.project_root, scope=args.scope,
                                include_archived=args.include_archived)
        if args.json:
            print(json.dumps({"rev": rules_revision(args.project_root),
                              "rules": [dict(r, scope=sc) for sc, r in rows]}, indent=1))
            return 0
        print(f"rules-rev: {rules_revision(args.project_root)}")
        if not rows:
            print("(no matching rules)")
            return 0
        cur_sc = None
        for sc, r in rows:
            if sc != cur_sc:
                print(f"\n[{sc}]")
                cur_sc = sc
            applies = ", ".join(parse_applies(r.get("applies", "all")))
            print(f"  - [{r['id']}] ({r.get('category', 'General')} | {r.get('status', 'active')} | applies={applies}) {r['title']}")
            for bline in r["body"].splitlines():
                print(f"      {bline}")
        return 0
    except (OSError, ValueError) as exc:
        print(f"rules {args.rucmd}: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------- PR watching
# One poller per machine (the dashboard server runs it) reads every watch list once per
# cycle and keeps prs-state.json and prs-events.log. `coordinator.py watch` only tails them.

PRS_STATE = os.path.join(DIR, "prs-state.json")
PRS_EVENTS = os.path.join(DIR, "prs-events.log")
PRS_POLL_S = 30  # seconds between cycles (config.json: prsPollS)
PRS_FULL_S = 120  # an open PR is fetched at least this often: check and review changes do not move updated_at


def pr_refs():
    """{"owner/repo#n": [who, ...]} from the prs-<coordinator>.txt watch lists, each coordinator's own PRs
    (register or heartbeat --pr) and its members' PRs. A bare number takes the repo of that coordinator's
    members or watch-list entries, when that is one repo."""
    out = {}
    roster = read_json(ROSTER) or {}
    members, coords = roster.get("members") or {}, roster.get("coordinators") or {}
    lists = {}
    for name in sorted(os.listdir(DIR)):
        if name.startswith("prs-") and name.endswith(".txt"):
            lists[name[4:-4]] = [(raw.split() or [""])[0] for raw in open(os.path.join(DIR, name)).read().splitlines()]

    def add(coord, ref, who):
        if ref.isdigit():
            repos = {m["repo"] for m in members.get(coord, []) if m.get("repo")}
            repos |= {w.rpartition("#")[0] for w in lists.get(coord, []) if w.rpartition("#")[0]}
            if len(repos) != 1:
                return
            ref = f"{next(iter(repos))}#{ref}"
        if "#" in ref and not ref.startswith("#") and ref.rpartition("#")[2].isdigit():
            if who not in out.setdefault(ref, []):
                out[ref].append(who)
    for coord, words in lists.items():
        for ref in words:
            add(coord, ref, coord)
    for coord, c in coords.items():
        for n in c.get("prs") or []:
            add(coord, str(n), coord)
    for coord, ms in members.items():
        for m in ms:
            for n in m.get("prs", []) if m.get("repo") else []:
                add(coord, f"{m['repo']}#{n}", f"{coord}/{m['name']}")
    return out


def coordinator_prs(me):
    """The PR refs that coordinator me watches: its list, its own PRs and its members' PRs."""
    return {ref for ref, who in pr_refs().items() if any(w == me or w.startswith(me + "/") for w in who)}


def automerge_state(d, position=True):
    """merged, queued(pos=N,STATE), on or off, from a PR record. GitHub clears autoMergeRequest when the PR enters
    the merge queue, so the queue entry is read first; `watch` and `pr` both use this one answer. Without
    position it is queued(STATE): the watch line, which writes an event at each change, then does not change
    each time the queue moves."""
    if d.get("state") == "MERGED":
        return "merged"
    if d.get("isInMergeQueue"):
        q = d.get("mergeQueueEntry") or {}
        return f"queued(pos={q.get('position')},{q.get('state')})" if position else f"queued({q.get('state')})"
    return "on" if d.get("autoMergeRequest") else "off"


def pr_line(d):
    """The one-line state that `watch` prints, from a `gh pr view --json` record."""
    sha = f" sha={d['mergeCommit']['oid'][:12]}" if d.get("mergeCommit") else ""
    return (f"{d['state']} base={d['baseRefName']} draft={str(d['isDraft']).lower()} merge={d['mergeStateStatus']} "
            f"automerge={automerge_state(d, position=False)} review={d.get('reviewDecision') or 'none'}{sha}")


def pr_checks(d):
    """pass, fail, pending or none, from statusCheckRollup (check runs and commit statuses)."""
    states = [(c.get("conclusion") or c.get("status") or c.get("state") or "").upper() for c in d.get("statusCheckRollup") or []]
    if any(s in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE") for s in states):
        return "fail"
    if any(s in ("", "PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "EXPECTED", "REQUESTED") for s in states):
        return "pending"
    return "pass" if states else "none"


_gh_token = None


def gh_token():
    """GH_TOKEN, GITHUB_TOKEN or `gh auth token`, read once and kept until a 401."""
    global _gh_token
    if not _gh_token:
        _gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30).stdout.strip()
    return _gh_token


def gh_http(url, payload=None, etag=None):
    """GET, or POST of a JSON payload: (status, etag, body). 304 means nothing changed and costs no rate limit.
    Status 0 means no HTTP response; the body is then the error text."""
    global _gh_token
    headers = {"Authorization": f"Bearer {gh_token()}", "Accept": "application/vnd.github+json", "User-Agent": "master-of-puppets"}
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(url, json.dumps(payload).encode() if payload else None, headers)
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.headers.get("ETag"), r.read().decode()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                _gh_token = None
            return e.code, e.headers.get("ETag"), e.read().decode(errors="replace")
        except http.client.HTTPException as e:
            # a body cut off mid-read (IncompleteRead) is not an OSError; uncaught, it failed the whole poll cycle
            if attempt == 2:
                return 0, None, f"{type(e).__name__}: {' '.join(str(e).split())}"[:200]
        except (OSError, ValueError) as e:
            return 0, None, " ".join(str(e).split())[:200]


def http_error(status, body):
    try:
        msg = json.loads(body).get("message", "")
    except (ValueError, AttributeError):
        msg = ""
    return f"HTTP {status} {' '.join(str(msg).split())}"[:200] if status else body


def pr_scan(repo, old, at):
    """One conditional request lists the repo's 100 most recently updated PRs. Returns {"etag", "seen": {number: updated_at}, "at"},
    or None when the list is unavailable. A 304 keeps the old answer: no PR in the repo changed."""
    old = old or {}
    status, etag, body = gh_http(f"https://api.github.com/repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100",
                                 etag=old.get("etag"))
    if status == 304 and old.get("seen") is not None:
        return {**old, "at": at}
    if status != 200:
        return None
    try:
        return {"etag": etag, "seen": {str(p["number"]): p["updated_at"] for p in json.loads(body)}, "at": at}
    except (ValueError, KeyError, TypeError):
        return None


PR_GQL = """number state title url baseRefName isDraft mergeStateStatus reviewDecision
  autoMergeRequest { enabledAt } isInMergeQueue mergeQueueEntry { state position } mergeCommit { oid }
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes {
    __typename ... on CheckRun { status conclusion } ... on StatusContext { state } } } } } } }"""


def pr_fetch(repo, nums):
    """One GraphQL request for the given PRs of a repo: ({number: record shaped like `gh pr view --json`}, error)."""
    owner, name = repo.split("/", 1)
    query = "query($o: String!, $n: String!) { repository(owner: $o, name: $n) { " + " ".join(
        f"p{n}: pullRequest(number: {n}) {{ {PR_GQL} }}" for n in nums) + " } }"
    status, _, body = gh_http("https://api.github.com/graphql", {"query": query, "variables": {"o": owner, "n": name}})
    if status != 200:
        return {}, http_error(status, body)
    try:
        out = json.loads(body)
    except ValueError:
        return {}, "bad GraphQL response"
    repo_data = (out.get("data") or {}).get("repository") or {}
    if not repo_data and out.get("errors"):
        return {}, " ".join(str(out["errors"][0].get("message", "GraphQL error")).split())[:200]
    got = {}
    for n in nums:
        p = repo_data.get(f"p{n}")
        if p:
            roll = (((p.get("commits") or {}).get("nodes") or [{}])[0].get("commit") or {}).get("statusCheckRollup") or {}
            p["statusCheckRollup"] = ((roll.get("contexts") or {}).get("nodes")) or []
            got[str(n)] = p
    return got, None


def pr_due(old, at, stamp):
    """Whether a PR needs a fetch. `stamp` is its updated_at from pr_scan, or None. A PR is fetched when it has no record, when its
    updated_at moved, after an error or, while open, every PRS_FULL_S (checks and reviews do not move updated_at).
    Merged and closed PRs cost nothing until the scan shows them updated."""
    if not old.get("line"):
        return True
    if stamp is not None and "updated" in old and stamp != old["updated"]:
        return True
    if old.get("error"):
        return at - old.get("checkedAt", 0) >= PRS_FULL_S
    return old.get("state") == "OPEN" and at - old.get("fullAt", 0) >= PRS_FULL_S


def pr_record(old, at, stamp, d, err):
    """The new record for one PR from a fetch result (d is None on an error), or from the old record when it was not fetched."""
    if d is None and err is None:
        rec = dict(old)
        rec.setdefault("updated", stamp)
        if not rec.get("error"):
            rec["checkedAt"] = at
        return rec
    if d is None:
        return {**old, "checkedAt": at, "error": err}
    if d["mergeStateStatus"] == "UNKNOWN" and d["state"] == "OPEN" and old.get("merge"):
        d["mergeStateStatus"] = old["merge"]  # GitHub is still computing it; the last answer stands
    line = pr_line(d)
    return {"updated": stamp if stamp is not None else old.get("updated"), "line": line, "state": d["state"],
            "title": d.get("title", ""), "url": d.get("url", ""), "base": d["baseRefName"], "draft": d["isDraft"],
            "merge": d["mergeStateStatus"], "automerge": automerge_state(d), "review": d.get("reviewDecision") or "none",
            "checks": pr_checks(d), "checkedAt": at, "fullAt": at,
            "changedAt": at if line != old.get("line") else old.get("changedAt", at)}


def poll_prs(cache, lists):
    """One cycle: a scan per repo, then one GraphQL request per repo for the PRs that are due. Appends a `PR <ref> <line>`
    event per change and returns the new cache; `lists` ({repo: scan}) is updated in place. A PR no list names any more is dropped."""
    from concurrent.futures import ThreadPoolExecutor
    refs = pr_refs()
    at = time.time()
    repos = sorted({r.rsplit("#", 1)[0] for r in refs})
    with ThreadPoolExecutor(8) as pool:
        scans = dict(zip(repos, pool.map(lambda r: pr_scan(r, lists.get(r), at), repos)))
        for repo, scan in scans.items():
            if scan:
                lists[repo] = scan
        for repo in [r for r in lists if r not in scans]:
            del lists[repo]
        stamps = {r: ((scans.get(r.rsplit("#", 1)[0]) or {}).get("seen") or {}).get(r.rsplit("#", 1)[1]) for r in refs}
        due = {}
        for ref in refs:
            if pr_due(cache.get(ref) or {}, at, stamps[ref]):
                repo, num = ref.rsplit("#", 1)
                due.setdefault(repo, []).append(num)
        jobs = [(repo, nums[i:i + 10]) for repo, nums in due.items() for i in range(0, len(nums), 10)]
        fetched = {}
        for (repo, nums), (got, err) in zip(jobs, pool.map(lambda j: pr_fetch(*j), jobs)):
            for num in nums:
                fetched[f"{repo}#{num}"] = (got.get(num), err or (None if num in got else "PR not found"))
    new = {}
    for ref in refs:
        d, err = fetched.get(ref, (None, None))
        new[ref] = pr_record(cache.get(ref) or {}, at, stamps[ref], d, err)
    events = []
    for ref, rec in new.items():
        old = cache.get(ref) or {}
        if rec.get("error") and rec.get("error") != old.get("error"):
            events.append(f"PR {ref} error {rec['error']}")
        elif not rec.get("error") and rec.get("line") != old.get("line"):
            events.append(f"PR {ref} {rec['line']}")
    if events:
        with open(PRS_EVENTS, "a") as f:
            f.write("\n".join(events) + "\n")
    for ref, rec in new.items():
        rec["who"] = refs[ref]
    return new


def run_pr_poller():
    """Forever: poll, then write prs-state.json (its `at` is the poller's heartbeat). Seeds from that file,
    so a restart sends no event for a PR that did not change."""
    saved = read_json(PRS_STATE) or {}
    cache, lists = saved.get("prs") or {}, saved.get("lists") or {}
    while True:
        try:
            cache = poll_prs(cache, lists)
        except Exception as exc:  # keep polling; the state file shows the failure
            print(f"pr poll failed: {exc!r}", file=sys.stderr, flush=True)
        every = int((load_machine() or {}).get("prsPollS") or PRS_POLL_S)
        write_json(PRS_STATE, {"at": time.time(), "pollS": every, "prs": cache, "lists": lists})
        time.sleep(every)
