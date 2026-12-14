#!/usr/bin/env python3
"""Coordinator commands for master-of-puppets: roster, members, streams, ledger,
Markdown rulebooks, role and helper routes, peer messaging, PR/release checks,
watchers, config and install. Members use puppet.py. Shared code is in moplib.py.

State lives in $MACHINE_LEASE_DIR (default ~/.local/state/machine-leases), not beside
this file, so every coordinator that runs any copy shares one state.

Usage: python3 -I coordinator.py <command> ...
  roster | whoami [--session-id ID] | status [--brief]
  register C --focus TEXT [--pr N ...] [--general]
  handoff | heartbeat [--focus TEXT] [--pr N ...] [--status active|idle] | resign [--to C2 [--note PATH]] | adopt --from C1
  enroll --task TEXT [--by MEMBER] [--name NAME] [--pr N ...] [--stream SLUG] [--priority N] [--role scout]
  join --text "JOIN — ..." [--repo owner/repo] [--project-root P] [--dry-run] | welcome --name NAME [--project-root P]
  member add|update|remove|stale|transfer|accept ...
  park --name MEMBER [--until YYYY-MM-DD] | unpark --name MEMBER
  idle --name NAME --wake TEXT | --reject --reason TEXT
  leave --name NAME [--validated TEXT] [--no-release-check] | --reject --reason TEXT
  stream add|update|close|reopen|list|stale|todo ...
  helper list|set|remove ... | role list|set|remove ...
  rules list|rev|validate|add|update|supersede|retire|export|import ...
  config show|set-machine|set-project|project-key ...
  send --to NAME|all --text TEXT [--file PATH] [--direct] [--no-direct]
  note --text TEXT [--pr N] | relay ... | waiver ...
  inbox | ledger | events | who | route | host
  pr ... | prs --path GLOB ... | release carries|state ... | sessions [--send] | round ...
  watch [--interval S] | install [--allow-rollback] [--copy-skills DIR ...] [--no-sync-skills]
"""
import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

# python3 -I keeps the script's own directory off sys.path; moplib is its sibling.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True  # no __pycache__ in the shared state dir
from moplib import (  # noqa: E402
    CLOUD_PROVIDERS, CONFIG, DIR, FILES, INBOX, LEDGER, MEMBER_TOOLS, OBSOLETE,
    PRS_EVENTS, PRS_POLL_S, PRS_STATE, READS, RULE_ID_RE, RULE_ROLES, RULE_SCOPES,
    RULES, RUN, SCOUT_CLASSES, SEND_MAX, SLUG, SOURCE, add_read_commands,
    adopt_thread_identity, all_active_rules, asleep, automerge_state, caller,
    captured, cenv, cloud_adapter, coordinator_prs, deliver, detect_host, forward,
    gh_http, helper_lines, http_error, in_run, live, load_machine, load_project,
    load_roster, load_rulebook, lock, log, mark, nap, note, now, parse_applies, pr_refs,
    project_key, read_cmd, read_json, restart_server, role_lines, routes_to,
    rule_timestamp, rules_path, rules_present, rules_project_path, rules_revision,
    run, save_project, save_roster, say, scout_path, scout_stale, scout_state,
    scout_twins, session_identity, session_or_none, tell_member, unlock,
    validate_rulebook, version_warning, workflow_path, write_json, write_rulebook,
)

# ---------------------------------------------------------------- config


def changes(old, new):
    """{key: [old, new]} for each key whose value differs, one level into dicts."""
    out = {}
    for k in sorted(set(old) | set(new)):
        a, b = old.get(k), new.get(k)
        if k == "updatedAt" or a == b:
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            for sk, v in changes(a, b).items():
                out[f"{k}.{sk}"] = v
        else:
            out[k] = [a, b]
    return out


PENDING = threading.local()  # per run: announcements to broadcast after the command


def announce(by, message, members=False):
    """Queue a rule change for every live coordinator, and every live member when members is set;
    main sends it after the command releases the lock."""
    PENDING.__dict__.setdefault("items", []).append((by, message, members))


def flush_pending(send=True):
    """Broadcast this run's announcements (after the command, outside the lock) and forget them."""
    items = PENDING.__dict__.pop("items", [])
    for by, message, members in items if send else []:
        broadcast(by, message, members)


def record_config(by, reason, what, old, new):
    """One event and one ledger line per config change: who, why and the changed keys. The
    CONFIG message goes to live coordinators only: machine-wide config is theirs, and they
    give members task-specific direction."""
    diff = changes(old, new)
    log(f"config {what} by={by}{reason_field(reason)} changes={json.dumps(diff, separators=(',', ':'))}")
    note(by, f"config {what}: " + ("; ".join(f"{k} {json.dumps(a)} -> {json.dumps(b)}" for k, (a, b) in diff.items()) or "no change")
         + (f" (reason: {reason})" if reason else ""))
    announce(by, f"CONFIG {what} by {by}: " + ("; ".join(f"{k} {json.dumps(a)} -> {json.dumps(b)}" for k, (a, b) in diff.items()) or "no change")
             + (f" (reason: {reason})" if reason else ""))


def config_cmd(args):
    machine = load_machine()
    if args.ccmd == "project-key":
        key, base = project_key(args.path)
        print(json.dumps({"key": key, "root": base}))
        return 0
    if args.ccmd == "set-machine":
        raw = read_json(CONFIG) or {}
        before = json.loads(json.dumps(raw))
        port = args.server_port if args.server_port is not None else args.dashboard_port
        if port is not None:
            raw["serverPort"] = port
        raw["configured"] = True
        raw["updatedAt"] = now().isoformat()
        write_json(CONFIG, raw)
        record_config(args.by, args.reason, "machine", before, raw)
        print(json.dumps(load_machine(), indent=1))
        return 0
    if args.ccmd == "set-project":
        key, base = project_key(args.root)
        proj = load_project(key, base)
        before = json.loads(json.dumps(proj))
        proj["root"] = base
        for flag, field in (("name", "name"), ("base_branch", "baseBranch"), ("merge_method", "mergeMethod")):
            if getattr(args, flag) is not None:
                proj[field] = getattr(args, flag)
        proj["configured"] = True
        proj["updatedAt"] = now().isoformat()
        save_project(proj)
        record_config(args.by, args.reason, f"project {key}", before, proj)
        print(json.dumps(proj, indent=1))
        return 0
    out = {"machine": machine}
    missing = [] if machine["configured"] else ["machine"]
    if args.project_root:
        key, base = project_key(args.project_root)
        proj = load_project(key, base)
        out["project"] = proj
        if not proj["configured"]:
            missing.append("project")
    out["unconfigured"] = missing
    print(json.dumps(out, indent=1))
    return 3 if missing else 0

# ---------------------------------------------------------------- peer messaging




def native_route(m):
    """The app routes from this session to member m, best first, joined with "or": they depend on this
    session's host and the member's (references/hosts/)."""
    rows = routes_to(m, "")[:-1]
    if not rows:
        return ("no app route from this host to it" + ("" if m.get("sessionId") else ": no session recorded, ask it to send JOIN again")
                + " (references/hosts/README.md, \"No shared route\")")
    return " or ".join(rows)


def send_cmd(args):
    """One command for every message from a coordinator. --to names a coordinator, one of the sender's own
    members or scouts, or all (every live, awake coordinator). The message gets an inbox record (watch shows
    it; it lets a recipient catch up), then:
      a coordinator: direct delivery (a Claude session's inbox socket, a Codex thread through codex queue);
      a member or scout: the exact app route to send it by, because a script's socket message can be held
      for the user's approval in a member session; --direct also tries the socket, best effort.
    A text over SEND_MAX characters is refused: put the details in a file and pass --file with a short text."""
    roster, me, to = load_roster(), args.sender, args.to
    coords = roster["coordinators"]
    text = " ".join(args.text.split()) if "\n" not in args.text else args.text.strip()
    if args.file:
        if not os.path.isfile(args.file):
            print(f"--file {args.file} does not exist")
            return 2
        text += f" Details: {os.path.abspath(args.file)}"
    if len(text) > SEND_MAX:
        print(f"the text has {len(text)} characters, over {SEND_MAX}: write the details to a file (for example "
              f"{os.path.join(DIR, 'notes', '<topic>.md')}) and send a short text with --file <path>")
        return 2
    if me not in coords:
        print(f"{me} is not a registered coordinator; members message their coordinator by its app route "
              "(protocol.md, \"Routes\")")
        return 3
    member = next((x for x in roster["members"].get(me, []) if x["name"] == to), None)
    if to != "all" and to not in coords and member is None:
        other = next((c for c, mlist in roster["members"].items() if any(x["name"] == to for x in mlist)), None)
        print(f"{to} is a member of {other}: message {other} instead" if other else
              f"no coordinator or member of yours is named {to}; coordinators: {', '.join(sorted(coords))}")
        return 3
    say(me, text, None if to == "all" else to)
    print("inbox: recorded")
    framed = f"[{me} via coordinator.py send] {text}"
    if member is not None:
        if member.get("status") == "done":
            print(f"{to} is done; nothing delivered")
            return 3
        print(f"app delivery pending for {to}. Send by this route: {native_route(member)}")
        if args.direct and member.get("tool") in ("claude", "codex"):
            print("direct (best effort): " + deliver(to, member.get("tool"), member.get("sessionId"), framed))
        return 0
    if args.no_direct:
        return 0
    targets = ([(to, coords[to])] if to != "all" else
               [(n, c) for n, c in coords.items() if n != me and live(c) and not asleep(c)])
    for name, c in targets:
        print(deliver(name, c.get("tool"), c.get("sessionId"), framed))
    return 0


# ---------------------------------------------------------------- roster, members and streams


PARK_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def park_cmd(args):
    """park: member status "paused", with an optional deadline (parkedUntil, YYYY-MM-DD).
    unpark: status "active", deadline cleared."""
    if args.cmd == "park" and args.until and not PARK_DATE.match(args.until):
        print("--until wants a date, YYYY-MM-DD")
        return 2
    lock()
    try:
        roster = load_roster()
        members = roster["members"].get(args.coordinator, [])
        m = next((x for x in members if x["name"] == args.name), None)
        if m is None:
            print(f"{args.name} is not a member of {args.coordinator}")
            return 3
        if args.cmd == "park":
            m["status"] = "paused"
            m["parkedAt"] = now().isoformat()
            if args.until:
                m["parkedUntil"] = args.until
            else:
                m.pop("parkedUntil", None)
            done = f"parked {args.name}" + (f" until {args.until}" if args.until else "")
        else:
            m["status"] = "active"
            for key in ("parkedAt", "parkedUntil"):
                m.pop(key, None)
            done = f"unparked {args.name}"
            coord = roster["coordinators"].get(args.coordinator)
            if asleep(coord):
                coord["status"] = "active"
                coord.pop("sleptAt", None)
                coord["heartbeat"] = now().isoformat()
                log(f"active {args.coordinator}")
                note(args.coordinator, f"{args.coordinator} is active")
        m["updatedAt"] = now().isoformat()
        save_roster(roster)
        log(f"{args.cmd} {args.coordinator} {args.name}" + (f" until={args.until}" if args.cmd == "park" and args.until else ""))
    finally:
        unlock()
    print(done)
    return 0


def pr_conflicts(roster, name, prs):
    """PRs in prs already owned by another live coordinator."""
    return {
        n: other
        for other, c in roster["coordinators"].items()
        if other != name and live(c)
        for n in c.get("prs", [])
        if n in prs
    }


KICKOFF_MARK = "MASTER-OF-PUPPETS ENROLLED"
SCOUT_MARK = "MASTER-OF-PUPPETS SCOUT ENROLLED"


def kickoff_line(coord, name, parent, role="puppet"):
    by = f", at the request of {parent}" if parent and parent != coord else ""
    if role == "scout":
        return (
            f"{SCOUT_MARK} — {coord} has enrolled you as scout {name}{by}. "
            f"You must enroll: your first action is to run /scout and send {coord} your SCOUT JOIN message as {name}, before any other work; "
            f"then watch and report to {coord}. You are read only: never implement, never hold a lease, and never start another top-level session "
            f"(ask {coord} with TASK REQUEST)."
        )
    with_parent = ""  # every session answers to its coordinator: JOIN says parent none
    return (
        f"{KICKOFF_MARK} — {coord} has enrolled you as member {name}{by}. "
        f"You must enroll: your first action is to run /puppet and send {coord} your JOIN message as {name}{with_parent}, before any other work; "
        f"then follow {coord}'s directions. Start subagents for independent work. For a top-level session, ask {coord} with "
        f"TASK REQUEST (the puppet skill, section 6)."
    )


HANDOFF_SECONDS = 120


def note_route(c):
    """Record the caller's host and T3 Code thread on its own coordinator entry: members look them up with
    puppet.py route, which picks the send tool their host and this coordinator's host share."""
    sid, tool = session_or_none()
    if not sid or c.get("sessionId") != sid:
        return  # the dashboard or another session: it does not know this coordinator's host or thread
    host = detect_host(tool)
    if host != "unknown":
        c["host"] = host  # only a positive detection: `host --set` covers the rest
    thread = cenv("T3CODE_THREAD_ID")
    if thread:
        c["t3Thread"] = thread
    else:
        c.pop("t3Thread", None)


def register(args, roster, cur):
    """Claim name C for this session. A name another session holds is refused, except while its handoff
    is open (`coordinator.py handoff`): then this session takes over C directly."""
    coords, name = roster["coordinators"], args.name
    sid, tool = session_identity()
    if not SLUG.match(name) or name == "machine" or name.endswith("-new"):
        print("the name must be a lowercase slug other than machine and not end in -new, for example claude-scope-ux")
        return 2
    mine = next((n for n, c in coords.items() if c.get("sessionId") == sid), None)
    if mine and mine != name:
        print(f"this session is coordinator {mine}; resign it first")
        return 3
    clash = pr_conflicts(roster, name, args.pr or [])
    if clash:
        print(json.dumps({"owned_by_other": clash}))
        return 3
    old_holder = None
    if cur and cur.get("sessionId") != sid:
        h = cur.get("handoff") or {}
        if not h or dt.datetime.fromisoformat(h["until"]) < now():
            print(json.dumps({"name_in_use": {name: {k: cur.get(k) for k in ("tool", "focus", "heartbeat", "status")}},
                              "hint": f"{name}'s session runs coordinator.py handoff; then register within {HANDOFF_SECONDS // 60} minutes"}))
            return 3
        old_holder = (cur.get("tool"), cur.get("sessionId"))
    coords[name] = {
        "tool": tool,
        "sessionId": sid,
        "focus": args.focus,
        "prs": args.pr or [],
        "since": (cur or {}).get("since") or now().isoformat(),
        "heartbeat": now().isoformat(),
        "status": "active",
        "general": args.general,
    }
    note_route(coords[name])
    roster["members"].setdefault(name, [])
    save_roster(roster)
    log(f"coordinate {name} tool={tool} focus={args.focus!r}")
    note(name, f"coordinates: {args.focus}")
    if old_holder and old_holder[1]:
        log(f"handoff confirmed {name}")
        deliver(name, old_holder[0], old_holder[1], f"HANDOFF DONE: this session is no longer coordinator {name}. Stop your watchers and heartbeat.")
    print(json.dumps({"coordinator": coords[name]}, indent=1))
    return 0


def roster_cmd(args):
    roster = load_roster()
    coords = roster["coordinators"]
    if args.cmd in ("register", "handoff", "heartbeat", "resign"):
        cur = coords.get(args.name)
        if args.cmd == "register":
            return register(args, roster, cur)
        if not cur:
            print(f"no coordinator named {args.name}")
            return 3
        if args.cmd == "handoff":
            until = now() + dt.timedelta(seconds=HANDOFF_SECONDS)
            cur["handoff"] = {"until": until.isoformat(), "at": now().isoformat()}
            save_roster(roster)
            log(f"handoff open {args.name}")
            note(args.name, "opened a handoff of the name")
            print(f"handoff of {args.name} open until {until.strftime('%H:%M:%SZ')}: the next session runs "
                  f"coordinator.py register {args.name} before then")
            return 0
        if args.cmd == "heartbeat":
            if args.pr is not None:
                clash = pr_conflicts(roster, args.name, args.pr)
                if clash:
                    print(json.dumps({"owned_by_other": clash}))
                    return 3
                cur["prs"] = args.pr
            if args.focus:
                cur["focus"] = args.focus
            if args.status == "idle":
                mlist = roster["members"].get(args.name, [])
                moving = [m["name"] for m in mlist if m.get("status") not in ("done", "paused", "idle")]
                if moving:
                    print(json.dumps({"not_idle": {"members": moving}}))
                    return 3
                parked = [m["name"] for m in mlist if m.get("status") == "paused"]
                if parked or cur.get("prs"):
                    print(json.dumps({"parked": {"prs": cur.get("prs", []), "members": parked}}))
            if args.status and args.status != cur.get("status", "active"):
                cur["status"] = args.status
                if args.status == "idle":
                    cur["sleptAt"] = now().isoformat()
                else:
                    cur.pop("sleptAt", None)
                log(f"{args.status} {args.name}")
                note(args.name, f"{args.name} is {args.status}")
                if args.status == "idle":
                    print(json.dumps({"asleep": "stop your heartbeat schedule and watchers; wake with heartbeat --status active"}))
            cur["heartbeat"] = now().isoformat()
            note_route(cur)
            save_roster(roster)
            return 0
        if args.to:
            return resign_to(args, roster)
        left = {"members": [m["name"] for m in roster["members"].get(args.name, []) if m.get("status") != "done"],
                "streams": sorted(n for n, x in roster["streams"].items() if x.get("coordinator") == args.name),
                "prs": cur.get("prs", [])}
        if left["prs"]:
            roster.setdefault("handoffs", {})[args.name] = {"to": None, "prs": left["prs"], "note": "", "at": now().isoformat()}
        coords.pop(args.name)
        save_roster(roster)
        log(f"resign {args.name}")
        note(args.name, "resigned")
        if any(left.values()):
            print(json.dumps({"left_without_owner": left,
                              "do": f"a live coordinator takes them with coordinator.py adopt --from {args.name}; "
                                    "next time hand them over with resign --to <coordinator>"}))
        return 0
    if args.cmd == "stream":
        return stream_cmd(args, roster)
    stream = getattr(args, "stream", None)
    if stream:
        if stream not in roster["streams"]:
            print(f"no stream named {stream}; create it with coordinator.py stream add")
            return 3
        if roster["streams"][stream].get("status") == "closed":
            print(f"stream {stream} is closed; reopen it first")
            return 3
    cur = coords.get(args.coordinator)
    members = roster["members"].setdefault(args.coordinator, [])
    if not live(cur):
        alive = {n: c["focus"] for n, c in coords.items() if live(c)}
        print(json.dumps({"no_live_coordinator": args.coordinator, "live": alive}))
        return 3
    idle_wake = (args.cmd == "member" and args.mcmd == "update" and args.status is None
                 and (args.task is not None or args.pr is not None or args.phase is not None)
                 and any(x["name"] == args.name and x.get("status") == "idle" for x in members))  # new work wakes an idle member
    wakes = args.cmd == "enroll" or idle_wake or (args.cmd == "member" and (args.mcmd == "add" or (args.mcmd == "update" and args.status in ("active", "pending"))))
    if wakes and cur.get("status") == "idle":
        cur["status"] = "active"
        cur.pop("sleptAt", None)
        cur["heartbeat"] = now().isoformat()
        log(f"active {args.coordinator}")
        note(args.coordinator, f"{args.coordinator} is active")
    if args.cmd == "enroll":
        name = args.name or f"{re.sub(r'[^a-z0-9]+', '-', args.task.lower()).strip('-')[:24].strip('-')}-{os.urandom(2).hex()}"
        if any(m["name"] == name and m.get("life") == "long-running" for m in members):
            print(f"{name} is a standing member; assign new work with member update or refresh its session with JOIN")
            return 3
        members[:] = [m for m in members if m["name"] != name]
        if args.role == "scout" and (err := scout_name_taken(roster, name, args.coordinator)):
            print(err)
            return 3
        members.append({
            "name": name,
            "status": "pending",
            **({"role": "scout"} if args.role == "scout" else {}),
            "parent": args.coordinator,  # every session answers to its coordinator
            **({"requestedBy": args.by} if args.by else {}),
            "task": args.task,
            "prs": args.pr or [],
            "stream": stream or "",
            "priority": args.priority or 0,
            "enrolledAt": now().isoformat(),
        })
        save_roster(roster)
        note(args.coordinator, f"{name} enrolled{' at the request of ' + args.by if args.by else ''}: {args.task}"
             + (f", priority {args.priority}" if args.priority else ""))
        print(kickoff_line(args.coordinator, name, args.by, args.role))
        return 0
    if args.cmd == "member" and args.mcmd == "stale":
        cutoff = now() - dt.timedelta(minutes=args.minutes)
        rows = []
        for x in members:
            if x.get("status") in ("done", "idle"):
                continue
            if x.get("role") == "scout":
                if x.get("status") == "pending":
                    continue
                st = scout_state(x["name"])
                stale, when = scout_stale(x, st)
                age = int((now() - when).total_seconds() // 60) if when else None
                flags = [f"paused since {st['pausedSince'][:16]}"] if st.get("pausedSince") else []
                p0 = [a["fingerprint"] for a in st.get("openAlerts") or [] if a.get("severity") == "P0"]
                flags += [f"open P0 {' '.join(p0)}"] if p0 else []
                unhandled = [k for k, v in (st.get("actSince") or {}).items()
                             if now() - dt.datetime.fromisoformat(v) >= dt.timedelta(minutes=2 * float(st.get("tickMin") or 15))]
                flags += [f"UNHANDLED {' '.join(sorted(unhandled))}: nudge it"] if unhandled else []
                twins = scout_twins(st)
                flags += [f"TWIN: sessions {', '.join(twins)} all tick; stop all but one"] if twins else []
                writer = st.get("lastSession")
                if writer and x.get("sessionId") and writer != x["sessionId"]:
                    flags.append(f"ticks from session {writer}, not its roster session {x['sessionId']}: ask it to send SCOUT JOIN")
                if stale or flags:
                    # flags first: a coordinator that cuts long rows must still see TWIN or a P0
                    rows.append(f"{x['name']} scout {'stale' if stale else 'ticking'}" + (f" [{'; '.join(flags)}]" if flags else "")
                                + f" last update {age if age is not None else '?'} min ago — "
                                f"{x.get('targetClass', '?')}: {x.get('targets', '')[:50]}")
                continue
            last = x.get("updatedAt") or x.get("joinedAt") or x.get("enrolledAt")
            when = dt.datetime.fromisoformat(last) if last else None
            if when is None or when < cutoff:
                age = int((now() - when).total_seconds() // 60) if when else None
                rows.append(f"{x['name']} {x.get('status', 'active')} last update {age if age is not None else '?'} min ago — {x.get('task', '')[:60]}")
        print("\n".join(rows) if rows else f"no member silent for {args.minutes} min")
        return 0
    if args.cmd == "member" and args.mcmd in ("transfer", "accept"):
        return transfer_cmd(args, roster)
    if args.cmd == "adopt":
        return adopt_cmd(args, roster)
    m = next((x for x in members if x["name"] == args.name), None)
    if args.cmd == "member" and args.mcmd == "remove":
        members[:] = [x for x in members if x["name"] != args.name]
        save_roster(roster)
        if m and m.get("role") == "scout":
            try:
                os.remove(scout_path(args.name))
            except OSError:
                pass
        note(args.coordinator, f"{args.name} left")
        return 0
    session_arg = (getattr(args, "session", None) or "").strip()
    is_bare_session = bool(session_arg and re.fullmatch(r"\S+", session_arg) and "://" not in session_arg and not session_arg.startswith("["))
    if is_bare_session and args.session_id is None:
        args.session_id = session_arg
    if args.session_id is not None and not re.fullmatch(r"\S+", args.session_id):
        print("Give the bare session ID as one token. Record the host thread separately.")
        return 2
    if args.parent is not None and args.parent != args.coordinator and not any(
            x["name"] == args.parent and x["name"] != args.name for x in members):
        print(f"{args.parent} is not a member of {args.coordinator}")
        return 3
    if args.mcmd == "add" and args.parent and args.parent != args.coordinator:
        # Only coordinators enroll top-level sessions. The session already runs, so add it (it answers to
        # the coordinator), but say who broke the rule, so the coordinator tells that member.
        warn = (f"rule break: member {args.parent} started {args.name}; only coordinators start top-level sessions. "
                f"{args.name} answers to {args.coordinator}; tell {args.parent} to send TASK REQUEST next time")
        print(f"warning: {warn}", file=sys.stderr)
        log(f"child-rule-break {args.coordinator} parent={args.parent} child={args.name}")
        note(args.coordinator, warn)
    role = args.role or (m or {}).get("role") or "puppet"
    if args.mcmd == "add" and role == "scout" and (err := scout_name_taken(roster, args.name, args.coordinator)):
        print(err)
        return 3
    if role == "scout" and args.target_class is None and not (m or {}).get("targetClass"):
        print(f"a scout needs --target-class ({', '.join(SCOUT_CLASSES)})")
        return 2
    if args.mcmd == "add":
        if m is None and args.parent:
            kids = [x for x in members if x.get("status") == "pending" and x.get("parent") == args.parent]
            same = [x for x in kids if args.session_id and x.get("sessionId") == args.session_id]
            same = same or [x for x in kids if args.task and x.get("task") == args.task]
            m = same[0] if same else kids[0] if len(kids) == 1 else None
            if m is not None:
                m["name"] = args.name
                m["joinedAt"] = now().isoformat()
        if m is None:
            m = {"name": args.name, "joinedAt": now().isoformat()}
            members.append(m)
        if m.get("life") == "long-running" and args.life == "ephemeral":
            print(f"{args.name} has a standing role; rejoin with long-running lifetime")
            return 3
        m["status"] = "active"
        m.setdefault("joinedAt", now().isoformat())
    elif m is None:
        print(f"{args.name} is not a member of {args.coordinator}")
        return 3
    previous_identity = (m.get("tool"), m.get("sessionId"))
    for flag, field in (("tool", "tool"), ("session_id", "sessionId"), ("worktree", "worktree"), ("task", "task"), ("status", "status"),
                        ("stream", "stream"), ("repo", "repo"), ("parent", "parent"), ("target_class", "targetClass"),
                        ("targets", "targets"), ("tick", "tickMin"), ("end", "end"), ("life", "life")):
        if getattr(args, flag, None) is not None:
            m[field] = getattr(args, flag)
    if is_bare_session and (session_arg.startswith(("mcp:", "thread:mcp:")) or m.get("host") == "t3-code"):
        m["t3Thread"] = session_arg
    if idle_wake:
        m["status"] = "active"
    if m.get("status") != "idle" and m.pop("idleSince", None):
        m.pop("wake", None)
        log(f"wake {args.coordinator} {args.name}")
        note(args.coordinator, f"{args.name} is active again")
    if role == "scout":
        m["role"] = "scout"
    else:
        m.pop("role", None)
    if args.priority is not None and args.priority != m.get("priority", 0):
        m["priority"] = args.priority
        note(args.coordinator, f"{args.name} priority {args.priority}")
    member_prs = args.pr
    if member_prs is None and 0 in (m.get("prs") or []):
        member_prs = m["prs"]  # Older JOINs could record "PRs 0" as a PR claim.
    if member_prs is not None:
        m["prs"] = [number for number in member_prs if number != 0]
        if not m.get("repo") and m.get("worktree"):
            m["repo"] = github_repo(m["worktree"])
        if m["prs"] and not m.get("repo"):
            print(f"warning: no GitHub repo for {args.name}; PR links need --repo owner/repo", file=sys.stderr)
    for flag, field in (("phase", "phase"), ("kind", "kind"), ("latest", "latest")):
        if getattr(args, flag, None) is not None:
            m[field] = getattr(args, flag)
    m["updatedAt"] = now().isoformat()
    save_roster(roster)
    if args.mcmd == "add" and role == "scout":
        note(args.coordinator, f"scout {args.name} joined: {m.get('targetClass')} {m.get('targets', '')} "
                               f"(tick {m.get('tickMin', 15)} min, until {m.get('end') or 'long-running'})")
    elif args.mcmd == "add":
        by = f", child of {m['parent']}" if m.get("parent") and m["parent"] != args.coordinator else ""
        note(args.coordinator, f"{args.name} joined{by}: {m.get('task', '')} (PRs {' '.join('#' + str(n) for n in m.get('prs', [])) or 'none'})")
    return 0


def scout_name_taken(roster, name, coord):
    """An error when another coordinator has a scout called name: a scout's state file is keyed by its name."""
    for c, mlist in roster["members"].items():
        if c != coord and any(x["name"] == name and x.get("role") == "scout" for x in mlist):
            return f"{c} already has a scout named {name}; scout names are unique on the machine"
    return None


def transfer_cmd(args, roster):
    """transfer: offer member NAME to live coordinator --to (or --cancel the offer).
    accept: the receiver takes it in one locked write: the roster entry and its pending
    children, its queued and held lease entries, its PRs and its dashboard row. The
    caller holds the lock and has checked that --coordinator is live."""
    coords = roster["coordinators"]
    if args.mcmd == "transfer":
        m = next((x for x in roster["members"].get(args.coordinator, []) if x["name"] == args.name), None)
        if m is None:
            print(f"{args.name} is not a member of {args.coordinator}")
            return 3
        if args.cancel:
            offer = m.pop("transfer", None)
            save_roster(roster)
            log(f"transfer {args.name} from={args.coordinator} cancelled by={args.coordinator}")
            print(f"cancelled the offer of {args.name}" + (f" to {offer['to']}" if offer else " (there was none)"))
            return 0
        if not args.to or args.to == args.coordinator or not live(coords.get(args.to)):
            print(json.dumps({"no_live_coordinator": args.to}))
            return 3
        m["transfer"] = {"to": args.to, "note": args.note or "", "at": now().isoformat()}
        save_roster(roster)
        log(f"transfer {args.name} from={args.coordinator} to={args.to} by={args.coordinator}"
            + (f" note={json.dumps(args.note)}" if args.note else ""))
        note(args.coordinator, f"offered {args.name} to {args.to}" + (f"; note {args.note}" if args.note else ""))
        say(args.coordinator, f"TRANSFER {args.name} from {args.coordinator}" + (f", note {args.note}" if args.note else "")
            + f": take it with member accept --name {args.name} --from {args.coordinator}", args.to)
        print(f"offered {args.name} to {args.to}; it takes the member with member accept")
        return 0
    src, dst = args.source, args.coordinator
    moving = [x for x in roster["members"].get(src, []) if x["name"] == args.name]
    if not moving or (moving[0].get("transfer") or {}).get("to") != dst:
        print(f"{src} has not offered {args.name} to {dst}")
        return 3
    moving += [x for x in roster["members"][src] if x.get("status") == "pending" and x.get("parent") == args.name]
    clash = [x["name"] for x in moving if any(y["name"] == x["name"] for y in roster["members"].get(dst, []))]
    if clash:
        print(json.dumps({"name_taken": {dst: clash}}))
        return 3
    names, prs = move_members(roster, src, dst, moving)
    log(f"accept {args.name} from={src} to={dst} by={dst}")
    note(dst, f"took {', '.join(names)} from {src}" + (f"; PRs {' '.join('#' + str(n) for n in prs)}" if prs else ""))
    say(dst, f"ACCEPT {', '.join(names)}: {dst} took custody" + (f"; PRs {' '.join('#' + str(n) for n in prs)}" if prs else "")
        + ". Stop directing it.", src)
    print(json.dumps({"moved": names, "prs": prs}))
    return 0


def move_members(roster, src, dst, moving):
    """Move the member records in moving from src to dst in one write: the roster entries and their PRs.
    The caller holds the lock and has checked that no name is taken under dst. Returns (names, prs)."""
    coords = roster["coordinators"]
    names = [x["name"] for x in moving]
    for x in moving:
        roster["members"][src].remove(x)
        x.pop("transfer", None)
        if x.get("parent") == src:
            x["parent"] = dst
        x["updatedAt"] = now().isoformat()
        roster["members"].setdefault(dst, []).append(x)
    prs = [n for x in moving for n in x.get("prs", [])]
    if src in coords:
        coords[src]["prs"] = [n for n in coords[src].get("prs", []) if n not in prs]
    coords[dst]["prs"] = list(dict.fromkeys(coords[dst].get("prs", []) + prs))
    save_roster(roster)
    return names, prs


def resign_to(args, roster):
    """resign --to R: hand the whole stack to live coordinator R in one write, then resign. Every member that is
    not done is offered to R, every stream (open or closed) gets owner R, and the PR claim and watch list are
    kept for R in roster["handoffs"]. R takes it all with adopt --from <me>."""
    coords, me, to = roster["coordinators"], args.name, args.to
    if to == me or to not in coords or not live(coords[to]):
        print(json.dumps({"no_live_coordinator": to}))
        return 3
    at = now().isoformat()
    offered = []
    for m in roster["members"].get(me, []):
        if m.get("status") != "done":
            m["transfer"] = {"to": to, "note": args.note or "", "at": at}
            offered.append(m["name"])
    streams = sorted(n for n, x in roster["streams"].items() if x.get("coordinator") == me)
    for n in streams:
        roster["streams"][n].update({"coordinator": to, "updatedAt": at})
    prs = coords[me].get("prs", [])
    roster.setdefault("handoffs", {})[me] = {"to": to, "prs": prs, "note": args.note or "", "at": at}
    coords.pop(me)
    save_roster(roster)
    log(f"resign {me} to={to} members={','.join(offered) or '-'} streams={','.join(streams) or '-'}")
    note(me, f"resigned; handed {len(offered)} members, {len(streams)} streams and PRs {' '.join('#' + str(n) for n in prs) or 'none'} to {to}")
    text = (f"HANDOFF {me} to {to}: {len(offered)} members, {len(streams)} streams (now yours), PRs "
            f"{' '.join('#' + str(n) for n in prs) or 'none'}" + (f", note {args.note}" if args.note else "")
            + f". {me} resigned: take the rest with coordinator.py adopt --from {me}")
    say(me, text, to)  # the inbox only, as member transfer: deliver would wait on a session lookup under the lock
    print(json.dumps({"resigned": me, "to": to, "offered": offered, "streams": streams, "prs": prs}))
    return 0


def adopt_cmd(args, roster):
    """adopt --from S: take what S handed over. From a registered S: the members it offered to me. From an S
    that resigned: every member that is not done and not offered to another coordinator, every stream S still
    owns, every lease entry that names S, its PR claim (the PRs no live coordinator owns), its watch list and
    its open decisions. Refuses before any write when a member name is taken under me. Prints, for each
    member, the HANDOFF COMPLETE line to send by its app route. The caller holds the lock."""
    coords, me, src = roster["coordinators"], args.coordinator, args.source
    gone = src not in coords
    rec = roster.get("handoffs", {}).get(src) or {}
    if rec.get("to") not in (None, me):
        gone = False  # handed to another coordinator: take only what S offered to me
    pool = roster["members"].get(src, [])
    moving = [m for m in pool if (m.get("transfer") or {}).get("to") == me
              or (gone and m.get("status") != "done" and not m.get("transfer"))]
    streams = sorted(n for n, x in roster["streams"].items() if x.get("coordinator") == src) if gone else []
    if not moving and not streams and not (gone and (rec.get("prs") or os.path.exists(os.path.join(DIR, f"prs-{src}.txt")))):
        print(f"{src} offered nothing to {me}" + ("" if src not in coords else
              f" and is still registered: ask it to run resign --to {me}, or member transfer --to {me}"))
        return 3
    clash = [m["name"] for m in moving if any(y["name"] == m["name"] for y in roster["members"].get(me, []))]
    if clash:
        print(json.dumps({"name_taken": {me: clash}, "do": "rename or remove those members first"}))
        return 3
    at = now().isoformat()
    for n in streams:
        roster["streams"][n].update({"coordinator": me, "updatedAt": at})
    prs, skipped = [], {}
    if gone:
        clash_prs = pr_conflicts(roster, me, rec.get("prs", []))
        skipped = {str(n): o for n, o in clash_prs.items()}
        prs = [n for n in rec.get("prs", []) if n not in clash_prs]
        coords[me]["prs"] = list(dict.fromkeys(coords[me].get("prs", []) + prs))
        if src in roster.get("handoffs", {}):
            roster["handoffs"].pop(src)
    names, member_prs = move_members(roster, src, me, moving)
    if gone:
        for kind in ("prs", "cloud"):  # the PR and cloud-task watch lists: one entry per line, keyed by its first word
            watch_src, watch_me = os.path.join(DIR, f"{kind}-{src}.txt"), os.path.join(DIR, f"{kind}-{me}.txt")
            if not os.path.exists(watch_src):
                continue
            have = open(watch_me).read().splitlines() if os.path.exists(watch_me) else []
            keys = {(x.split() or [""])[0] for x in have}
            add = [x for x in open(watch_src).read().splitlines() if x.strip() and x.split()[0] not in keys]
            with open(watch_me, "a") as f:
                f.writelines(x + "\n" for x in add)
            os.remove(watch_src)
    all_prs = list(dict.fromkeys(prs + member_prs))
    log(f"adopt from={src} to={me} members={','.join(names) or '-'} streams={','.join(streams) or '-'}")
    note(me, f"adopted from {src}: members {', '.join(names) or 'none'}; streams {', '.join(streams) or 'none'}; PRs "
         + (" ".join("#" + str(n) for n in all_prs) or "none"))
    print(json.dumps({"adopted": names, "streams": streams, "prs": all_prs, "prs_owned_by_other": skipped}))
    for m in moving:
        if m.get("tool") in CLOUD_PROVIDERS or m.get("status") == "pending" or not m.get("sessionId"):
            print(f"{m['name']}: no session to tell ({m.get('tool')}, {m.get('status')}); it is yours now")
            continue
        line = f"HANDOFF COMPLETE — {m['name']} — {'SCOUT JOIN' if m.get('role') == 'scout' else 'JOIN'} {me}"
        say(me, line, m["name"])
        print(f"send to {m['name']} by its app route ({native_route(m)}): {line}")
    return 0


def stream_cmd(args, roster):
    """Streams: named goals that group members on the dashboard. Only the owning coordinator changes one."""
    streams = roster["streams"]
    if args.scmd == "list":
        rows = {n: s for n, s in streams.items() if not args.coordinator or s.get("coordinator") == args.coordinator}
        print(json.dumps(rows, indent=1))
        return 0
    if args.scmd == "stale":
        return stream_stale(args, roster)
    if not SLUG.match(args.name):
        print("--name must be a lowercase slug, for example repo-access")
        return 2
    for flag, limit in (("label", 40), ("goal", 140)):
        text = getattr(args, flag, None)
        if text is not None and len(text) > limit:
            print(f"--{flag} must be at most {limit} characters; it is shown on the dashboard")
            return 2
    cur = streams.get(args.name)
    if not live(roster["coordinators"].get(args.coordinator)):
        print(json.dumps({"no_live_coordinator": args.coordinator}))
        return 3
    if args.scmd == "add":
        if cur:
            print(json.dumps({"stream_exists": {args.name: cur}}))
            return 3
        if not args.label:
            print("stream add needs --label")
            return 2
        cur = streams[args.name] = {"coordinator": args.coordinator, "label": args.label, "goal": args.goal or "",
                                    "prs": args.pr or [], "status": "open", "createdAt": now().isoformat()}
    elif not cur:
        print(f"no stream named {args.name}")
        return 3
    elif cur.get("coordinator") != args.coordinator:
        print(json.dumps({"owned_by": cur.get("coordinator"), "stream": args.name}))
        return 3
    elif args.scmd == "todo":
        return stream_todo(args, roster, cur)
    elif args.scmd == "update":
        if args.owner and not live(roster["coordinators"].get(args.owner)):
            print(json.dumps({"no_live_coordinator": args.owner}))
            return 3
        for flag in ("label", "goal"):
            if getattr(args, flag) is not None:
                cur[flag] = getattr(args, flag)
        if args.pr is not None:
            cur["prs"] = args.pr
        if args.owner and args.owner != args.coordinator:
            cur["coordinator"] = args.owner
            note(args.coordinator, f"stream {args.name} handed to {args.owner}")
    else:
        cur["status"] = "closed" if args.scmd == "close" else "open"
    cur["updatedAt"] = now().isoformat()
    save_roster(roster)
    log(f"stream {args.scmd} {args.name} by={args.coordinator}")
    if args.scmd in ("add", "close", "reopen"):
        verb = {"add": "opened", "close": "closed", "reopen": "reopened"}[args.scmd]
        note(args.coordinator, f"stream {args.name} {verb}: {cur['label']}")
    print(json.dumps({args.name: cur}, indent=1))
    return 0


TODO_STATUSES = ("open", "doing", "blocked", "done")
SUBTASK_STATUSES = ("todo", "doing", "blocked", "done")


def unverified_todo():
    return {"status": "unverified", "pr": None, "sha": None, "summary": None, "verifiedAt": None}


def todo_line(item):
    subtasks = item.get("subtasks", [])
    done = sum(sub["status"] == "done" for sub in subtasks)
    verdict = item.get("verification", {}).get("status", "unverified")
    owner = f" ({item['owner']})" if item.get("owner") else ""
    note_text = f" — {item['note']}" if item.get("note") else ""
    return (f"{item['id']}. [{item['status']}] {item['text']}{owner}{note_text}"
            f" — requirements: {len(item.get('requirements', []))}, subtasks: {done}/{len(subtasks)}, verification: {verdict}")


def update_todo_fields(target, args):
    for field in ("text", "status", "note", "owner"):
        value = getattr(args, field, None)
        if value is not None:
            target[field] = value


def stream_todo(args, roster, cur):
    """Record a task's scope, progress and the PR revision used to verify it under the roster lock."""
    todos = cur.setdefault("todos", [])
    action = args.tcmd
    if action == "list":
        print("\n".join(todo_line(item) for item in todos) or f"no todos in {args.name}")
        return 0
    item = None
    if action != "add":
        item = next((t for t in todos if t["id"] == args.id), None)
        if item is None:
            print(f"no todo {args.id} in {args.name}")
            return 3

    text = getattr(args, "text", None)
    if text is not None and not text.strip():
        print("--text cannot be blank")
        return 2
    if action in ("add", "set") and (len(text or "") > 140 or len(getattr(args, "note", "") or "") > 140):
        print("todo --text and --note must be at most 140 characters")
        return 2
    owner = getattr(args, "owner", None)
    if owner and not any(m["name"] == owner for m in roster["members"].get(args.coordinator, [])):
        print(f"{owner} is not a member of {args.coordinator}")
        return 3
    t_now = now().isoformat()
    if action == "add":
        item = {"id": max((t["id"] for t in todos), default=0) + 1, "text": text, "status": "open"}
        if owner:
            item["owner"] = owner
        todos.append(item)
    requirements = item.setdefault("requirements", [])
    subtasks = item.setdefault("subtasks", [])
    item.setdefault("verification", unverified_todo())
    scope_changed = False
    if action == "show":
        print(json.dumps(item, indent=2, ensure_ascii=False))
        return 0
    if action == "set":
        if args.status == "blocked" and not (args.note if args.note is not None else item.get("note", "")).strip():
            print("blocked needs --note with the reason")
            return 2
        scope_changed = text is not None and text != item["text"]
        update_todo_fields(item, args)
    elif action == "req":
        if args.operation == "add":
            if text in requirements:
                print(f"requirement already recorded on todo {args.id}")
                return 0
            requirements.append(text)
        else:
            if text not in requirements:
                print(f"no matching requirement on todo {args.id}")
                return 3
            requirements.remove(text)
        scope_changed = True
    elif action == "sub":
        if args.operation == "add":
            sub_id = max((sub["id"] for sub in subtasks), default=0) + 1
            sub = {"id": sub_id, "status": "todo"}
            subtasks.append(sub)
            scope_changed = True
        else:
            sub = next((sub for sub in subtasks if sub["id"] == args.sub_id), None)
            if sub is None:
                print(f"no subtask {args.sub_id} on todo {args.id}")
                return 3
            scope_changed = text is not None and text != sub["text"]
            if all(getattr(args, field) is None for field in ("text", "status", "note")):
                print("sub set needs --text, --status or --note")
                return 2
        update_todo_fields(sub, args)
    elif action == "verify":
        if args.pr < 1 or not re.fullmatch(r"[0-9a-fA-F]{40}", args.sha) or not args.note.strip():
            print("verification needs a positive PR number, full 40-character commit SHA and nonblank summary")
            return 2
        item["verification"] = {"status": args.status, "pr": args.pr, "sha": args.sha.lower(),
                                "summary": args.note, "verifiedAt": t_now}
    if scope_changed:
        item["verification"] = unverified_todo()
    item["updatedAt"] = cur["todoAt"] = t_now
    cur.pop("checkinAt", None)  # progress answers the check-in
    save_roster(roster)
    log(f"stream todo {action} {args.name} {item['id']} {item['status']} by={args.coordinator}")
    print(f"{args.name} {todo_line(item)}")
    return 0


def stream_stale(args, roster):
    """C's open streams whose todo list is missing, finished, or has not moved for --minutes. A CHECK-IN is
    recorded (checkinAt) so the next round says NO-ANSWER instead of repeating it."""
    me, cutoff = args.coordinator, dt.timedelta(minutes=args.minutes)
    members = roster["members"].get(me, [])
    rows, changed, empty = [], False, []
    for slug, cur in sorted(roster["streams"].items()):
        if cur.get("coordinator") != me or cur.get("status") == "closed":
            continue
        crew = [m for m in members if m.get("stream") == slug and m.get("status") not in ("done", "idle")]
        if crew and all(m.get("status") == "paused" for m in crew):
            continue  # a PAUSE means no work: its silence is expected
        seen = [dt.datetime.fromisoformat(x) for m in crew for x in [m.get("updatedAt") or m.get("joinedAt")] if x]
        work = f"members last update {int((now() - max(seen)).total_seconds() // 60)} min ago" if seen else "no members"
        todos = cur.get("todos") or []
        live_todos = [t for t in todos if t["status"] in ("open", "doing")]
        if not crew and not live_todos:
            empty.append(slug)  # no member works on it and nothing is left on its list
            continue
        if not todos:
            rows.append(f"NO-LIST {slug}: no todos; add them: stream todo add --name {slug} --text ... ({work})")
            continue
        if not live_todos:
            blocked = [t for t in todos if t["status"] == "blocked"]
            if not blocked:
                rows.append(f"DONE-LIST {slug}: every todo done: stream close --name {slug}, or add the next todos")
            continue  # only blocked todos: each has its reason; nothing to chase
        since = dt.datetime.fromisoformat(cur.get("todoAt") or cur.get("createdAt"))
        idle = int((now() - since).total_seconds() // 60)
        if now() - since < cutoff:
            continue
        owners = sorted({t.get("owner") for t in live_todos if t.get("owner")}) or [m["name"] for m in crew]
        items = "; ".join(f"{t['id']}. {t['text'][:60]}" for t in live_todos[:3]) + (" ..." if len(live_todos) > 3 else "")
        checkin = cur.get("checkinAt")
        if checkin:
            if now() - dt.datetime.fromisoformat(checkin) >= cutoff:
                rows.append(f"NO-ANSWER {slug}: checked in at {checkin[:16]}Z, no todo progress since ({idle} min, {work}): "
                            f"tell the user; open: {items}")
            continue
        cur["checkinAt"], changed = now().isoformat(), True
        rows.append(f"CHECK-IN {slug}: no todo progress for {idle} min ({work}): send a STATUS request to "
                    f"{', '.join(owners) or 'the user (no members)'} about: {items}; update the list from the replies")
    if empty:
        rows.append(f"NO-MEMBERS {len(empty)} open streams with no active member and no open todo: close each "
                    f"(stream close --name S) or enroll its work: {', '.join(empty)}")
    if changed:
        save_roster(roster)
    print("\n".join(rows) if rows else "ok")
    return 0


def round_streams(me, minutes):
    with captured() as buf:
        code = main(["stream", "stale", "--minutes", str(minutes)])
    print(buf.getvalue().rstrip())
    return code


def session_link(tool, session_id):
    """Deep link for a cloud-provider task or tool session."""
    if not session_id:
        return None
    if tool in CLOUD_PROVIDERS:
        return cloud_adapter(tool).session_link(session_id)
    return None


def github_repo(worktree):
    """owner/repo of the worktree's GitHub origin remote, or None."""
    out = subprocess.run(["git", "-C", os.path.expanduser(worktree), "remote", "get-url", "origin"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    hit = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", out.stdout.strip()) if out.returncode == 0 else None
    return hit.group(1) if hit else None


# ---------------------------------------------------------------- broadcast


def broadcast(sender, message, members=False):
    """Inbox record, then direct delivery to every live peer coordinator (say without --to).
    With members, also to every live member of a live coordinator, so no coordinator relays it."""
    say(sender, message)
    roster = load_roster()
    text = f"[{sender} via coordinator.py] {message}"
    for n, c in roster["coordinators"].items():
        if n != sender and live(c) and not asleep(c):
            print(deliver(n, c.get("tool"), c.get("sessionId"), text))
    if not members:
        return
    for coord, mlist in roster["members"].items():
        if not live(roster["coordinators"].get(coord)) or asleep(roster["coordinators"].get(coord)):
            continue
        for m in mlist:
            if m.get("status") != "done":
                print(deliver(m["name"], m.get("tool"), m.get("sessionId"), text))


# ---------------------------------------------------------------- memory


def reason_field(reason):
    return f" reason={json.dumps(reason)}" if reason else ""


# ---------------------------------------------------------------- rules (Markdown rulebooks)


def rulebook_title(scope, key, archive=False):
    base = {"fleet": "Fleet Rules", "machine": "Machine Rules"}.get(scope, f"Project Rules ({key})")
    return f"{base} (Archive)" if archive else base


def merge_rule_lists(active, archived, inc_active, inc_archived):
    """Merge incoming active + archived rules by id and updated timestamp; tombstones win when newer."""
    validate_rulebook(inc_active)
    validate_rulebook(inc_archived)
    best = {}
    for bucket, items in (("active", active), ("archived", archived)):
        for r in items:
            best[r["id"]] = (bucket, dict(r))
    changed_active = 0
    changed_archived = 0
    for bucket, items in (("active", inc_active), ("archived", inc_archived)):
        for r in items:
            rid = r["id"]
            inc_t = rule_timestamp(r["updated"])
            cur = best.get(rid)
            if cur is not None:
                cur_t = rule_timestamp(cur[1]["updated"])
                if inc_t <= cur_t:
                    continue
            best[rid] = (bucket, dict(r))
            if bucket == "active":
                changed_active += 1
            else:
                changed_archived += 1
    new_active = [r for b, r in best.values() if b == "active"]
    new_archived = [r for b, r in best.values() if b == "archived"]
    return new_active, new_archived, changed_active, changed_archived


def rules_sync_cmd(args):
    try:
        if args.rucmd == "import":
            if args.file:
                with open(args.file, encoding="utf-8") as f:
                    payload = json.load(f)
            else:
                payload = json.load(sys.stdin)
        lock()
        try:
            if args.rucmd == "export":
                scope = args.scope or ("all" if args.project_root else "fleet")
                if scope in ("project", "all") and not args.project_root:
                    raise ValueError("project rules need --project-root")
                payload = {"version": 2}
                scopes = ["fleet"] + (["project"] if scope == "all" else []) if scope in ("fleet", "all") else [scope]
                if getattr(args, "include_machine", False) and "machine" not in scopes:
                    scopes.append("machine")
                for sc in scopes:
                    p_act, _ = rules_path(sc, args.project_root if sc == "project" else None)
                    p_arc, _ = rules_path(sc, args.project_root if sc == "project" else None, archive=True)
                    payload[sc] = load_rulebook(p_act, strict=True)
                    payload[f"{sc}Archive"] = load_rulebook(p_arc, strict=True)
                print(json.dumps(payload, indent=2))
                return 0
            # import
            if (not isinstance(payload, dict) or payload.get("version") != 2
                    or not {"fleet", "machine", "project"}.intersection(payload)):
                raise ValueError("expected a version 2 rules export")
            if "project" in payload and not args.project_root:
                raise ValueError("supply --project-root for project rules import")
            writes = []
            tot_act = 0
            tot_arc = 0
            for sc in ("fleet", "machine", "project"):
                if sc not in payload and f"{sc}Archive" not in payload:
                    continue
                if sc == "machine" and not getattr(args, "include_machine", False):
                    continue
                inc_act = payload.get(sc) or []
                inc_arc = payload.get(f"{sc}Archive") or []
                p_act, key = rules_path(sc, args.project_root if sc == "project" else None)
                p_arc, _ = rules_path(sc, args.project_root if sc == "project" else None, archive=True)
                cur_act = load_rulebook(p_act)
                cur_arc = load_rulebook(p_arc)
                new_act, new_arc, ca, cr = merge_rule_lists(cur_act, cur_arc, inc_act, inc_arc)
                validate_rulebook(new_act)
                validate_rulebook(new_arc)
                if ca or cr:
                    writes.append((p_act, rulebook_title(sc, key), new_act))
                    if new_arc:
                        writes.append((p_arc, rulebook_title(sc, key, archive=True), new_arc))
                    tot_act += ca
                    tot_arc += cr
            for p, title, items in writes:
                write_rulebook(p, title, items)
            rev = rules_revision(args.project_root)
            if tot_act or tot_arc:
                note(args.by, f"Imported {tot_act} active rules and {tot_arc} archived tombstones (rules-rev {rev})")
                log(f"rules import active={tot_act} archived={tot_arc} rev={rev} by={args.by}")
            print(f"Imported {tot_act} active rules, {tot_arc} archived tombstones (rules-rev {rev}).")
            return 0
        finally:
            unlock()
    except (OSError, ValueError, OverflowError) as exc:
        print(f"rules {args.rucmd}: {exc}", file=sys.stderr)
        return 2


def rules_cmd(args):
    """add, update, supersede, retire on Markdown rulebooks (fleet, machine, project)."""
    try:
        p_act, key = rules_path(args.scope, getattr(args, "project_root", None))
        p_arc, _ = rules_path(args.scope, getattr(args, "project_root", None), archive=True)
    except ValueError as exc:
        print(f"rules {args.rucmd}: {exc}", file=sys.stderr)
        return 2
    lock()
    try:
        active = load_rulebook(p_act)
        archived = load_rulebook(p_arc)
        ts = dt.datetime.now(dt.timezone.utc).isoformat()
        scope_label = args.scope if args.scope != "project" else f"project:{key}"
        if args.rucmd == "add":
            if any(r["id"] == args.id for r in active):
                print(f"rule {args.id} already exists in {scope_label}", file=sys.stderr)
                return 3
            rule = {
                "id": args.id,
                "title": args.title.strip(),
                "category": (args.category or "General").strip(),
                "status": "active",
                "applies": parse_applies(args.applies),
                "updated": ts,
                "by": args.by,
                "body": args.body.strip(),
            }
            active.append(rule)
            write_rulebook(p_act, rulebook_title(args.scope, key), active)
            rev = rules_revision(getattr(args, "project_root", None))
            log(f"rules add {scope_label} {args.id} rev={rev} by={args.by}{reason_field(getattr(args, 'reason', None))}")
            note(args.by, f"rule [{args.id}] added to {scope_label} (rev {rev}): {rule['title']}")
            announce(args.by, f"RULES {scope_label} [{args.id}] added (rev {rev}) by {args.by}: {rule['title']}", members=True)
            print(f"{args.id} (rev {rev})")
            return 0
        if args.rucmd == "update":
            rule = next((r for r in active if r["id"] == args.id), None)
            if rule is None:
                print(f"no active rule {args.id} in {scope_label}", file=sys.stderr)
                return 3
            if args.title:
                rule["title"] = args.title.strip()
            if args.category:
                rule["category"] = args.category.strip()
            if args.body:
                rule["body"] = args.body.strip()
            if args.applies:
                rule["applies"] = parse_applies(args.applies)
            rule["updated"] = ts
            rule["by"] = args.by
            write_rulebook(p_act, rulebook_title(args.scope, key), active)
            rev = rules_revision(getattr(args, "project_root", None))
            log(f"rules update {scope_label} {args.id} rev={rev} by={args.by}{reason_field(getattr(args, 'reason', None))}")
            note(args.by, f"rule [{args.id}] updated in {scope_label} (rev {rev}): {rule['title']}")
            announce(args.by, f"RULES {scope_label} [{args.id}] updated (rev {rev}) by {args.by}: {rule['title']}", members=True)
            print(f"{args.id} (rev {rev})")
            return 0
        if args.rucmd == "supersede":
            old = next((r for r in active if r["id"] == args.old), None)
            if old is None:
                print(f"no active rule {args.old} in {scope_label}", file=sys.stderr)
                return 3
            if any(r["id"] == args.new for r in active):
                print(f"rule {args.new} already exists in {scope_label}", file=sys.stderr)
                return 3
            active.remove(old)
            old_arc = dict(old, status=f"superseded-by:{args.new}", updated=ts, by=args.by)
            old_arc["superseded-by"] = args.new
            if args.reason:
                old_arc["reason"] = args.reason.strip()
            archived = [r for r in archived if r["id"] != old["id"]] + [old_arc]
            new_rule = {
                "id": args.new,
                "title": args.title.strip(),
                "category": (args.category or old.get("category") or "General").strip(),
                "status": "active",
                "applies": parse_applies(args.applies or old.get("applies", "all")),
                "updated": ts,
                "by": args.by,
                "supersedes": args.old,
                "body": args.body.strip(),
            }
            active.append(new_rule)
            write_rulebook(p_act, rulebook_title(args.scope, key), active)
            write_rulebook(p_arc, rulebook_title(args.scope, key, archive=True), archived)
            rev = rules_revision(getattr(args, "project_root", None))
            log(f"rules supersede {scope_label} {args.old}->{args.new} rev={rev} by={args.by}{reason_field(args.reason)}")
            note(args.by, f"rule [{args.old}] superseded by [{args.new}] in {scope_label} (rev {rev}): {new_rule['title']}")
            announce(args.by, f"RULES {scope_label} [{args.old}] superseded by [{args.new}] (rev {rev}) by {args.by}: {new_rule['title']}", members=True)
            print(f"{args.new} supersedes {args.old} (rev {rev})")
            return 0
        if args.rucmd == "retire":
            old = next((r for r in active if r["id"] == args.id), None)
            if old is None:
                print(f"no active rule {args.id} in {scope_label}", file=sys.stderr)
                return 3
            active.remove(old)
            old_arc = dict(old, status="retired", updated=ts, by=args.by)
            if args.reason:
                old_arc["reason"] = args.reason.strip()
            archived = [r for r in archived if r["id"] != old["id"]] + [old_arc]
            write_rulebook(p_act, rulebook_title(args.scope, key), active)
            write_rulebook(p_arc, rulebook_title(args.scope, key, archive=True), archived)
            rev = rules_revision(getattr(args, "project_root", None))
            log(f"rules retire {scope_label} {args.id} rev={rev} by={args.by}{reason_field(args.reason)}")
            note(args.by, f"rule [{args.id}] retired from {scope_label} (rev {rev})" + (f" ({args.reason})" if args.reason else ""))
            announce(args.by, f"RULES {scope_label} [{args.id}] retired (rev {rev}) by {args.by}", members=True)
            print(f"retired {args.id} (rev {rev})")
            return 0
        return 2
    except (OSError, ValueError) as exc:
        print(f"rules {args.rucmd}: {exc}", file=sys.stderr)
        return 2
    finally:
        unlock()


def prs_cmd(args):
    """Open PRs on the machine whose changed files match --path: the PRs of members (with
    their repo), of prs-<C>.txt watch lists, and of coordinators (with --repo). One gh
    call per PR, eight at a time. Exit 3 when none matches."""
    import fnmatch
    from concurrent.futures import ThreadPoolExecutor
    roster = load_roster()
    owners = {}
    for coord, members in roster["members"].items():
        for m in members:
            for n in m.get("prs", []) if m.get("repo") else []:
                owners.setdefault((m["repo"], n), []).append(f"{coord}/{m['name']}")
    for path in sorted(p for p in os.listdir(DIR) if p.startswith("prs-") and p.endswith(".txt")):
        for raw in open(os.path.join(DIR, path)).read().splitlines():
            repo, _, n = (raw.split() or [""])[0].rpartition("#")
            if repo and n.isdigit():
                owners.setdefault((repo, int(n)), []).append(path[4:-4])
    known = {n for _, n in owners}
    for coord, c in roster["coordinators"].items():
        for n in c.get("prs", []) if args.repo else []:
            if n not in known:
                owners.setdefault((args.repo, n), []).append(coord)
    refs = [r for r in owners if not args.repo or r[0] == args.repo]

    def hit(path):
        return any(fnmatch.fnmatch(path, g) or path.startswith(g.rstrip("/") + "/") for g in args.path)

    def view(ref):
        r = subprocess.run(["gh", "pr", "view", str(ref[1]), "--repo", ref[0], "--json", "state,title,files"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return ref, None, " ".join(r.stderr.split())[:120]
        d = json.loads(r.stdout)
        return ref, d, [f["path"] for f in d.get("files", []) if hit(f["path"])]
    found = 0
    with ThreadPoolExecutor(8) as pool:
        for (repo, n), d, files in pool.map(view, refs):
            if d is None:
                print(f"{repo}#{n} error {files}", file=sys.stderr)
            elif d["state"] == "OPEN" and files:
                found += 1
                print(f"{repo}#{n} ({', '.join(dict.fromkeys(owners[(repo, n)]))}) {d['title'][:70]}")
                for f in files[:10]:
                    print(f"  {f}")
                if len(files) > 10:
                    print(f"  ... {len(files) - 10} more")
    if not found:
        print(f"no open PR among {len(refs)} touches {' '.join(args.path)}")
    return 0 if found else 3


def gh_get(path):
    """(JSON body, error) of a REST GET on api.github.com."""
    status, _, body = gh_http(f"https://api.github.com/{path}")
    if status != 200:
        return None, http_error(status, body)
    try:
        return json.loads(body), None
    except ValueError:
        return None, "bad JSON from GitHub"


def resolve_tag(repo, tag):
    """(tag name, full commit SHA, error) for a tag, or for the latest release with tag "latest". An annotated
    tag resolves to its commit."""
    if tag == "latest":
        rel, err = gh_get(f"repos/{repo}/releases/latest")
        if err:
            return None, None, f"latest release: {err}"
        tag = rel["tag_name"]
    c, err = gh_get(f"repos/{repo}/commits/{urllib.parse.quote(tag, safe='')}")
    if err:
        return tag, None, f"tag {tag}: {err}"
    return tag, c["sha"], None


def release_carries_cmd(args):
    """Whether the tag (default: the latest release) carries each PR's merge commit, by full-SHA ancestry
    (one compare per PR). Read-only. Exit 0 when every PR is carried, 1 when one is not, 2 on an error."""
    try:
        refs = pr_refs_for(args.pr, args.repo)
    except ValueError as e:
        print(e)
        return 2
    repos = {r for r, _ in refs}
    if len(repos) != 1:
        print("release carries takes the PRs of one repo; give --repo or owner/repo#N")
        return 2
    repo = repos.pop()
    tag, sha, err = resolve_tag(repo, args.tag)
    if err:
        print(err)
        return 2
    print(f"{repo} {tag} = {sha}")
    worst = 0
    for (r, n), d in pr_digests(refs).items():
        if "error" in d:
            print(f"#{n} error {d['error']}")
            worst = 2
            continue
        if d["state"] != "MERGED" or not d["mergeCommit"]:
            print(f"#{n} carried=no ({d['state']}, not merged)")
            worst = max(worst, 1)
            continue
        cmp, err = gh_get(f"repos/{repo}/compare/{d['mergeCommit']}...{sha}")
        if err:
            print(f"#{n} merge={d['mergeCommit']} error {err}")
            worst = 2
            continue
        carried = cmp.get("status") in ("ahead", "identical")
        print(f"#{n} carried={'yes' if carried else 'no'} merge={d['mergeCommit']} ({cmp.get('status')}"
              + (f", tag is {cmp.get('ahead_by')} ahead" if carried else f", {cmp.get('behind_by')} commits missing") + ")")
        if not carried:
            worst = max(worst, 1)
    return worst


def release_state(repo, workflow, runs=3):
    """The latest release and the newest runs of the release workflow, with any run still going. Read-only;
    whether a checkpoint is still pending in prod is not visible on GitHub, so this does not say it."""
    lines, failed = [], False
    rel, err = gh_get(f"repos/{repo}/releases/latest")
    if err:
        lines.append(f"latest release: {err}")
        failed = True
    else:
        tag, sha, err = resolve_tag(repo, rel["tag_name"])
        lines.append(f"latest release {tag} = {sha or err} published {rel.get('published_at')}")
    if workflow:
        data, err = gh_get(f"repos/{repo}/actions/workflows/{urllib.parse.quote(workflow, safe='')}/runs?per_page={runs}")
        if err:
            lines.append(f"workflow {workflow}: {err}")
            failed = True
        else:
            going = [r for r in data.get("workflow_runs") or [] if r.get("status") != "completed"]
            for r in data.get("workflow_runs") or []:
                lines.append(f"run {r['id']} {r.get('status')}{'/' + r['conclusion'] if r.get('conclusion') else ''} "
                             f"sha={r.get('head_sha')} created={r.get('created_at')} — {(r.get('display_title') or '')[:90]}")
            lines.append(f"{len(going)} run(s) still going" if going else "no run going")
    print("\n".join(lines))
    return 1 if failed else 0


def release_cmd(args):
    if args.rcmd == "carries":
        return release_carries_cmd(args)
    return release_state(args.repo, args.workflow, args.runs)


ROUND_TIMEOUT_S = 60  # per section of round; gh and the state lock have hung under host load


def timed(fn, timeout):
    """(output, code) of fn() run in a thread for at most timeout seconds; output is what it printed.
    A section that does not finish is left to run out on its own and reported as timed out."""
    box, ctx = {}, dict(RUN.__dict__)

    def work():
        RUN.__dict__.update(ctx)
        try:
            with captured() as buf:
                try:
                    box["code"] = fn()
                except SystemExit as e:
                    box["code"] = e.code if isinstance(e.code, int) else 1
                    if isinstance(e.code, str):
                        print(e.code)
            box["out"] = buf.getvalue()
        except BaseException as e:  # the round reports it and goes on
            box["out"], box["code"] = f"failed: {e!r}", 1
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return f"timed out after {timeout} s", 124
    return box.get("out", "").rstrip(), box.get("code") or 0


def round_leases(me):
    """C's leases: held (with minutes left or EXPIRED), queued (ready or on hold, with position), the head
    of each class and the budget."""
    state, machine = load(), load_machine()
    state["budget"] = budget(state, machine)
    t, lines = now(), []
    for c in class_names(machine):
        for h in state[c]:
            if h["coordinator"] != me:
                continue
            left = int((dt.datetime.fromisoformat(h["expiresAt"]) - t).total_seconds() // 60)
            told = f", holder told at {h['toldAt'][11:16]}Z" if left < 0 and h.get("toldFor") == h["expiresAt"] else ""
            lines.append(f"{c} held {h['id']} " + (f"EXPIRED {-left} min ago{told}" if left < 0 else f"{left} min left")
                         + (f" resource={h['resource']}" if h.get("resource") else "") + f" — {h['holder'][:60]}")
        ready = [q for q in state["queue"][c] if not q.get("hold")]
        first = queue_head(state["queue"][c])
        for q in state["queue"][c]:
            if q["coordinator"] != me:
                continue
            where = f"ready #{ready.index(q) + 1}" if q in ready else ("review" if q.get("review") else "on hold")
            mark = " HEAD" if first is q else f" STALLED ({q['stall']['reason']})" if stalled(q) else ""
            lines.append(f"{c} queued {q['id']} {where}{mark} — {q['holder'][:60]}")
        if first and first["coordinator"] != me:
            lines.append(f"{c} head {first['id']} ({first['coordinator']})")
    b = state["budget"]
    lines.append(f"budget {b['freeGiB']} of {b['limitGiB']} GiB free · {b['freeCpus']} of {b['limitCpus']} cores free")
    print("\n".join(lines))
    return 0


def round_inbox(me, since):
    """Messages to me or to all since the last round, oldest first; at most 30."""
    rows = []
    try:
        lines = open(INBOX).read().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("to") not in (me, None, "all") or rec.get("from") == me or (since and rec.get("at", "") <= since):
            continue
        rows.append(f"{rec['at'][:19]}Z {rec.get('from')}: {' '.join(str(rec.get('message', '')).split())[:300]}")
    if len(rows) > 30:
        print(f"... {len(rows) - 30} older lines; coordinator.py inbox --to {me} --since {since or '1d'}")
    print("\n".join(rows[-30:]) if rows else "no new messages")
    return 0


def live_refs(me, hours):
    """The PR refs a round with --open shows: C's own (register or heartbeat --pr) and those of its members
    that are active or pending and updated within hours. A bare number takes the repo pr_refs gives it."""
    roster, cutoff = load_roster(), now() - dt.timedelta(hours=hours)
    nums = set((roster["coordinators"].get(me) or {}).get("prs") or [])
    named = set()
    for m in roster["members"].get(me, []):
        last = m.get("updatedAt") or m.get("joinedAt") or m.get("enrolledAt")
        if m.get("status", "active") in ("active", "pending") and last and dt.datetime.fromisoformat(last) >= cutoff:
            named |= {f"{m['repo']}#{n}" for n in m.get("prs") or [] if m.get("repo")}
            nums |= set(m.get("prs") or []) if not m.get("repo") else set()
    return named, nums


def round_prs(me, open_only=False, hours=24):
    """The digest of C's PRs (its own, its watch list and its members'), open ones first. open_only shows only
    C's own PRs and those of members active within hours, and skips the PRs that the poller last saw merged or
    closed, before any request; it counts what it leaves out."""
    refs, cache = [], (read_json(PRS_STATE) or {}).get("prs") or {} if open_only else {}
    named, nums = live_refs(me, hours) if open_only else (set(), set())
    skipped = 0
    for ref in sorted(coordinator_prs(me)):
        if open_only and ref not in named and int(ref.rpartition("#")[2]) not in nums:
            skipped += 1
            continue
        if (cache.get(ref) or {}).get("state") in ("MERGED", "CLOSED"):
            continue
        r, _, n = ref.rpartition("#")
        refs.append((r, int(n)))
    tail = f"({skipped} PRs of the watch list or of members paused, done or silent {hours:g} h or more not shown)" if skipped else ""
    if not refs:
        print("\n".join(x for x in ("no PRs", tail) if x))
        return 0
    got = pr_digests(refs)
    rows = sorted((d for d in got.values() if not open_only or d.get("state") in (None, "OPEN")),
                  key=lambda d: (d.get("state") != "OPEN", d["ref"]))
    print("\n".join([f"{d['ref']} error {d['error']}" if "error" in d else digest_line(d) for d in rows] + ([tail] if tail else [])))
    return 0


def drop_paused(me, rows):
    """rows without the lines of C's paused members (a PAUSE means no work, so their silence is expected),
    and a count line in their place."""
    paused = {m["name"] for m in load_roster()["members"].get(me, []) if m.get("status") == "paused"}
    kept = [r for r in rows if not any(r.startswith(f"{n} ") or r.startswith(f"STALE {n}:") or r.startswith(f"NOT-CHECKED {n}:")
                                       or r.startswith(f"IDLE-WITH-WORK {n}:") for n in paused)]
    if len(kept) < len(rows):
        kept.append(f"({len(rows) - len(kept)} lines of paused members not shown: --active-only)")
    return kept


def round_stale(minutes, max_hours=None, me=None):
    """member stale; with max_hours, only members silent for less than that (a longer silence is parked work);
    with me, without C's paused members (round --active-only)."""
    with captured() as buf:
        code = main(["member", "stale", "--minutes", str(minutes)])
    rows = buf.getvalue().splitlines()
    if me:
        rows = drop_paused(me, rows)
    if max_hours is not None:
        def age(line):
            m = re.search(r"last update (\d+) min ago", line)
            return int(m.group(1)) if m else 0
        kept = [r for r in rows if age(r) < max_hours * 60]
        if len(kept) < len(rows):
            kept.append(f"({len(rows) - len(kept)} silent over {max_hours:g} h not shown)")
        rows = kept
    print("\n".join(rows))
    return code


SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def app_sessions():
    """The live Claude sessions on this machine, {sessionId: record with name, cwd, status (busy or idle) and
    pid}, from `claude agents --json`. None when it fails. Codex has no such listing."""
    try:
        out = subprocess.run(["claude", "agents", "--json"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL).stdout
        data = json.loads(out)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    rows = data if isinstance(data, list) else (data.get("agents") or []) if isinstance(data, dict) else []
    return {a["sessionId"]: a for a in rows if isinstance(a, dict) and a.get("sessionId")}


def unfinished(m):
    """What member m has left: uncommitted or unpushed work in its worktree, and its open PRs (from the
    server's PR poller). [] when nothing is known to be left."""
    work, wt = [], m.get("worktree")
    if wt and os.path.isdir(wt):
        dirty = [x for x in run(["git", "-C", wt, "status", "--porcelain"]).splitlines() if x.strip()]
        if dirty:
            work.append(f"{len(dirty)} uncommitted paths")
        ahead = run(["git", "-C", wt, "rev-list", "--count", "@{upstream}..HEAD"]).strip()
        if ahead.isdigit() and int(ahead):
            work.append(f"{ahead} unpushed commits")
    prs = (read_json(PRS_STATE) or {}).get("prs") or {}
    for n in m.get("prs") or []:
        rec = prs.get(f"{m.get('repo')}#{n}") or {}
        if rec.get("state") == "OPEN":
            work.append(f"PR #{n} open")
    return work


def session_report(me, send=False):
    """Lines that compare the roster with the app's live sessions (app_sessions): STALE (a member's session is
    not running, with any untracked live session in its worktree as the likely new id), IDLE-WITH-WORK (the
    app shows an active member idle while unfinished() finds work: one resume message, delivered with send),
    and UNTRACKED (live sessions in no roster). Returns (lines, untracked) or (None, None) when the app's
    sessions cannot be read."""
    live = app_sessions()
    if live is None:
        return None, None
    roster = load_roster()
    known = {c.get("sessionId") for c in roster["coordinators"].values()}
    known |= {x.get("sessionId") for mlist in roster["members"].values() for x in mlist}
    lines = []
    for m in roster["members"].get(me, []):
        if m.get("status") in ("done", "idle"):
            continue
        if m.get("host") == "t3-code" or m.get("t3Thread"):  # the claude agents listing does not cover T3 Code threads
            lines.append(f"NOT-CHECKED {m['name']}: a T3 Code thread; check it with t3_thread_read "
                         f"{m.get('t3Thread') or '(find it with t3_thread_search)'}")
            continue
        if m.get("tool") != "claude":
            if m.get("tool") == "codex":
                lines.append(f"NOT-CHECKED {m['name']}: Codex has no session listing")
            continue
        sid = str(m.get("sessionId") or "")
        if not SESSION_ID.match(sid):  # an app id (local_...) or none: no listing has it, and no direct message reaches it
            lines.append(f"NOT-CHECKED {m['name']}: its recorded id {sid[:12] or '(none)'} is not a session id; "
                         f"ask it to send JOIN again (its JOIN carries the session id)")
            continue
        a = live.get(sid)
        if a is None:
            new = [x for x, rec in live.items() if x not in known and m.get("worktree")
                   and os.path.realpath(rec.get("cwd") or "") == os.path.realpath(m["worktree"])]
            lines.append(f"STALE {m['name']}: session {sid[:8]} is not running"
                         + (f"; the one untracked session in its worktree is {new[0]} "
                            f"(member update --name {m['name']} --session-id {new[0]})" if len(new) == 1 else ""))
            continue
        if a.get("status") == "idle" and m.get("status") in ("active", "pending"):
            work = unfinished(m)
            if work:
                msg = (f"STATUS? — {m['name']}: your session is idle with unfinished work ({'; '.join(work)}). "
                       f"Continue {m.get('task') or 'your task'}, or tell me what blocks you.")
                lines.append(f"IDLE-WITH-WORK {m['name']}: {'; '.join(work)}")
                lines.append("  " + (tell_member(me, me, m["name"], msg) if send else f"resume (sessions --send, or send it): {msg}"))
    untracked = [x for sid, x in live.items() if sid not in known]
    return lines, untracked


def sessions_cmd(args):
    lines, untracked = session_report(args.coordinator, args.send)
    if lines is None:
        print("claude agents --json failed: cannot read the app's sessions")
        return 1
    lines += [f"UNTRACKED {x['sessionId']} {x.get('status', '?')} {str(x.get('name') or '')[:40]} — {x.get('cwd')}" for x in untracked]
    print("\n".join(lines) if lines else "roster matches the app's sessions")
    return 0


def round_sessions(me, active_only=False):
    lines, untracked = session_report(me)
    if lines is None:
        print("claude agents --json failed")
        return 1
    if active_only:
        lines = drop_paused(me, lines)
    if untracked:
        lines.append(f"{len(untracked)} live sessions in no roster (coordinator.py sessions lists them)")
    print("\n".join(lines) if lines else "ok")
    return 0


def idle_worktrees(me):
    """Only this coordinator's idle members with an exclusively assigned worktree."""
    owners = {}
    for coord, members in load_roster()["members"].items():
        for member in members:
            if member.get("worktree") and member.get("status") != "done":
                path = os.path.realpath(member["worktree"])
                owners.setdefault(path, []).append((coord, member))
    return {path: rows[0][1]["name"] for path, rows in owners.items()
            if len(rows) == 1 and rows[0][0] == me and rows[0][1].get("status") == "idle"
            and not any(other.startswith(path + os.sep) for other in owners)}


def refresh_idle_worktrees(me, timeout):
    """Fast-forward parked worktrees. Fetch outside the roster lock, then recheck ownership."""
    fetched = {}
    failed = False
    deadline = time.monotonic() + timeout

    for path, member in idle_worktrees(me).items():
        def git(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            return subprocess.run(["git", "-C", path, *args], check=True, capture_output=True,
                                  text=True, errors="replace", timeout=remaining,
                                  env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).stdout.rstrip("\n")

        try:
            if os.path.realpath(git("rev-parse", "--show-toplevel")) != path:
                print(f"{member}: skipped (path is not a worktree root)")
                continue
            key, _ = project_key(path)
            base = load_project(key)["baseBranch"]
            if git("rev-parse", "--abbrev-ref", "HEAD") not in ("HEAD", base):
                print(f"{member}: skipped (task branch checked out)")
                continue
            remote = git("config", "--default", "origin", "--get", f"branch.{base}.remote")
            source = (key, remote, base)
            if source not in fetched:
                ref = f"refs/remotes/{remote}/{base}"
                git("fetch", "--no-tags", "--no-recurse-submodules", "--", remote, f"refs/heads/{base}:{ref}")
                fetched[source] = git("rev-parse", "--verify", ref + "^{commit}")
            target = fetched[source]
            lock()
            try:
                if idle_worktrees(me).get(path) != member or git("rev-parse", "HEAD") == target:
                    continue
                git_dir = Path(git("rev-parse", "--absolute-git-dir"))
                operations = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START",
                              "rebase-apply", "rebase-merge", "sequencer")
                if (git("rev-parse", "--abbrev-ref", "HEAD") not in ("HEAD", base)
                        or any((git_dir / op).exists() for op in operations)
                        or git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")):
                    print(f"{member}: skipped (worktree is busy or changed)")
                    continue
                git("merge-base", "--is-ancestor", "HEAD", target)
                git("merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", target)
                if git("rev-parse", "HEAD") != target:
                    print(f"{member}: HEAD did not reach {remote}/{base}")
                    failed = True
                else:
                    print(f"{member}: advanced to {remote}/{base} {target[:12]}")
            finally:
                unlock()
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.strip() or f"git {exc.cmd[3]} failed"
            if exc.cmd[3] == "merge-base" and exc.returncode == 1:
                detail = "HEAD has commits outside the fetched base; leaving it in place"
            print(f"{member}: {detail}")
            failed = True
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"{member}: {exc}")
            failed = True
    return int(failed)


def round_cmd(args):
    """One call per heartbeat round: heartbeat, C's leases, silent members, new inbox lines since the last
    round, open votes, the digest of C's PRs and the latest release run. Each section has its own timeout;
    one that hangs is reported and the round goes on. Exit 1 when a section failed or timed out."""
    me = args.coordinator
    path = os.path.join(DIR, "rounds", f"{me}.json")
    since = (read_json(path) or {}).get("at")
    started = now().isoformat()
    hb = ["heartbeat"] + (["--focus", args.focus] if args.focus else []) + (["--pr", *map(str, args.pr)] if args.pr else []) \
        + (["--status", args.status] if args.status else [])
    sections = [("heartbeat", lambda: main(hb)),
                ("roles", lambda: print("\n".join(role_lines(load_roster()["roles"])) or "no roles registered")),
                ("helpers", lambda: print("\n".join(helper_lines(load_roster()["helpers"])) or "no helpers registered")),
                (f"members silent {args.stale_minutes} min", lambda: round_stale(args.stale_minutes, args.open_hours if args.open else None,
                                                                                  me if args.active_only else None)),
                ("sessions", lambda: round_sessions(me, args.active_only)),
                (f"streams without todo progress {args.stream_minutes} min", lambda: round_streams(me, args.stream_minutes)),
                (f"inbox since {since[:19] + 'Z' if since else 'ever'}", lambda: round_inbox(me, since)),
                ("prs", lambda: round_prs(me, args.open, args.open_hours))]
    if args.release_repo:
        sections.append(("release", lambda: release_state(args.release_repo, args.release_workflow)))
    if args.refresh_idle_worktrees:
        sections.append(("idle worktrees", lambda: refresh_idle_worktrees(me, args.timeout)))
    worst, missed = 0, []
    version_warning()
    for label, fn in sections:
        out, code = timed(fn, args.timeout)
        print(f"== {label}{'' if not code else f' (exit {code})'}")
        if out:
            print(out)
        if code in (124,) or (code and label in ("heartbeat", "prs", "release", "idle worktrees")):
            worst = 1
            missed.append(f"{label} ({'timed out' if code == 124 else f'exit {code}'})")
    if missed:  # a long round hides a failed section in its middle
        print(f"ROUND INCOMPLETE — not checked: {', '.join(missed)}. Say so in your report and run it again next round.")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_json(path, {"at": started})
    return worst


JOIN_SEP = re.compile(r"\s+[—–]\s+|\s+--\s+")


MEMBER_LIVES = ("ephemeral", "long-running")  # the JOIN's last field: LEAVE when done, or stay and go idle
JOIN_FORMAT = "JOIN — name — tool id — worktree — task — PRs ... — phase — commands — parent P — ephemeral|long-running"


def join_gap(parts):
    """Which field a short JOIN most likely lacks, read from the end, where the fields have fixed forms."""
    if re.sub(r"\s+", "-", parts[-1].lower()) not in MEMBER_LIVES:
        return "the last field (ephemeral or long-running) is missing"
    if not parts[-2].lower().startswith("parent"):
        return "the field before the last (parent <name|none>) is missing"
    prs = next((i for i in range(len(parts) - 3, 0, -1) if re.match(r"(?i)prs?\b", parts[i])), None)
    if prs is None:
        return "the PRs field (PRs <n ...|none>) is missing"
    if prs < 5:
        return "a field before PRs is missing (name, tool and session id, worktree, task)"
    return "a field between PRs and parent is missing (phase, then planned heavy commands; write none when there are none)"


def parse_join(text):
    """The fields of a JOIN line (puppet skill, section 2): name, tool, sessionId, worktree, task, prs, base,
    phase, commands, parent, life (ephemeral or long-running). Fields are split on " — "; a task with a dash in it keeps it, because the
    fields after the task are counted from the end. Raises ValueError on a line that is not a JOIN."""
    parts = [p.strip() for p in JOIN_SEP.split(text.strip())]
    if parts[0].upper() == "SCOUT JOIN":
        return parse_scout_join(parts)
    if parts[0].upper() != "JOIN":
        raise ValueError(f"not a JOIN line: {JOIN_FORMAT}")
    if len(parts) < 10:
        raise ValueError(f"the JOIN has {len(parts)} fields, at least 10 are needed; {join_gap(parts)}: {JOIN_FORMAT}")
    tool, _, sid = parts[2].partition(" ")
    if tool not in MEMBER_TOOLS:
        raise ValueError(f"unknown tool {tool!r}; known: {', '.join(MEMBER_TOOLS)}")
    life = re.sub(r"\s+", "-", parts[-1].lower())
    if life not in MEMBER_LIVES:
        raise ValueError(f"the last field must be ephemeral or long-running: {JOIN_FORMAT}")
    prs_field, parent = parts[-5], parts[-2]
    if not re.match(r"(?i)prs?\b", prs_field) or not parent.lower().startswith("parent"):
        raise ValueError(f"the fifth field from the end must be PRs ... and the one before the last parent <name|none>: {JOIN_FORMAT}")
    base = re.search(r"\(base ([^)\s]+)\)", prs_field)
    pr_list = re.sub(r"\(base [^)]*\)", "", prs_field)
    prs = []
    if not re.match(r"(?i)prs?\s+none\b", pr_list):
        numbers = map(int, re.findall(r"#?\b(\d+)\b", pr_list))
        prs = [number for number in numbers if number > 0]
    parent = parent.split(None, 1)[1].strip() if len(parent.split()) > 1 else "none"
    return {"name": parts[1], "tool": tool, "sessionId": sid.strip(), "worktree": parts[3].split()[0],
            "task": " — ".join(parts[4:-5]), "prs": prs, "base": base.group(1) if base else None,
            "phase": parts[-4], "commands": parts[-3], "parent": None if parent.lower() == "none" else parent, "life": life}


def parse_scout_join(parts):
    """The fields of a SCOUT JOIN line (scout skill, section 2): SCOUT JOIN — name — tool id — worktree|none —
    target class — targets — end condition|long-running — tick N min — parent P|none."""
    if len(parts) != 9:
        raise ValueError("not a SCOUT JOIN line: SCOUT JOIN — name — tool id — worktree|none — class — targets — "
                         "end|long-running — tick N min — parent P|none")
    tool, _, sid = parts[2].partition(" ")
    if tool not in MEMBER_TOOLS:
        raise ValueError(f"unknown tool {tool!r}; known: {', '.join(MEMBER_TOOLS)}")
    cls = parts[4].lower()
    if cls not in SCOUT_CLASSES:
        raise ValueError(f"unknown target class {parts[4]!r}; known: {', '.join(SCOUT_CLASSES)}")
    tick = re.match(r"(?i)tick\s+(\d+(?:\.\d+)?)\s*m", parts[7])
    if not tick:
        raise ValueError("the eighth field must be tick N min")
    parent = parts[8]
    if not parent.lower().startswith("parent"):
        raise ValueError("the last field must be parent <name|none>")
    parent = parent.split(None, 1)[1].strip() if len(parent.split()) > 1 else "none"
    end = parts[6].strip()
    wt = parts[3].split()[0]
    return {"role": "scout", "name": parts[1], "tool": tool, "sessionId": sid.strip(),
            "worktree": None if wt.lower() == "none" else wt, "targetClass": cls, "targets": parts[5],
            "end": None if end.lower() in ("long-running", "long running", "none") else end, "tick": float(tick.group(1)),
            "parent": None if parent.lower() == "none" else parent}


def join_cmd(args):
    """member add from a JOIN line, then the WELCOME text. --local is the Claude desktop session id (local_...)
    that the dashboard links to and SendMessage reaches; the JOIN carries the inner Claude Code id."""
    try:
        j = parse_join(args.text)
    except ValueError as e:
        print(e)
        return 2
    if j.get("role") == "scout":
        argv = ["member", "add", "--role", "scout", "--name", j["name"], "--tool", j["tool"], "--session-id", j["sessionId"],
                "--task", f"scout {j['targetClass']}: {j['targets']}", "--target-class", j["targetClass"],
                "--targets", j["targets"], "--tick", f"{j['tick']:g}", "--status", "active", "--kind", "ok"]
        argv += ["--worktree", j["worktree"]] if j["worktree"] else []
        argv += ["--end", j["end"]] if j["end"] else []
    else:
        argv = ["member", "add", "--name", j["name"], "--tool", j["tool"], "--session-id", j["sessionId"],
                "--worktree", j["worktree"], "--task", j["task"], "--phase", j["phase"][:60], "--status", "active",
                "--life", j["life"]]
        if j["prs"]:
            argv += ["--pr", *map(str, j["prs"])]
    if j["parent"]:
        argv += ["--parent", j["parent"]]
    if args.session is not None:
        argv += ["--session", args.session]
    elif args.local:
        link = session_link("claude", args.local)
        if not link:
            print("--local needs a Claude desktop session ID; use --session for a host link")
            return 2
        argv += ["--session", link]
    if args.repo:
        argv += ["--repo", args.repo]
    if args.dry_run:
        print(json.dumps(j, indent=1))
        print("would run: coordinator.py " + " ".join(json.dumps(a) if " " in a else a for a in argv))
        return 0
    code = main(argv)
    if code:
        return code
    if j.get("role") != "scout" and j["commands"].strip().lower() not in ("", "none", "none planned", "-"):
        print(f"heavy commands planned: {j['commands']}")
    return welcome_text(args.coordinator, j["name"], args.project_root)


def welcome_text(me, name, project_root=None):
    """Print the WELCOME for member name (references/protocol.md, "Welcome"): focus, task, PRs, the PR rules
    file, the machine and project rules from memory, and with leases on the lease addendum."""
    roster = load_roster()
    m = next((x for x in roster["members"].get(me, []) if x["name"] == name), None)
    if not m:
        print(f"{name} is not a member of {me}; member add it (or join --text) first")
        return 3
    c = roster["coordinators"].get(me) or {}
    root = project_root or (m.get("worktree") if m.get("worktree") and os.path.isdir(m["worktree"]) else None)
    prs = " ".join(f"#{n}" for n in m.get("prs") or []) or "none"
    scout = m.get("role") == "scout"
    if scout:
        lines = [f"WELCOME {name} — {me} coordinates {c.get('focus') or 'its stack'}. You are a scout for "
                 f"{m.get('targetClass')}: {m.get('targets') or '?'} (tick {m.get('tickMin', 15):g} min, until "
                 f"{m.get('end') or 'stopped: long-running'}).", "Follow the scout skill. You are read only.",
                 f"Write every tick with puppet.py scout tick --coordinator {me} --name {name}; it is how I see you.",
                 "Send me only ALERT, UPDATE, GAP and DONE, at most one message per tick (answer STATUS? only when I ask). "
                 "P0 goes to me (and to a Security Coordinator, if one runs). I acknowledge with a ledger note ACK <fingerprint>; "
                 "read it with puppet.py ledger --grep.",
                 "You hold no leases and no VMs, get no ACTIVE or PAUSE, and open no PRs. A read that needs a VM or a write "
                 "is a TASK REQUEST to me."]
    else:
        lines = [f"WELCOME {name} — {me} coordinates {c.get('focus') or 'its stack'}. "
                 f"You are a member for {m.get('task') or 'your task'} (PRs {prs}).", "Follow the puppet skill."]
        if m.get("life") == "long-running":
            lines.append("You are long-running: between tasks send IDLE — <name> — <what wakes you> (puppet skill, section 7), "
                         "and LEAVE only when the user tells you to.")
    if not scout and os.path.exists(os.path.join(DIR, "pr-rules.md")):
        lines.append(f"Shared PR rules: {os.path.join(DIR, 'pr-rules.md')}")
    for scope, label in ((None, "Machine workflow instructions"), (root, "Project workflow instructions")):
        if scope is None or root:
            wpath = workflow_path(scope)[0]
            if os.path.exists(wpath):
                lines.append(f"{label}: {wpath}")
    if rules_present(root):
        role_filter = "scout" if scout else "puppet"
        rev = rules_revision(root)
        lines.append(f"Rules revision: {rev} (re-read `puppet.py rules list --role {role_filter}` if `whoami` reports a newer rulesRev)")
        md_rules = all_active_rules(role=role_filter, project_root=root)
        if md_rules:
            lines.append("Active rules" + ("" if root else " (fleet + machine; give --project-root for project rules)") + ":")
            lines += [f"- [{r['id']}] ({sc}/{r.get('category', 'General')}) {r['title']}: {r['body']}" for sc, r in md_rules]
    full = "\n".join(lines)
    print(full)
    path = os.path.join(DIR, "welcome", f"{me}-{name}.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(full + "\n")
    short = f"WELCOME {name}: {me} recorded your {'SCOUT JOIN' if scout else 'JOIN'}. Read the full WELCOME at {path} before you work."
    say(me, short, name)
    print(f"\n== deliver: the WELCOME is saved at {path} and recorded in the inbox. A script cannot reach a member "
          f"session, so send this text now by its app route ({native_route(m)}):\n{short}")
    return 0


def welcome_cmd(args):
    return welcome_text(args.coordinator, args.name, args.project_root)


PR_DIGEST_GQL = """number state url headRefOid baseRefName isDraft mergeStateStatus reviewDecision mergedAt
  isInMergeQueue mergeQueueEntry {{ state position }} autoMergeRequest {{ enabledAt }} mergeCommit {{ oid }}
  reviewThreads(first: 100) {{ totalCount nodes {{ isResolved }} }}
  reviews(last: 30) {{ nodes {{ author {{ __typename login }} state commit {{ oid }} }} }}
  commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ {contexts} }} }} }} }}"""
PR_CONTEXTS_GQL = """contexts(first: 100{after}) {{ pageInfo {{ hasNextPage endCursor }} nodes {{
    __typename ... on CheckRun {{ name status conclusion startedAt isRequired(pullRequestNumber: {n}) }}
    ... on StatusContext {{ context state createdAt isRequired(pullRequestNumber: {n}) }} }} }}"""
PR_CONTEXT_PAGES = 10  # at most 1,000 check contexts per PR
CHECK_PASS = ("SUCCESS", "NEUTRAL", "SKIPPED")


def gql(query, owner, name):
    """(repository data, error) for one GraphQL query over $o/$n."""
    status, _, body = gh_http("https://api.github.com/graphql", {"query": query, "variables": {"o": owner, "n": name}})
    if status != 200:
        return None, http_error(status, body)
    try:
        data = json.loads(body)
    except ValueError:
        return None, "bad GraphQL response"
    repo_data = (data.get("data") or {}).get("repository")
    if not repo_data and data.get("errors"):
        return None, " ".join(str(data["errors"][0].get("message", "GraphQL error")).split())[:200]
    return repo_data or {}, None


def more_contexts(owner, name, n, ctx):
    """The rest of a PR's check contexts after the first page, or an error text."""
    nodes, page = list(ctx.get("nodes") or []), ctx.get("pageInfo") or {}
    for _ in range(PR_CONTEXT_PAGES - 1):
        if not page.get("hasNextPage"):
            return nodes, None
        query = ("query($o: String!, $n: String!) { repository(owner: $o, name: $n) { pullRequest(number: %d) "
                 "{ commits(last: 1) { nodes { commit { statusCheckRollup { %s } } } } } } }"
                 % (n, PR_CONTEXTS_GQL.format(n=n, after=f', after: "{page["endCursor"]}"')))
        data, err = gql(query, owner, name)
        if err:
            return nodes, err
        c = (((((data.get("pullRequest") or {}).get("commits") or {}).get("nodes") or [{}])[0].get("commit") or {})
             .get("statusCheckRollup") or {}).get("contexts") or {}
        nodes += c.get("nodes") or []
        page = c.get("pageInfo") or {}
    return nodes, None if not page.get("hasNextPage") else f"over {PR_CONTEXT_PAGES * 100} checks"


def pr_refs_for(words, repo):
    """[(owner/repo, n)] for PR words: owner/repo#n, or a bare n with --repo or with one repo among the watched PRs."""
    known = {}
    for ref in pr_refs():
        r, _, n = ref.rpartition("#")
        known.setdefault(n, set()).add(r)
    out = []
    for w in words:
        r, _, n = w.lstrip("#").rpartition("#") if "/" in w else ("", "", w.lstrip("#"))
        if not n.isdigit():
            raise ValueError(f"{w} is not a PR number or owner/repo#N")
        r = r or repo or (next(iter(known[n])) if len(known.get(n, ())) == 1 else "")
        if not r:
            raise ValueError(f"#{n}: give --repo owner/repo or owner/repo#{n} (no single watched repo has it)")
        out.append((r, int(n)))
    return out


def pr_digest(repo, nums):
    """One GraphQL request for up to 10 PRs of a repo: ({n: digest}, error). The digest says what a coordinator
    checks each round: state, head, merge state, review decision, the merge queue, auto-merge, the merge commit,
    unresolved threads, the latest review by a bot account and the required checks that do not pass."""
    owner, name = repo.split("/", 1)
    query = "query($o: String!, $n: String!) { repository(owner: $o, name: $n) { " + " ".join(
        f"p{n}: pullRequest(number: {n}) {{ {PR_DIGEST_GQL.format(contexts=PR_CONTEXTS_GQL.format(n=n, after=''))} }}"
        for n in nums) + " } }"
    repo_data, err = gql(query, owner, name)
    if err:
        return {}, err
    if any((repo_data.get(f"p{n}") or {}).get("state") == "OPEN" and repo_data[f"p{n}"]["mergeStateStatus"] == "UNKNOWN"
           for n in nums):
        time.sleep(3)  # GitHub computes the merge state on the first read; read once more
        repo_data = gql(query, owner, name)[0] or repo_data
    out = {}
    for n in nums:
        p = repo_data.get(f"p{n}")
        if not p:
            continue
        roll = ((((p.get("commits") or {}).get("nodes") or [{}])[0].get("commit") or {}).get("statusCheckRollup") or {})
        nodes, ctx_err = more_contexts(owner, name, n, roll.get("contexts") or {})
        latest = {}  # a rerun keeps the old run in the rollup; the newest run of a name counts, as in gh pr checks
        for c in nodes:
            if not c.get("isRequired"):
                continue
            label = c.get("name") or c.get("context") or "?"
            at = c.get("startedAt") or c.get("createdAt") or ""
            if c["__typename"] == "CheckRun" and c.get("status") != "COMPLETED":
                at = "~"  # a rerun that has not started is newer than every finished run; "~" sorts after ISO times
            if c["__typename"] == "CheckRun":
                verdict = (c.get("conclusion") or "") if c.get("status") == "COMPLETED" else (c.get("status") or "PENDING")
            else:
                verdict = c.get("state") or "PENDING"
            if label not in latest or at >= latest[label][0]:
                latest[label] = (at, verdict)
        failing = {k: v for k, (_, v) in latest.items() if v not in CHECK_PASS}
        bots = [r for r in (p.get("reviews") or {}).get("nodes") or [] if (r.get("author") or {}).get("__typename") == "Bot"]
        bot = bots[-1] if bots else None  # the latest review by a review bot (a GitHub App account)
        threads = p.get("reviewThreads") or {}
        auto = automerge_state(p)
        out[n] = {
            "ref": f"{repo}#{n}", "state": p["state"], "head": p["headRefOid"], "base": p["baseRefName"],
            "draft": p["isDraft"], "merge": p["mergeStateStatus"], "review": p.get("reviewDecision") or "none",
            "automerge": auto, "mergeCommit": (p.get("mergeCommit") or {}).get("oid"), "mergedAt": p.get("mergedAt"),
            "threads": threads.get("totalCount", 0),
            "unresolved": sum(not t.get("isResolved") for t in threads.get("nodes") or []),
            "bot": {"login": bot["author"]["login"], "state": bot["state"], "commit": (bot.get("commit") or {}).get("oid")} if bot else None,
            "requiredFailing": failing, "checksError": ctx_err,
            "url": p["url"],
        }
    return out, None


def digest_line(d):
    """One line per PR: the facts a round acts on, full SHAs where a later command compares them."""
    if d["state"] == "MERGED":
        return f"{d['ref']} MERGED sha={d['mergeCommit']} at={d['mergedAt']} base={d['base']}"
    bot = d["bot"]
    bot_text = "none" if not bot else (
        f"{bot['login']}:{bot['state']}@{(bot['commit'] or '?')[:12]}" + ("(head)" if bot["commit"] == d["head"] else "(old)"))
    req = ", ".join(f"{k}={v}" for k, v in sorted(d["requiredFailing"].items())) or "ok"
    return (f"{d['ref']} {d['state']}{' draft' if d['draft'] else ''} head={d['head'][:12]} base={d['base']} "
            f"merge={d['merge']} review={d['review']} automerge={d['automerge']} "
            f"threads={d['unresolved']}/{d['threads']} unresolved bot={bot_text} required={req}"
            + (f" (checks incomplete: {d['checksError']})" if d["checksError"] else ""))


def pr_digests(refs):
    """{(repo, n): digest or {"error": text}} for the refs, 10 PRs per request."""
    by_repo = {}
    for r, n in refs:
        by_repo.setdefault(r, []).append(n)
    out = {}
    for r, nums in by_repo.items():
        for i in range(0, len(nums), 10):
            got, err = pr_digest(r, nums[i:i + 10])
            for n in nums[i:i + 10]:
                out[(r, n)] = got.get(n) or {"ref": f"{r}#{n}", "error": err or "PR not found"}
    return out


def record(by, kind, text, pr=None, **fields):
    """A ledger line with a kind (relay, waiver, read) and its fields, so ledger --grep and the kind
    commands find it; text is what ledger prints."""
    rec = {"at": now().isoformat(), "by": by, "kind": kind, "text": text, **{k: v for k, v in fields.items() if v is not None}}
    if pr:
        rec["pr"] = pr
    with open(LEDGER, "a") as f:
        f.write(json.dumps(rec) + "\n")


def records(kind, pr=None, by=None):
    """The ledger records of a kind, oldest first."""
    out = []
    try:
        lines = open(LEDGER).read().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("kind") == kind and (pr is None or rec.get("pr") == pr) and (by is None or rec.get("by") == by):
            out.append(rec)
    return out


def relay_cmd(args):
    """relay and waiver: the user's own words that a coordinator relays, as one ledger record type. A
    waiver names the PR and what it waives. list prints them. These record words; they approve nothing."""
    if args.action == "list":
        rows = records(args.cmd, args.pr)
        for r in rows[-(args.n or len(rows) or 1):]:
            print(f"{r['at'][:19]}Z {r['by']}: {r['text']}")
        if not rows:
            print(f"no {args.cmd} records" + (f" for #{args.pr}" if args.pr else ""))
        return 0
    if not args.quote:
        print(f"{args.cmd} needs --quote with the user's own words")
        return 2
    if args.cmd == "waiver" and not args.pr:
        print("waiver needs --pr")
        return 2
    via = f" via {args.via}" if args.via else ""
    if args.cmd == "waiver":
        text = f"WAIVER #{args.pr}{via} — {args.waives}: user said \"{args.quote}\""
        record(args.by, "waiver", text, args.pr, quote=args.quote, via=args.via, waives=args.waives)
    else:
        text = f"RELAY{via}{' #' + str(args.pr) if args.pr else ''}: user said \"{args.quote}\"" + (f" — {args.about}" if args.about else "")
        record(args.by, "relay", text, args.pr, quote=args.quote, via=args.via, about=args.about)
    print(text)
    return 0


def pr_read_cmd(args, action, refs):
    """Record or compare an optional historical diff read. Todo verification owns the scope verdict."""
    if len(refs) != 1:
        print(f"pr {action} takes one PR")
        return 2
    (repo, n), = refs
    args.by = caller()
    d = pr_digests(refs)[(repo, n)]
    if "error" in d:
        print(f"{repo}#{n} error {d['error']}")
        return 1
    reads = [r for r in records("read", n, args.by) if r.get("repo") == repo]
    last = reads[-1]["head"] if reads else None
    if action == "read":
        sha = args.head or d["head"]
        if len(sha) != 40:
            print(f"--head needs a full 40-character SHA, not {sha}")
            return 2
        record(args.by, "read", f"#{n} diff read at head {sha}" + (f": {args.text}" if args.text else ""), n,
               repo=repo, head=sha)
        print(f"{repo}#{n} read at {sha}" + (" (not the current head " + d["head"] + ")" if sha != d["head"] else ""))
        return 0
    if last != d["head"]:
        if not last:
            print(f"{repo}#{n} head {d['head']}: no historical diff read recorded")
        else:
            cmp, err = gh_get(f"repos/{repo}/compare/{last}...{d['head']}")
            if err:
                print(f"{repo}#{n} compare {last[:12]}...{d['head'][:12]}: {err}")
                return 1
            print(f"{repo}#{n} read {last} -> head {d['head']}: {cmp.get('status')}, {cmp.get('ahead_by')} new commits")
            for c in cmp.get("commits") or []:
                print(f"  {c['sha'][:12]} {c['commit']['message'].splitlines()[0][:90]}")
            for f in (cmp.get("files") or [])[:40]:
                print(f"  {f['status']:<9} +{f.get('additions', 0)} -{f.get('deletions', 0)} {f['filename']}")
            print(f"  compare: https://github.com/{repo}/compare/{last}...{d['head']}")
        return 0
    print(f"{repo}#{n} head {d['head']} is the head you read; nothing new")
    return 0


def pr_cmd(args):
    """The digest of each PR: one GraphQL request per 10 PRs of a repo. Exit 1 when any PR failed.
    pr read|delta N work on the diff-read record."""
    action = args.refs[0] if args.refs[0] in ("read", "delta") else None
    words = args.refs[1:] if action else args.refs
    if action:
        try:
            return pr_read_cmd(args, action, pr_refs_for(words, args.repo))
        except ValueError as e:
            print(e)
            return 2
    try:
        refs = pr_refs_for(args.refs, args.repo)
    except ValueError as e:
        print(e)
        return 2
    got = pr_digests(refs)
    cache = (read_json(PRS_STATE) or {}).get("prs") or {}
    for d in got.values():
        last = (cache.get(d["ref"]) or {}).get("merge")
        if d.get("merge") == "UNKNOWN" and d.get("state") == "OPEN" and last and last != "UNKNOWN":
            d["merge"] = f"UNKNOWN(last={last})"  # GitHub is still computing it; the poller's last answer
    if args.json:
        print(json.dumps([got[r] for r in refs], indent=1))
    else:
        for r in refs:
            d = got[r]
            print(f"{d['ref']} error {d['error']}" if "error" in d else digest_line(d))
    return 1 if any("error" in got[r] for r in refs) else 0


# ---------------------------------------------------------------- watchers and install


def follow(paths):
    """Yield (path, line) for lines appended to the files after start, and (None, None)
    after each sweep so the caller can poll state. The client keeps the read offsets
    (mark events), so a rerun after a server restart starts where this one stopped."""
    files, resume = {}, json.loads(cenv("MOP_FOLLOW_OFFSETS") or "{}")
    for p in paths:
        open(p, "a").close()
        f = open(p)
        f.seek(0, os.SEEK_END)
        if isinstance(resume.get(p), int) and resume[p] <= f.tell():
            f.seek(resume[p])
        files[p] = f
    sent = None
    while True:
        for p, f in files.items():
            for line in f.readlines():
                if line.strip():
                    yield p, line.strip()
        offsets = {p: f.tell() for p, f in files.items()}
        if offsets != sent:
            mark(json.dumps(offsets))
            sent = offsets
        yield None, None
        nap(2)


def own_heads(me):
    """{CLASS: entry} for each class whose head (queue_head: the first ready entry that is not
    stalled) is me's (by the entry's coordinator field, so a transferred member's old ID prefix does not matter)."""
    state, heads = load(), {}
    for c in class_names():
        q = queue_head(state["queue"][c])
        if q and q["coordinator"] == me:
            heads[c] = q
    return heads


def entry_tuple(entry):
    """The fields an automatic grant is made from; it is granted only if they are unchanged."""
    return tuple(entry.get(k) for k in ("id", "coordinator", "holder", "minutes", "gib", "cpus", "commands", "worktree"))


def auto_entry(entry, machine, roster, cls):
    """True when entry's class or its member's stream has autoAcquire on."""
    if registry(machine)[cls].get("autoAcquire"):
        return True
    name = entry["holder"].partition(" ")[0]
    m = next((x for x in roster["members"].get(entry["coordinator"], []) if x["name"] == name), None)
    return bool(m and (roster["streams"].get(m.get("stream")) or {}).get("autoAcquire"))


def idle_problems(coord, m):
    """Why member m of coord may not go idle: not long-running, a PR not MERGED or CLOSED, uncommitted or
    unpushed work in its worktree, or a lease or queue entry of its own. [] when it may."""
    if m.get("role") == "scout":
        return ["a scout does not go idle; it keeps ticking or sends DONE"]
    if m.get("life") != "long-running":
        return ["the member is ephemeral (its JOIN did not say long-running): it sends LEAVE when its task is done"]
    problems = []
    prs = m.get("prs") or []
    if prs and not m.get("repo"):
        problems.append("the member has PRs but no repo; member update --repo owner/repo")
    refs = [(m["repo"], n) for n in prs] if m.get("repo") else []
    got = pr_digests(refs) if refs else {}
    for ref in refs:
        d = got[ref]
        if "error" in d:
            problems.append(f"#{ref[1]}: {d['error']}")
        elif d["state"] not in ("MERGED", "CLOSED"):
            problems.append(f"#{ref[1]} is {d['state']}: finish it, or hand it off, first")
    wt = m.get("worktree")
    if wt and os.path.isdir(wt):
        if run(["git", "-C", wt, "status", "--porcelain"]).strip():
            problems.append(f"uncommitted changes in {wt}")
        ahead = run(["git", "-C", wt, "rev-list", "--count", "@{upstream}..HEAD"]).strip()
        if ahead.isdigit() and int(ahead):
            problems.append(f"{ahead} unpushed commit(s) in {wt}")
    return problems


def idle_cmd(args):
    """The reply to a long-running member's IDLE, always. --reject (with --reason) keeps the member active and
    tells it why. Accept checks idle_problems first, then sets status idle (idleSince, wake): an idle member is
    not silent (member stale, the dashboard), not moving (C may go idle) and sends no UPDATE. Then the row
    "Idle", a ledger record (kind idle) and IDLE ACCEPTED. A new direction wakes it (member update: --status
    active, or --task, --pr or --phase). Exit 1 when a rule fails (nothing changes)."""
    me, roster = args.coordinator, load_roster()
    m = next((x for x in roster["members"].get(me, []) if x["name"] == args.name), None)
    if not m:
        print(f"{args.name} is not a member of {me}")
        return 3
    if args.reject:
        if not args.reason:
            print("idle --reject needs --reason: what is left before the member may go idle")
            return 2
        reply = f"IDLE NOT ACCEPTED — {args.name} — {args.reason}. Stay active and finish it."
        record(me, "idle", f"IDLE of {args.name} not accepted: {args.reason}", name=args.name, accepted=False)
    else:
        if not (args.wake or "").strip():
            print("idle needs --wake: what wakes the member, from its IDLE line")
            return 2
        problems = idle_problems(me, m)
        if problems:
            print("IDLE not accepted yet; nothing changed:")
            print("\n".join(f"  {x}" for x in problems))
            print(f"Reply now anyway: idle --name {args.name} --reject --reason \"<what is left>\"")
            return 1
        lock()
        try:
            roster = load_roster()
            m = next((x for x in roster["members"].get(me, []) if x["name"] == args.name), None)
            if not m:
                print(f"{args.name} is not a member of {me}")
                return 3
            m["status"], m["idleSince"], m["wake"] = "idle", now().isoformat(), args.wake.strip()
            m["updatedAt"] = now().isoformat()
            save_roster(roster)
        finally:
            unlock()
        log(f"idle {me} {args.name}")
        note(me, f"{args.name} is idle; wakes on: {args.wake.strip()}")
        reply = (f"IDLE ACCEPTED — {args.name}. You are idle: no UPDATE until you get work. Any direction from {me} "
                 f"wakes you; then send UPDATE as usual.")
        record(me, "idle", f"IDLE of {args.name} accepted; wakes on: {args.wake.strip()}", name=args.name, accepted=True)
    print(reply)
    sent = deliver(args.name, m["tool"], m["sessionId"], reply) if m.get("sessionId") and m.get("tool") in ("claude", "codex") else ""
    if sent:
        print(sent)
    if not sent or "inbox only" in sent:  # a second copy by hand after a written socket made members get it twice
        print(f"not delivered: send the line above once, by {native_route(m)}")
    return 0


def leave_cmd(args):
    """The reply to a member's LEAVE, always. --reject (with --reason) keeps the member and tells it why.
    Accept checks the done rules first: every PR of the member MERGED and, unless --no-release-check, carried
    by the latest release of its repo by full-SHA ancestry, with --validated naming the production check.
    A PR the user decided to close unmerged passes as CLOSED when --closed-by-user names it and --quote gives
    the user's words; the release check skips it. Then member remove, a ledger record (kind leave) and the reply: delivered directly where the helper
    can, and printed with the app route for your host. Exit 1 when the done rules fail (nothing changes)."""
    me, roster = args.coordinator, load_roster()
    m = next((x for x in roster["members"].get(me, []) if x["name"] == args.name), None)
    if not m:
        print(f"{args.name} is not a member of {me}")
        return 3
    prs = m.get("prs") or []
    closed = {int(str(n).lstrip("#")) for n in args.closed_by_user or []}
    if closed and not (args.quote or "").strip():
        print("leave --closed-by-user needs --quote with the user's words that decided to close it")
        return 2
    if closed - {int(n) for n in prs}:
        print(f"--closed-by-user names PRs that {args.name} does not have: {sorted(closed - {int(n) for n in prs})}")
        return 2
    if args.reject:
        if not args.reason:
            print("leave --reject needs --reason: what is left before the member may leave")
            return 2
        reply = f"LEAVE NOT ACCEPTED — {args.name} — {args.reason}. Stay enrolled; do not archive."
        record(me, "leave", f"LEAVE of {args.name} not accepted: {args.reason}", name=args.name, accepted=False)
    else:
        problems, facts = [], []
        if m.get("life") == "long-running":
            decision = (args.end_role or "").strip()
            if not decision:
                print("use idle between tasks; to end a standing role, give --end-role with the user's words")
                return 1
            facts.append(f"standing role ended by user: {decision}")
        if prs and not m.get("repo"):
            problems.append("the member has PRs but no repo; member update --repo owner/repo")
        refs = [(m["repo"], n) for n in prs] if m.get("repo") else []
        got = pr_digests(refs) if refs else {}
        for ref in refs:
            d = got[ref]
            if "error" in d:
                problems.append(f"#{ref[1]}: {d['error']}")
            elif d["state"] == "CLOSED" and int(ref[1]) in closed:
                facts.append(f"#{ref[1]} closed unmerged by the user (\"{args.quote.strip()}\")")
            elif d["state"] != "MERGED":
                problems.append(f"#{ref[1]} is {d['state']}, not MERGED"
                                + (" (closed by the user? --closed-by-user N --quote \"<user words>\")" if d["state"] == "CLOSED" else ""))
            else:
                facts.append(f"#{ref[1]} merged {d['mergeCommit']}")
        refs = [ref for ref in refs if "error" not in got[ref] and got[ref]["state"] == "MERGED"]
        if refs and not problems and not args.no_release_check:
            tag, sha, err = resolve_tag(m["repo"], "latest")
            if err:
                problems.append(err)
            for ref in refs if not err else []:
                cmp, cerr = gh_get(f"repos/{m['repo']}/compare/{got[ref]['mergeCommit']}...{sha}")
                if cerr or cmp.get("status") not in ("ahead", "identical"):
                    problems.append(f"#{ref[1]} is not in the latest release {tag}" + (f" ({cerr})" if cerr else ""))
            if not problems:
                facts.append(f"carried by {tag}")
                if not args.validated:
                    problems.append("give --validated with the production check that passed (no LEAVE before validated in prod)")
                else:
                    facts.append(f"validated: {args.validated}")
        if problems:
            print("LEAVE not accepted yet; nothing changed:")
            print("\n".join(f"  {x}" for x in problems))
            print(f"Reply now anyway: leave --name {args.name} --reject --reason \"<what is left>\"")
            return 1
        code = main(["member", "remove", "--name", args.name])
        if code:
            return code
        reply = f"LEAVE ACCEPTED — {args.name}" + (f" — {'; '.join(facts)}" if facts else "") + ". You may archive your session."
        record(me, "leave", f"LEAVE of {args.name} accepted" + (f": {'; '.join(facts)}" if facts else ""), name=args.name, accepted=True)
    print(reply)
    sent = deliver(args.name, m["tool"], m["sessionId"], reply) if m.get("sessionId") and m.get("tool") in ("claude", "codex") else ""
    if sent:
        print(sent)
    if not sent or "inbox only" in sent:  # a second copy by hand after a written socket made members get it twice
        print(f"not delivered: send the line above once, by {native_route(m)}")
    return 0


def renew_heartbeat(me):
    """While watch runs, keep me live in the roster."""
    lock()
    try:
        roster = load_roster()
        c = roster["coordinators"].get(me)
        if c and c.get("status", "active") != "idle":
            c["heartbeat"] = now().isoformat()
            save_roster(roster)
    finally:
        unlock()


def cloud_state(task, provider=None):
    # Older watch lists name only the task and member.
    if provider is None and len(CLOUD_PROVIDERS) == 1:
        provider = next(iter(CLOUD_PROVIDERS))
    if provider not in CLOUD_PROVIDERS:
        return "error cloud task provider missing or unavailable"
    return cloud_adapter(provider).cloud_state(task)


def watch_cloud(path, interval):
    """CLOUD lines for watch: a cloud task's state check can take two minutes, so it runs beside the main loop.
    The last state per task is kept beside the watch list, so a restarted watch prints only changes."""
    seen = path[:-4] + "-last.json" if path.endswith(".txt") else path + "-last.json"
    last = read_json(seen) or {}
    while True:
        for raw in open(path).read().splitlines():
            f = raw.split()
            if not f or f[0].startswith("#"):
                continue
            task = f[0].rstrip("/").rsplit("/", 1)[-1]
            line = cloud_state(task, f[2]) if len(f) > 2 else cloud_state(task)
            if last.get(f[0]) != line:
                print(f"CLOUD {f[0]} {f[1] if len(f) > 1 else '-'} {line}", flush=True)
                last[f[0]] = line
                write_json(seen, last)
        nap(interval)


def renew_heartbeat(me):
    """A connected watch keeps its coordinator live: its client runs in the coordinator's session and
    ends with it. The heartbeat round still checks the members."""
    lock()
    try:
        roster = load_roster()
        c = roster["coordinators"].get(me)
        if c:
            c["heartbeat"] = now().isoformat()
            note_route(c)
            save_roster(roster)
    finally:
        unlock()


_watching = set()
_watching_lock = threading.Lock()


def watch_cmd(args):
    """Each forwarded watch runs in a thread of the shared server."""
    with _watching_lock:
        if args.me in _watching:
            print(f"watch already active for {args.me}")
            return 0
        _watching.add(args.me)
    try:
        return watch_stream(args)
    finally:
        with _watching_lock:
            _watching.remove(args.me)


def watch_stream(args):
    """One stream for coordinator me, every 2 s:
      INBOX FROM: TEXT   messages to me or to all (among them the server's AUTO-* and POOL-EXPIRED)
      HEAD ...           an entry of mine became the first ready entry of its class
      VOTE-REQUEST ...   each open vote that waits for my vote (its INBOX request line is left out)
      PR <ref> <line>    each of my PRs (prs-<me>.txt, register/heartbeat --pr, my members' --pr): an open
                         one's state at start, then each change
      PR-WATCHER down|up the server's PR poller stopped or came back
      EXPIRED ...        each of my leases past its expiry, once per expiry, with left=N
    While it runs, it renews my heartbeat once a minute.
      CLOUD ...          a state change of a hosted task in cloud-<me>.txt, every --interval s"""
    me = args.me
    prs_path, cloud_path = os.path.join(DIR, f"prs-{me}.txt"), os.path.join(DIR, f"cloud-{me}.txt")
    for p in (prs_path, cloud_path):
        open(p, "a").close()

    def mine():
        return coordinator_prs(me)
    pr_down, last_hb = False, 0.0
    threading.Thread(target=in_run(watch_cloud), args=(cloud_path, args.interval), daemon=True).start()
    for ref, rec in ((read_json(PRS_STATE) or {}).get("prs") or {}).items():
        if ref in mine() and rec.get("line") and rec.get("state") == "OPEN":
            print(f"PR {ref} {rec['line']}", flush=True)
    for path, line in follow([INBOX, PRS_EVENTS]):
        if path == INBOX:
            try:
                rec = json.loads(line)
            except ValueError:
                print(f"INBOX {line}", flush=True)
                continue
            if rec.get("from") != me and rec.get("to") in (None, me):
                print(f"INBOX {rec.get('from')}: {rec.get('message')}", flush=True)
            continue
        if path == PRS_EVENTS:
            if line.split(" ", 2)[1:2] and line.split(" ", 2)[1] in mine():
                print(line, flush=True)
            continue
        prs = read_json(PRS_STATE) or {}
        down = time.time() - prs.get("at", 0) > 3 * (prs.get("pollS") or PRS_POLL_S) + 60
        if down != pr_down:
            pr_down = down
            print("PR-WATCHER down: no PR poll for a while; restart the server with `python3 -I <skill>/scripts/coordinator.py install`"
                  if down else "PR-WATCHER up", flush=True)
        if time.time() - last_hb >= 60:
            renew_heartbeat(me)
            last_hb = time.time()
    return 0


def install_cmd(args):
    """Runs in the calling process, not the server: it copies this skill copy's helpers and restarts the server from it."""
    here = os.path.dirname(os.path.realpath(__file__))
    if os.path.realpath(DIR) == here:
        print("this is the live copy; run install from the skill copy")
        return 2
    older = rollback(here)
    if older and not args.allow_rollback:
        print(f"refused: {older}. Bring this copy up to date (git pull, or git checkout --detach origin/main), "
              "or install from a current copy; --allow-rollback installs it anyway")
        return 3
    code = install_files(here)
    skills_src = os.path.dirname(os.path.dirname(here))
    seen = set()
    if not getattr(args, "no_sync_skills", False):
        for dst_root, mode, link_base in discover_provider_skill_roots(skills_src):
            seen.add(os.path.realpath(dst_root))
            if mode == "copy":
                sync_skills_dir(skills_src, dst_root)
            else:
                sync_skills_symlinks(skills_src, dst_root, link_base)
    for dst_root in getattr(args, "copy_skills", None) or ():
        expanded = os.path.expanduser(dst_root)
        if os.path.realpath(expanded) not in seen:
            sync_skills_dir(skills_src, expanded)
    print(restart_server(here))
    return code


def discover_provider_skill_roots(skills_src, home=None):
    """Discover installed provider skill roots and their required sync mode.

    Antigravity's read_file workspace protection boundary blocks symlinks that
    resolve into a local repository checkout outside the active workspace, so
    Antigravity skill roots always receive real file copies. Claude Code and
    ~/.agents/skills preserve their existing install style (symlinks or copies)
    when master-of-puppets is already installed there, ensuring newly added
    roles stay in sync across every active provider root.
    """
    home = os.path.expanduser("~") if home is None else os.path.abspath(home)
    roots = []
    seen = set()

    def add(path, mode, link_base=None):
        key = os.path.realpath(path) if os.path.exists(path) else os.path.abspath(path)
        if key not in seen:
            seen.add(key)
            roots.append((path, mode, link_base))

    # 1. Standard ~/.agents/skills and ~/.claude/skills (sync only if MoP is installed there)
    agents_skills = os.path.join(home, ".agents", "skills")
    claude_skills = os.path.join(home, ".claude", "skills")
    for root in (agents_skills, claude_skills):
        existing = os.path.join(root, "master-of-puppets")
        if not (os.path.isdir(root) and (os.path.islink(existing) or os.path.isdir(existing))):
            continue
        if os.path.islink(existing):
            raw = os.readlink(existing)
            resolved_parent = os.path.normpath(os.path.join(root, os.path.dirname(raw)))
            if root == claude_skills and os.path.isdir(agents_skills) and os.path.realpath(resolved_parent) == os.path.realpath(agents_skills):
                add(root, "symlink", (agents_skills, not os.path.isabs(raw)))
            else:
                add(root, "symlink", (skills_src, False))
        else:
            add(root, "copy")

    # 2. Antigravity global config (~/.gemini/config/skills) — always real copies
    gemini_cfg = os.path.join(home, ".gemini", "config")
    gemini_skills = os.path.join(gemini_cfg, "skills")
    if os.path.isdir(gemini_cfg):
        add(gemini_skills, "copy")

    # 3. T3 Code Antigravity ACP profiles (~/.t3/userdata/providers/antigravity/*/config/skills)
    t3_agy = os.path.join(home, ".t3", "userdata", "providers", "antigravity")
    if os.path.isdir(t3_agy):
        for entry in sorted(os.listdir(t3_agy)):
            sk = os.path.join(t3_agy, entry, "config", "skills")
            if os.path.isdir(sk):
                add(sk, "copy")

    return roots


def skill_roles(skills_src):
    roles = sorted(
        entry for entry in os.listdir(skills_src)
        if os.path.isfile(os.path.join(skills_src, entry, "SKILL.md"))
    )
    if not roles:
        raise SystemExit(f"no role skill directories found under {skills_src}")
    return roles


def sync_skills_symlinks(skills_src, dst_root, link_base=None):
    """Ensure every role skill in skills_src is symlinked into dst_root."""
    base_dir, relative = link_base if link_base else (skills_src, False)
    os.makedirs(dst_root, exist_ok=True)
    for role in skill_roles(skills_src):
        target_abs = os.path.join(base_dir, role)
        target = os.path.relpath(target_abs, dst_root) if relative else target_abs
        dst = os.path.join(dst_root, role)
        if os.path.islink(dst) and os.path.realpath(dst) == os.path.realpath(target_abs):
            print(f"up to date {dst}")
            continue
        if os.path.islink(dst):
            os.unlink(dst)
        elif os.path.exists(dst):
            continue
        os.symlink(target, dst)
        print(f"linked {dst} -> {target}")


def sync_skills_dir(skills_src, dst_root):
    """Copy every role skill directory from skills_src into dst_root as real files (replacing symlinks)."""
    roles = skill_roles(skills_src)
    os.makedirs(dst_root, exist_ok=True)
    for role in roles:
        src = os.path.join(skills_src, role)
        dst = os.path.join(dst_root, role)
        if not os.path.islink(dst) and os.path.exists(dst) and os.path.realpath(src) == os.path.realpath(dst):
            print(f"skipped {dst} (same as source)")
            continue
        tmp = f"{dst}.{os.getpid()}.tmp"
        old = f"{dst}.{os.getpid()}.old"
        if os.path.exists(tmp):
            shutil.rmtree(tmp)
        shutil.copytree(src, tmp, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if os.path.islink(dst):
            os.unlink(dst)
            os.replace(tmp, dst)
        elif os.path.isdir(dst):
            if os.path.exists(old):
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


def git_head(path):
    """The full commit SHA checked out at path, or None outside a git checkout."""
    out = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else None


def rollback(here):
    """Why installing from here would roll the live helpers back, or None: the copy's commit is a strict
    ancestor of the commit the last install recorded. A copy that is ahead, on another line or not in git
    passes, since only an older commit is known to drop work."""
    old, new = (read_json(SOURCE) or {}).get("commit"), git_head(here)
    if not (old and new) or old == new:
        return None
    out = subprocess.run(["git", "-C", here, "merge-base", "--is-ancestor", new, old], capture_output=True)
    if out.returncode != 0:
        return None
    return f"this copy is at {new[:12]}, older than the installed {old[:12]} (from {(read_json(SOURCE) or {}).get('path')})"


def install_files(here):
    commit = git_head(here)
    write_json(SOURCE, {"path": here, "at": now().isoformat(), **({"commit": commit} if commit else {})})
    if commit:
        print(f"installing {commit[:12]} from {here}")
    plan = []
    for name in FILES:
        src, dst = os.path.join(here, name), os.path.join(DIR, name)
        new = open(src).read()
        if os.path.exists(dst) and open(dst).read() == new:
            print(f"up to date {dst}")
        else:
            plan.append((dst, new))
    for dst, new in plan:
        tmp = f"{dst}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            f.write(new)
        os.chmod(tmp, 0o755 if dst.endswith(("coordinator.py", "puppet.py")) else 0o644)
        verb = "replaced" if os.path.exists(dst) else "installed"
        os.replace(tmp, dst)  # atomic: a session that starts now reads the old or the new file, never half of one
        print(f"{verb} {dst}")
    for name in OBSOLETE:
        path = os.path.join(DIR, name)
        if os.path.exists(path):
            os.remove(path)
            print(f"removed obsolete {path}")
    return 0


IDENTITY_FLAGS = ("--coordinator", "--by", "--from", "--me", "--name", "--sender")


def identity_flags(extra, args, p):
    """Accept an identity flag (--coordinator, --by, --from, --me, --name, --sender) that a command does
    not take, when it names the caller: the session decides who acts, so the flag changes nothing. One
    that names someone else is an error. Returns the other unknown arguments."""
    me = next((getattr(args, a, None) for a in getattr(args, "_self", None) or ()), None)
    left, i = [], 0
    while i < len(extra):
        flag, _, value = extra[i].partition("=")
        if flag in IDENTITY_FLAGS:
            if not value:
                if i + 1 >= len(extra) or extra[i + 1].startswith("--"):
                    p.error(f"{flag} needs a name")
                value, i = extra[i + 1], i + 1
            if me is None:
                try:
                    me = caller()
                except SystemExit:
                    p.error(f"{args.cmd} does not take {flag}, and this session is not a registered coordinator")
            if value != me:
                p.error(f"{flag} {value}: this session acts as {me}; the caller's session sets who acts, not a flag")
        else:
            left.append(extra[i])
        i += 1
    return left


def main(argv=None):
    p = argparse.ArgumentParser(prog="coordinator.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status", help="summary of coordinators, roles and helpers")
    st.add_argument("--brief", action="store_true")
    pk = sub.add_parser("park")
    pk.set_defaults(_self=("coordinator",))
    pk.add_argument("--name", required=True)
    pk.add_argument("--until", help="optional revisit date YYYY-MM-DD")
    upk = sub.add_parser("unpark")
    upk.set_defaults(_self=("coordinator",))
    upk.add_argument("--name", required=True)
    for kind in ("relay", "waiver"):
        rx = sub.add_parser(kind, help=f"record the user's words that you relay{' and what they waive' if kind == 'waiver' else ''}; list them")
        rx.set_defaults(_self=("by",))
        rx.add_argument("--quote", help="the user's own words, exactly")
        rx.add_argument("--via", help="the session that heard them, when not you")
        rx.add_argument("--pr", type=int)
        if kind == "waiver":
            rx.add_argument("--waives", default="E2E", help="what the user waived; default E2E")
        else:
            rx.add_argument("--about", help="what the words decide")
        rx.add_argument("action", nargs="?", choices=("list",), help="list the records")
        rx.add_argument("-n", type=int, help="list: the last N")
    se = sub.add_parser("sessions", help="compare your members with the app's live sessions")
    se.set_defaults(_self=("coordinator",))
    se.add_argument("--send", action="store_true", help="send each IDLE-WITH-WORK member its resume message")
    iv = sub.add_parser("idle", help="reply to a long-running member's IDLE: accept or --reject")
    iv.set_defaults(_self=("coordinator",))
    iv.add_argument("--name", required=True)
    iv.add_argument("--wake", help="accept: what wakes the member, from its IDLE line")
    iv.add_argument("--reject", action="store_true", help="keep the member active; --reason says what is left")
    iv.add_argument("--reason")
    lv = sub.add_parser("leave", help="reply to a member's LEAVE: accept or --reject")
    lv.set_defaults(_self=("coordinator",))
    lv.add_argument("--name", required=True)
    lv.add_argument("--reject", action="store_true", help="keep the member; --reason says what is left")
    lv.add_argument("--reason")
    lv.add_argument("--validated", help="accept: the production check that passed")
    lv.add_argument("--end-role", metavar="QUOTE", help="accept a standing member's LEAVE with the user's words ending its role")
    lv.add_argument("--no-release-check", action="store_true", help="accept: skip the release ancestry check (docs, CI-only)")
    lv.add_argument("--closed-by-user", nargs="+", action="extend", metavar="PR",
                    help="accept: these PRs may be CLOSED unmerged, by the user's decision (needs --quote)")
    lv.add_argument("--quote", help="the user's words that decided to close the --closed-by-user PRs")
    rl = sub.add_parser("release", help="read-only release checks: carries, state; never dispatches")
    rlsub = rl.add_subparsers(dest="rcmd", required=True)
    rlc = rlsub.add_parser("carries", help="whether a tag carries each PR's merge commit, by full-SHA ancestry")
    rlc.add_argument("--pr", nargs="+", action="extend", required=True, metavar="PR", help="N, #N or owner/repo#N")
    rlc.add_argument("--tag", default="latest", help="a tag, or latest (the latest release); default latest")
    rlc.add_argument("--repo", help="owner/repo for bare numbers")
    rls = rlsub.add_parser("state", help="the latest release and the newest runs of the release workflow")
    rls.add_argument("--repo", required=True)
    rls.add_argument("--workflow", help="the release workflow file, e.g. release.yml")
    rls.add_argument("--runs", type=int, default=3)
    rd = sub.add_parser("round", help="one call per heartbeat round: heartbeat, roles, helpers, silent members, inbox, PRs, release")
    rd.set_defaults(_self=("coordinator",))
    rd.add_argument("--refresh-idle-worktrees", action="store_true",
                    help="fast-forward clean, parked idle worktrees to the fetched project base")
    rd.add_argument("--focus")
    rd.add_argument("--pr", type=int, nargs="+", action="extend")
    rd.add_argument("--status", choices=("active", "idle"))
    rd.add_argument("--stale-minutes", type=int, default=30)
    rd.add_argument("--stream-minutes", type=int, default=60, help="a stream whose todos have not moved this long gets a CHECK-IN")
    rd.add_argument("--open", action="store_true", help="skip merged and closed PRs, and members silent over --open-hours")
    rd.add_argument("--open-hours", type=float, default=24)
    rd.add_argument("--active-only", action="store_true",
                    help="leave paused members out of the silent-members and sessions sections (a count shows how many)")
    rd.add_argument("--release-repo", help="also show release state for this owner/repo")
    rd.add_argument("--release-workflow", help="with --release-repo: the release workflow file")
    rd.add_argument("--timeout", type=int, default=ROUND_TIMEOUT_S, help="seconds per section")
    jn = sub.add_parser("join", help="member add from a member's JOIN line, then print its WELCOME")
    jn.set_defaults(_self=("coordinator",))
    jn.add_argument("--text", required=True, help="the JOIN line as the member sent it")
    destination = jn.add_mutually_exclusive_group()
    destination.add_argument("--session", help="session link returned by the member's host")
    destination.add_argument("--local", help="the Claude desktop session id (local_...)")
    jn.add_argument("--repo", help="owner/repo for PR links; default: the worktree's GitHub origin")
    jn.add_argument("--project-root", help="for the project rules; default: the member's worktree")
    jn.add_argument("--dry-run", action="store_true", help="print the parsed fields and the member add, change nothing")
    wl = sub.add_parser("welcome", help="print the WELCOME text for a member")
    wl.set_defaults(_self=("coordinator",))
    wl.add_argument("--name", required=True)
    wl.add_argument("--project-root", help="for the project rules; default: the member's worktree")
    pd = sub.add_parser("pr", help="the digest of PRs; pr read|delta N for diff reads")
    pd.add_argument("refs", nargs="+", metavar="PR", help="N, #N or owner/repo#N; or read|delta|auto and one PR")
    pd.add_argument("--head", help="pr read: the full SHA you read; default: the current head")
    pd.add_argument("--text", help="pr read: what the diff does, for the ledger")
    pd.add_argument("--repo", help="owner/repo for bare numbers; default: the one watched repo that has the PR")
    pd.add_argument("--json", action="store_true")
    pp = sub.add_parser("prs")
    pp.add_argument("--path", action="append", required=True, help="a glob or a directory prefix; repeat for more")
    pp.add_argument("--repo", help="only this owner/repo; also the repo for coordinator PRs that no member lists")
    cf = sub.add_parser("config")
    csub = cf.add_subparsers(dest="ccmd", required=True)
    cs = csub.add_parser("show")
    cs.add_argument("--project-root")
    cm = csub.add_parser("set-machine")
    cm.set_defaults(_self=("by",))
    cm.add_argument("--reason", help="why, for example the user's words")
    cm.add_argument("--server-port", type=int)
    cm.add_argument("--dashboard-port", type=int, help="deprecated alias for --server-port")
    cpj = csub.add_parser("set-project")
    cpj.set_defaults(_self=("by",))
    cpj.add_argument("--reason", help="why, for example the user's words")
    cpj.add_argument("--root", required=True)
    cpj.add_argument("--name")
    cpj.add_argument("--base-branch")
    cpj.add_argument("--merge-method", choices=("merge", "squash", "rebase", "auto"),
                     help="auto: run gh pr merge --auto with no method flag (merge queue or repository default)")
    ck = csub.add_parser("project-key")
    ck.add_argument("path")
    m = sub.add_parser("send", help="one message: to a coordinator, one of your members or scouts, or all live coordinators")
    m.set_defaults(_self=("sender",))
    m.add_argument("--to", required=True, help="a coordinator, one of your members or scouts, or all")
    m.add_argument("--text", required=True, help=f"plain sentences, at most {SEND_MAX} characters; details go in --file")
    m.add_argument("--file", help="a file with the details; its path is added to the message")
    m.add_argument("--direct", action="store_true", help="to a member: also try the session socket (best effort)")
    m.add_argument("--no-direct", action="store_true", help="to coordinators: the inbox record only")
    ru = sub.add_parser("rules", help="Markdown rulebooks (fleet, machine, project)")
    rusub = ru.add_subparsers(dest="rucmd", required=True)
    helpers = sub.add_parser("helper", help="manage on-demand resource routes").add_subparsers(dest="hcmd", required=True)
    roles = sub.add_parser("role", help="manage master and governor routes").add_subparsers(dest="rcmd", required=True)
    add_read_commands(sub, helpers=helpers, roles=roles, rules=rusub)
    r_add = rusub.add_parser("add", help="add an active rule to a Markdown rulebook")
    r_add.set_defaults(_self=("by",))
    r_add.add_argument("--scope", choices=RULE_SCOPES, required=True)
    r_add.add_argument("--id", required=True, help="stable slug id (e.g. r-pr-template)")
    r_add.add_argument("--title", required=True)
    r_add.add_argument("--category", default="General")
    r_add.add_argument("--body", required=True)
    r_add.add_argument("--applies", default="all", help="comma-separated roles (default: all)")
    r_add.add_argument("--project-root")
    r_add.add_argument("--reason")
    r_upd = rusub.add_parser("update", help="update an active rule in place")
    r_upd.set_defaults(_self=("by",))
    r_upd.add_argument("--scope", choices=RULE_SCOPES, required=True)
    r_upd.add_argument("--id", required=True)
    r_upd.add_argument("--title")
    r_upd.add_argument("--category")
    r_upd.add_argument("--body")
    r_upd.add_argument("--applies")
    r_upd.add_argument("--project-root")
    r_upd.add_argument("--reason")
    r_sup = rusub.add_parser("supersede", help="archive an active rule as superseded-by and add its replacement")
    r_sup.set_defaults(_self=("by",))
    r_sup.add_argument("--scope", choices=RULE_SCOPES, required=True)
    r_sup.add_argument("--old", required=True)
    r_sup.add_argument("--new", required=True)
    r_sup.add_argument("--title", required=True)
    r_sup.add_argument("--category")
    r_sup.add_argument("--body", required=True)
    r_sup.add_argument("--applies")
    r_sup.add_argument("--project-root")
    r_sup.add_argument("--reason")
    r_ret = rusub.add_parser("retire", help="archive an active rule as retired")
    r_ret.set_defaults(_self=("by",))
    r_ret.add_argument("--scope", choices=RULE_SCOPES, required=True)
    r_ret.add_argument("--id", required=True)
    r_ret.add_argument("--project-root")
    r_ret.add_argument("--reason")
    r_exp = rusub.add_parser("export", help="export fleet/project rules + archive tombstones as JSON v2")
    r_exp.set_defaults(_self=("by",))
    r_exp.add_argument("--scope", choices=("fleet", "project", "all"))
    r_exp.add_argument("--project-root")
    r_exp.add_argument("--include-machine", action="store_true")
    r_imp = rusub.add_parser("import", help="merge exported rules + archive tombstones atomically")
    r_imp.set_defaults(_self=("by",))
    r_imp.add_argument("--file")
    r_imp.add_argument("--project-root")
    r_imp.add_argument("--include-machine", action="store_true")
    for op in ("set", "remove"):
        h = helpers.add_parser(op)
        h.set_defaults(_self=("coordinator",))
        h.add_argument("--resource", required=True)
        if op == "set":
            h.add_argument("--session", required=True, help="destination thread or session ID")
            h.add_argument("--environment-id", help="linked environment containing the destination")
            h.add_argument("--title", default="")
            h.add_argument("--access", default="unspecified")
            h.add_argument("--notes", default="")
    for op in ("set", "remove"):
        rl = roles.add_parser(op)
        rl.set_defaults(_self=("coordinator",))
        rl.add_argument("--role", choices=("master", "governor"), required=True)
        if op == "set":
            rl.add_argument("--session", required=True, help="destination thread or session ID")
            rl.add_argument("--environment-id", help="linked environment containing the destination")
            rl.add_argument("--title", default="")
            rl.add_argument("--notes", default="")
    nt = sub.add_parser("note")
    nt.set_defaults(_self=("by",))
    nt.add_argument("--text", required=True)
    nt.add_argument("--pr", type=int)
    co = sub.add_parser("register")
    co.add_argument("name")
    co.add_argument("--focus", required=True)
    co.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2)")
    co.add_argument("--general", action="store_true", help="general-purpose coordinator with no fixed scope")
    ho = sub.add_parser("handoff", help="open your name to another session's register for 2 minutes")
    ho.set_defaults(_self=("name",))
    hb = sub.add_parser("heartbeat")
    hb.set_defaults(_self=("name",))
    hb.add_argument("--focus")
    hb.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2)")
    hb.add_argument("--status", choices=("active", "idle"))
    rs = sub.add_parser("resign")
    rs.set_defaults(_self=("name",))
    rs.add_argument("--to", help="hand the whole stack to this live coordinator")
    rs.add_argument("--note", help="with --to: the handoff note path")
    ad = sub.add_parser("adopt", help="take a coordinator's handed-over stack, or the members and streams of one that resigned")
    ad.set_defaults(_self=("coordinator",))
    ad.add_argument("--from", dest="source", required=True, help="the coordinator that resigned or offered")
    mb = sub.add_parser("member")
    msub = mb.add_subparsers(dest="mcmd", required=True)
    for name in ("add", "update"):
        mx = msub.add_parser(name)
        mx.set_defaults(_self=("coordinator",))
        mx.add_argument("--name", required=True)
        mx.add_argument("--tool", choices=MEMBER_TOOLS)
        mx.add_argument("--session-id")
        mx.add_argument("--worktree")
        mx.add_argument("--task")
        prs = mx.add_mutually_exclusive_group()
        prs.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed; replaces the PR list")
        if name == "update":
            prs.add_argument("--clear-prs", dest="pr", action="store_const", const=[], help="clear the member's PR list")
        mx.add_argument("--repo", help="owner/repo for PR links; default: the worktree's GitHub origin")
        mx.add_argument("--status", choices=("pending", "active", "paused", "done"))
        mx.add_argument("--phase")
        mx.add_argument("--kind", choices=("ok", "work", "warn", "done"))
        mx.add_argument("--latest")
        mx.add_argument("--session", help="session ID (alias for --session-id) or session link")
        mx.add_argument("--stream", help='stream slug; "" clears it')
        mx.add_argument("--priority", type=int, help="task priority: 0 default, higher first, below 0 for background work")
        mx.add_argument("--parent", help="the JOIN parent field: a record only; every member answers to its coordinator")
        mx.add_argument("--role", choices=("puppet", "scout"), help="puppet (default) implements; scout watches and reports, read only")
        mx.add_argument("--target-class", choices=SCOUT_CLASSES, help="scout: what it watches (references/scouts.md)")
        mx.add_argument("--targets", help="scout: the targets")
        mx.add_argument("--tick", type=float, help="scout: minutes between its checks; stale after 2 ticks with no tick")
        mx.add_argument("--end", help="scout: its end condition; omit for a long-running scout")
        mx.add_argument("--life", choices=MEMBER_LIVES, help="ephemeral (LEAVE when done) or long-running (idle between tasks)")
    mt = msub.add_parser("transfer")
    mt.set_defaults(_self=("coordinator",))
    mt.add_argument("--name", required=True)
    mt.add_argument("--to", help="the receiving live coordinator")
    mt.add_argument("--note", help="the handoff note path")
    mt.add_argument("--cancel", action="store_true", help="withdraw the offer")
    mac = msub.add_parser("accept")
    mac.set_defaults(_self=("coordinator",))
    mac.add_argument("--name", required=True)
    mac.add_argument("--from", dest="source", required=True, help="the offering coordinator")
    mr = msub.add_parser("remove")
    mr.set_defaults(_self=("coordinator",))
    mr.add_argument("--name", required=True)
    ms = msub.add_parser("stale")
    ms.set_defaults(_self=("coordinator",))
    ms.add_argument("--minutes", type=int, default=30)
    en = sub.add_parser("enroll")
    en.set_defaults(_self=("coordinator",))
    en.add_argument("--by", help="the member whose TASK REQUEST this answers")
    en.add_argument("--task", required=True)
    en.add_argument("--name")
    en.add_argument("--pr", type=int, nargs="+", action="extend")
    en.add_argument("--stream", help="stream slug (stream add)")
    en.add_argument("--priority", type=int, help="task priority")
    en.add_argument("--role", choices=("puppet", "scout"), default="puppet", help="scout: print the SCOUT ENROLLED kickoff line")
    sm = sub.add_parser("stream")
    ssub = sm.add_subparsers(dest="scmd", required=True)
    for name in ("add", "update", "close", "reopen"):
        sx = ssub.add_parser(name)
        sx.set_defaults(_self=("coordinator",))
        sx.add_argument("--name", required=True)
        if name in ("add", "update"):
            sx.add_argument("--label", help="at most 40 characters, about 4 words")
            sx.add_argument("--goal", help="one sentence, at most 140 characters")
            sx.add_argument("--pr", type=int, nargs="+", action="extend")
        if name == "update":
            sx.add_argument("--owner", help="hand the stream to this live coordinator")
    sl = ssub.add_parser("list")
    sl.add_argument("--coordinator")
    td = ssub.add_parser("todo")
    tsub = td.add_subparsers(dest="tcmd", required=True)

    def todo_parser(parent, name, *, identified=True):
        parser = parent.add_parser(name)
        parser.set_defaults(_self=("coordinator",))
        parser.add_argument("--name", required=True, help="the stream slug")
        if identified:
            parser.add_argument("--id", type=int, required=True, help="the todo ID")
        return parser

    for name in ("add", "set", "list", "show"):
        tx = todo_parser(tsub, name, identified=name in ("set", "show"))
        if name in ("add", "set"):
            tx.add_argument("--text", required=name == "add", help="one todo, at most 140 characters")
            tx.add_argument("--owner", help="the member who does it")
        if name == "set":
            tx.add_argument("--status", choices=TODO_STATUSES)
            tx.add_argument("--note", help="why it is blocked, or what changed (at most 140 characters)")
    requirements = tsub.add_parser("req").add_subparsers(dest="operation", required=True)
    for name in ("add", "remove"):
        todo_parser(requirements, name).add_argument("--text", required=True, help="the exact requirement")
    subtasks = tsub.add_parser("sub").add_subparsers(dest="operation", required=True)
    for name in ("add", "set"):
        subtask = todo_parser(subtasks, name)
        if name == "set":
            subtask.add_argument("--sub-id", required=True, type=int)
        subtask.add_argument("--text", required=name == "add")
        subtask.add_argument("--status", choices=SUBTASK_STATUSES)
        subtask.add_argument("--note")
    verification = todo_parser(tsub, "verify")
    verification.add_argument("--status", choices=("passed", "failed"), required=True)
    verification.add_argument("--pr", type=int, required=True)
    verification.add_argument("--sha", required=True, help="full SHA of the verified revision")
    verification.add_argument("--note", required=True, help="verification summary")
    ss = ssub.add_parser("stale")
    ss.set_defaults(_self=("coordinator",))
    ss.add_argument("--minutes", type=int, default=60)
    wa = sub.add_parser("watch")
    wa.set_defaults(_self=("me",))
    wa.add_argument("--interval", type=int, default=180, help="seconds between hosted task polls")
    ins = sub.add_parser("install")
    ins.add_argument("--allow-rollback", action="store_true",
                     help="install even when this copy is older than the installed commit")
    ins.add_argument("--copy-skills", action="append", default=[], metavar="DIR",
                     help="sync real file copies of all role skills into an additional DIR (replaces symlinks)")
    ins.add_argument("--no-sync-skills", action="store_true",
                     help="skip automatic syncing of detected provider skill roots")
    args, extra = p.parse_known_args(argv)
    adopt_thread_identity()
    if getattr(args, "_self", None):
        me = caller()
        for attr in args._self:
            setattr(args, attr, me)
    if extra:
        left = identity_flags(extra, args, p)
        if left:
            p.error(f"unrecognized arguments: {' '.join(left)}")
    if args.cmd == "register":
        version_warning()
    if (args.cmd in READS
            and (args.cmd != "rules" or args.rucmd in ("list", "rev", "validate"))
            and (args.cmd != "helper" or args.hcmd == "list")
            and (args.cmd != "role" or args.rcmd == "list")):
        return read_cmd(args)
    if args.cmd == "rules":
        if args.rucmd in ("export", "import"):
            return rules_sync_cmd(args)
        return rules_cmd(args)
    if args.cmd == "send":
        return send_cmd(args)
    if args.cmd == "note":
        note(args.by, args.text, args.pr)
        return 0
    unlocked = {"watch": watch_cmd, "install": install_cmd, "prs": prs_cmd,
                "pr": pr_cmd, "join": join_cmd, "welcome": welcome_cmd,
                "release": release_cmd, "round": round_cmd, "relay": relay_cmd, "waiver": relay_cmd}
    if args.cmd in unlocked:
        return unlocked[args.cmd](args)
    if args.cmd in ("park", "unpark"):
        return park_cmd(args)
    if args.cmd == "leave":
        return leave_cmd(args)
    if args.cmd == "sessions":
        return sessions_cmd(args)
    if args.cmd == "idle":
        return idle_cmd(args)

    lock()
    try:
        if args.cmd in ("register", "handoff", "heartbeat", "resign", "member", "enroll", "stream", "adopt"):
            return roster_cmd(args)
        if args.cmd == "config":
            return config_cmd(args)
        roster = load_roster()
        if args.cmd == "helper":
            resource = re.sub(r"[\s_]+", "-", args.resource.strip().lower())
            if not resource or not any(c.isalnum() for c in resource):
                p.error("give a resource name such as issue-search")
            if args.hcmd == "remove":
                roster["helpers"].pop(resource, None)
            else:
                if not args.session.strip():
                    p.error("--session requires a destination ID")
                roster["helpers"][resource] = {
                    "resource": resource, "thread_id": args.session.strip(), "title": args.title,
                    "environment_id": args.environment_id, "access": args.access, "notes": args.notes,
                }
            save_roster(roster)
            return 0
        if args.cmd == "role":
            if args.rcmd == "remove":
                roster["roles"].pop(args.role, None)
            else:
                if not args.session.strip():
                    p.error("--session requires a destination ID")
                roster["roles"][args.role] = {
                    "role": args.role, "thread_id": args.session.strip(), "title": args.title,
                    "environment_id": args.environment_id, "notes": args.notes,
                }
            save_roster(roster)
            return 0
        if args.cmd == "status":
            coords = {n: {**c, "live": live(c)} for n, c in roster["coordinators"].items()}
            if args.brief:
                for n, c in sorted(coords.items()):
                    active = sum(1 for m in roster["members"].get(n, []) if m.get("status") not in ("done", "idle"))
                    print(f"coordinator {n} ({'live' if c['live'] else 'not live'}, {c.get('status', 'active')}): {active} active members — {c.get('focus', '')}")
                for line in role_lines(roster["roles"]):
                    print(line)
                for line in helper_lines(roster["helpers"]):
                    print(line)
            else:
                print(json.dumps({"coordinators": coords, "roles": roster["roles"], "helpers": roster["helpers"]}, indent=1))
            return 0
    finally:
        unlock()


def try_allowed(argv):
    """The read-only commands MOP_TRY=1 runs in this process from this copy, before an install."""
    cmd, rest = (argv[:1] or [""])[0], argv[1:]
    if cmd == "pr":
        return (rest[:1] or [""])[0] not in ("read", "auto")
    if cmd in ("relay", "waiver"):
        return "list" in rest[:1]
    if cmd == "rules":
        return (rest[:1] or [""])[0] in ("list", "rev", "validate")
    return cmd in ("release", "welcome", "prs", "who", "roster", "whoami", "inbox", "ledger", "events")


if __name__ == "__main__":
    if sys.argv[1:2] == ["install"]:
        sys.exit(main())  # install copies this skill copy's own files, so it runs here
    if os.environ.get("MOP_TRY") == "1":
        if not try_allowed(sys.argv[1:]):
            sys.exit("MOP_TRY=1 runs only read-only commands (pr, pr delta, release, welcome, decision|relay|waiver list, "
                     "and the shared-record reads); others need the installed helpers")
        sys.exit(main())  # try this copy's read-only commands before an install
    argv = sys.argv[1:]
    if argv[:2] == ["rules", "import"] and not any(
            a in ("--file", "-h", "--help") or a.startswith("--file=") for a in argv[2:]):
        # The server has no client stdin. Keep the payload off argv and out of the checkout.
        with tempfile.NamedTemporaryFile(prefix="mop-rules-") as f:
            shutil.copyfileobj(sys.stdin.buffer, f)
            f.flush()
            sys.exit(forward("coordinator", [*argv, "--file", f.name]))
    sys.exit(forward("coordinator", argv))
