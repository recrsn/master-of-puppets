"""Shared state for the master-of-puppets helpers coordinator.py and puppet.py.

Both CLIs import this module. It holds the state paths, JSON I/O, the state lock,
the event log and ledger, machine and project config, the roster, Markdown rulebooks,
direct message delivery, PR polling, and the read-only commands both CLIs offer
(roster, whoami, rules, helper, role, inbox, ledger, events, who, route, host).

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
CONFIG = os.path.join(DIR, "config.json")
PROJECTS = os.path.join(DIR, "projects")
ROSTER = os.path.join(DIR, "roster.json")
LEDGER = os.path.join(DIR, "ledger.jsonl")
LIVE_MINUTES = 40
TOOLS = ("claude", "codex", "antigravity", "t3")  # t3: another provider in a T3 Code thread, known by the thread id
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
LOG = os.path.join(DIR, "events.log")
INBOX = os.path.join(DIR, "inbox.jsonl")
FILES = ("moplib.py", "coordinator.py", "puppet.py")  # the live helpers that install copies
OBSOLETE = ("lease.py",)  # helpers that earlier versions installed; install removes them
SOURCE = os.path.join(DIR, "source.json")  # the skill copy that install last copied from
MACHINE_DEFAULTS = {"serverPort": 4720}
PROJECT_DEFAULTS = {"baseBranch": "main", "mergeMethod": "squash"}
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
RESUMABLE = ("watch",)  # rerun after a server restart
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
        cfg = read_json(CONFIG) or {}
        port = int(cfg.get("serverPort") or cfg.get("dashboardPort") or 4720)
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
    return proj


def save_project(proj):
    write_json(os.path.join(PROJECTS, f"{proj['key']}.json"), proj)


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


def load_roster():
    roster = json.load(open(ROSTER)) if os.path.exists(ROSTER) else {}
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


def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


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


# ---------------------------------------------------------------- read commands (coordinator.py and puppet.py)


READS = ("roster", "whoami", "rules", "helper", "role", "inbox", "ledger", "events", "who", "route", "host")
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


def add_read_commands(sub, helpers=None, roles=None, rules=None):
    """roster, whoami, rules list/rev/validate, helper list, role list, inbox, ledger, events and who.
    Both CLIs offer them; coordinator.py passes its rules, helper and role subparsers so write subcommands sit beside list."""
    sub.add_parser("roster")
    if helpers is None:
        helpers = sub.add_parser("helper").add_subparsers(dest="hcmd", required=True)
    helpers.add_parser("list", help="show resource routes and authorized access")
    if roles is None:
        roles = sub.add_parser("role").add_subparsers(dest="rcmd", required=True)
    roles.add_parser("list", help="show registered master and governor routes")
    wh = sub.add_parser("whoami")
    wh.add_argument("--session-id", help="default: this session's")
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
            r.add_argument("--coordinator", help="C's roster and lifecycle events")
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
def event_coordinator(f, names):
    """The coordinator an events.log line (split into fields) is about, or None."""
    for x in f:
        if x.startswith("coordinator="):
            return x.partition("=")[2]
    if len(f) > 2 and f[1] in ("coordinate", "resign", "active", "idle"):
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
            if ((since and at < since)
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
    """Owners of a PR, worktree, repository or text, from the roster and the PR and cloud
    watch lists. Exit 3 when nothing matches."""
    roster = load_roster()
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
    print("\n".join(dict.fromkeys(hits)) if hits else "no owner")
    return 0 if hits else 3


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
