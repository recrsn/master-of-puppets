#!/usr/bin/env python3
"""Member ("puppet"), scout, master, governor and helper commands for master-of-puppets.
Members read the roster, rules, routes and shared logs, send inbox fallbacks with `tell`,
and (for scouts) record watch state with `scout`. Shared code is in moplib.py.

State lives in $MACHINE_LEASE_DIR (default ~/.local/state/machine-leases).

Usage: python3 -I puppet.py <command> ...

  roster | whoami [--session-id ID]
       coordinators (with live: heartbeat newer than 40 minutes), members, streams, roles and helpers
  host [--set HOST]
       where this session runs and which host guide to read; --set records a host not shown in env
  route [C | --coordinator C]
       the routes that reach your coordinator now, best first
  tell --text TEXT
       message your coordinator through the shared inbox when no app route works
  helper list | role list
       registered resource helpers, master and governor routes
  rules list|show|validate [--scope fleet|machine|project] [--project-root P] [--role R] [--json]
       active Markdown rulebooks
  inbox | ledger | events | who
       the shared records, read-only (coordinator.py has the same commands and flags)
  scout tick|alert|resolve|note|paused|show [--coordinator C] --name NAME ...   (scouts only)
       a scout's own watch state file, scouts/NAME.json, which C's heartbeat reads.
       tick [--state TEXT | --file PATH] [--summary TEXT] [--reread]: record a check.
       alert --fingerprint F --severity P0|P1|P2 [--kind alert|gap] --text TEXT: prints NEW,
       ESCALATED, REOPENED or SEEN. resolve --fingerprint F [--accepted --text TEXT]: prints
       RESOLVED or NOT YET. paused [--clear]: a send returned Paused. Never a secret in TEXT.
"""
import argparse
import datetime as dt
import json
import math
import os
import sys

# python3 -I keeps the script's own directory off sys.path; moplib is its sibling.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True  # no __pycache__ in the shared state dir
from moplib import (  # noqa: E402
    READS, SCOUT_SEVERITIES, SEND_MAX, add_read_commands, adopt_thread_identity,
    deliver, forward, load_roster, lock, member_of_session, note_member_route,
    now, read_cmd, say, scout_path, scout_state, scout_twins, session_identity,
    session_or_none, unlock, version_warning, write_json,
)

SEV_RANK = {s: i for i, s in enumerate(SCOUT_SEVERITIES)}  # P0 first
FLAP_TICKS = 4  # tick lengths a resolved fingerprint is remembered: real ticks run late, and the rule is 2 clean ticks
OLD_DISPLAY_LIMIT = 20  # cap per-tick OLD lines so large historical backlogs do not flood scout stdout
STATE_WARN_BYTES = 16384  # warn with ACT: COMPACT when checkpoint state exceeds 16 KiB
LATE_CURSOR_LIMIT = 500  # cap LATE cursor preview so bloated checkpoints do not flood tick stdout


def tell_cmd(args):
    """tell: a member's message to its own coordinator when no app route works: an inbox record (the
    coordinator's watch shows it), then a best-effort direct delivery. The sender is the member whose roster
    session is the caller's, so no session can write in another member's name."""
    roster = load_roster()
    coord, m = member_of_session(roster, session_identity()[0])
    if not m:
        print("this session is not a member in the roster (after /clear or a new thread the id changes): "
              "send JOIN by an app route (puppet.py route --coordinator C)")
        return 3
    text = " ".join(args.text.split())
    if len(text) > SEND_MAX:
        print(f"{len(text)} characters; at most {SEND_MAX}: put the details in a file and name its path")
        return 2
    c = roster["coordinators"].get(coord) or {}
    say(m["name"], text, coord)
    print(f"inbox: recorded for {coord}; its watch shows it")
    print(deliver(coord, c.get("tool"), c.get("sessionId"), f"[{m['name']} via puppet.py tell] {text}"))
    return 0


def scout_cmd(args):
    """A scout's own watch state file (references/scouts.md): tick, alert, resolve, paused, show.
    Only the scout itself writes it; the coordinator heartbeat reads it."""
    roster = load_roster()
    if not args.coordinator:
        found = [c for c, ms in roster["members"].items()
                 if any(x["name"] == args.name and x.get("role") == "scout" and x.get("status") != "done" for x in ms)]
        if len(found) != 1:
            print(f"{args.name} is a scout of {', '.join(found)}: give --coordinator" if found else
                  f"{args.name} is not a scout in the roster; send SCOUT JOIN first")
            return 3
        args.coordinator = found[0]
    m = next((x for x in roster["members"].get(args.coordinator, []) if x["name"] == args.name), None)
    if m is None or m.get("role") != "scout":
        print(f"{args.name} is not a scout of {args.coordinator}; send SCOUT JOIN first")
        return 3
    try:
        st = scout_state(args.name, strict=True)
    except (OSError, ValueError) as err:
        print(f"cannot read scout state for {args.name}: {err}")
        return 3
    if args.scmd == "show":
        print(json.dumps(st, indent=1))
        return 0
    t = now().isoformat()
    st.setdefault("openAlerts", [])
    st["tickMin"] = m.get("tickMin", 15)
    out = ""
    tick_min = float(st["tickMin"])
    sid = session_or_none()[0]
    warn, acts = "", []  # acts: tags on the first line, so a scout that reads only line 1 still sees them
    if sid and args.scmd != "show":
        st.setdefault("sessions", {})[sid] = t
        st["lastSession"] = sid
        st["sessions"] = {k: v for k, v in st["sessions"].items()
                          if now() - dt.datetime.fromisoformat(v) < dt.timedelta(days=1)}
        if m.get("sessionId") and sid != m["sessionId"]:
            acts.append("SESSION")
            tick = f"{float(m.get('tickMin') or 15):g}"
            join = (f"SCOUT JOIN — {args.name} — {session_or_none()[1]} {sid} — {m.get('worktree') or 'none'} — "
                    f"{m.get('targetClass', '?')} — {m.get('targets', '?')} — {m.get('end') or 'long-running'} — "
                    f"tick {tick} min — parent {m.get('parent') or 'none'}")
            warn += (f"\nSESSION: this session ({sid}) is not {args.name}'s roster session ({m['sessionId']}): "
                     f"send this SCOUT JOIN now, or stop if another session is {args.name}:\n  {join}")
        twins = [x for x in scout_twins(st) if x != sid]
        if twins:
            acts.append("TWIN")
            warn += f"\nTWIN: session {', '.join(twins)} also ticks as {args.name}: tell your coordinator; one of you must stop"
    # a fingerprint resolved less than FLAP_TICKS ticks ago that opens again is a flap, not a new alert
    st["resolved"] = {f: at for f, at in st.get("resolved", {}).items()
                      if now() - dt.datetime.fromisoformat(at) < dt.timedelta(minutes=FLAP_TICKS * tick_min)}
    prev = st.get("lastTick")
    late = (now() - dt.datetime.fromisoformat(prev)).total_seconds() / 60 if prev and args.scmd != "paused" else 0
    if late > 2 * tick_min and "missed" not in st:
        # kept until the next tick prints it: alert and resolve also move lastTick before the closing tick
        st["missed"] = {"from": prev, "to": t, "minutes": round(late), "cursor": (st.get("state") or {}).get("text")}
    if args.scmd == "tick":
        last_cmd = st.get("tickAt")  # set by tick only: alert and resolve also move lastTick within one tick
        gap = (now() - dt.datetime.fromisoformat(last_cmd)).total_seconds() / 60 if last_cmd else None
        if gap is not None and gap < tick_min / 2 and not args.reread:  # --reread follows LATE in the same turn
            acts.append("EARLY")
            warn += (f"\nEARLY: the last tick was {gap:.0f} min ago (tick {tick_min:g} min). When this turn ran no tick "
                     "before, it is a catch-up run after a wake: it is recorded; send nothing and stop this turn, unless your "
                     "coordinator asked for this tick. When this turn already ran a tick, this one only updated it: go on")
        st["tickAt"] = t
        st["lastTick"] = t
        if args.state:
            st["state"] = {"at": t, "text": args.state}
        if args.summary:
            st["summary"] = {"at": t, "text": args.summary}
        out = f"tick {t[:19]}Z; {len(st['openAlerts'])} open"
        old_alerts = [a["fingerprint"] for a in st["openAlerts"]
                      if now() - dt.datetime.fromisoformat(a["lastSeen"]) > dt.timedelta(hours=24)]
        missed = st.get("missed")
        if missed and args.reread:
            st.pop("missed")
            out += f"; window {missed['from'][:19]}Z to {missed['to'][:19]}Z read again"
            missed = None
        if old_alerts:
            acts.append(f"OLD×{len(old_alerts)}")
            out += f"; {len(old_alerts)} not seen for 24 h; if the read is blocked, track the GAP separately and keep the original lastSeen:"
            out += "".join(f"\n  OLD {f}: confirmed on reread: puppet.py scout alert --name {args.name} ... --fingerprint {f}; "
                           f"two clean ticks: puppet.py scout resolve --name {args.name} --fingerprint {f}"
                           for f in old_alerts[:OLD_DISPLAY_LIMIT])
            if len(old_alerts) > OLD_DISPLAY_LIMIT:
                out += (f"\n  ... and {len(old_alerts) - OLD_DISPLAY_LIMIT} more OLD alerts "
                        f"(run puppet.py scout show --name {args.name} for the full list)")
        if missed:
            acts.append("LATE")
            cursor = missed.get("cursor") or "(none)"
            if len(cursor) > LATE_CURSOR_LIMIT:
                cursor = cursor[:LATE_CURSOR_LIMIT] + f"... ({len(cursor)} chars; run puppet.py scout show --name {args.name})"
            out += (f"\nLATE {missed['minutes']}m: no tick from {missed['from'][:19]}Z to {missed['to'][:19]}Z; "
                    f"the cursor then was: {cursor}. Read that window again, then run "
                    f"scout tick --reread; until then each tick prints this")
        state_bytes = len(((st.get("state") or {}).get("text") or "").encode("utf-8"))
        if state_bytes > STATE_WARN_BYTES:
            acts.append("COMPACT")
            warn += (f"\nCOMPACT: checkpoint state is {state_bytes} bytes (over {STATE_WARN_BYTES} bytes); "
                     "prune resolved history and superseded notes into a compact cursor on the next tick --state/--file")
    elif args.scmd == "alert":
        old = next((a for a in st["openAlerts"] if a["fingerprint"] == args.fingerprint), None)
        if old is None:
            st["openAlerts"].append({"fingerprint": args.fingerprint, "severity": args.severity, "kind": args.kind,
                                     "text": args.text, "firstSeen": t, "lastSeen": t})
            flap = st["resolved"].pop(args.fingerprint, None)
            out = (f"REOPENED (resolved at {flap[:19]}Z): send it once, marked flapping; resolve it only after "
                   "2 clean ticks" if flap else "NEW: send it")
        else:
            worse = SEV_RANK[args.severity] < SEV_RANK[old["severity"]]
            out = f"ESCALATED {old['severity']} to {args.severity}: send it" if worse else "SEEN: do not send it again"
            old.update({"lastSeen": t, "text": args.text, "kind": args.kind,
                        "severity": args.severity if worse else old["severity"]})
        st["lastTick"] = t
    elif args.scmd == "resolve":
        accepted = bool(getattr(args, "accepted", False))
        if accepted and not (args.text or "").strip():
            print("scout resolve --accepted requires --text explaining why the alert is accepted or out of scope", file=sys.stderr)
            return 2
        cur = next((a for a in st["openAlerts"] if a["fingerprint"] == args.fingerprint), None)
        quiet = (now() - dt.datetime.fromisoformat(cur["lastSeen"])).total_seconds() / 60 if cur else 0
        slack = max(2, 0.1 * tick_min)  # a scheduled tick starts a little early: exact 2 * tick_min failed every time
        early = (not accepted) and cur and quiet < 2 * tick_min - slack  # the 2-clean-tick rule: one good read after a flaky one is not recovery
        left = [a for a in st["openAlerts"] if a["fingerprint"] != args.fingerprint or early]
        out = (f"NOT YET: {args.fingerprint} was seen {quiet:.0f} min ago; resolve it after 2 clean ticks "
               f"(in about {max(1, math.ceil(2 * tick_min - slack - quiet))} min); send nothing; "
               'for an accepted or out-of-scope closure, pass --accepted --text "<reason>"' if early
               else ("RESOLVED (accepted): no UPDATE needed" if accepted else "RESOLVED: send UPDATE recovered")
               if len(left) < len(st["openAlerts"])
               else f"{args.fingerprint} is not open")
        if len(left) < len(st["openAlerts"]):
            st["resolved"][args.fingerprint] = t
            if args.text:
                st.setdefault("resolvedWhy", {})[args.fingerprint] = args.text[:300]
                st["resolvedWhy"] = {f: w for f, w in st["resolvedWhy"].items() if f in st["resolved"]}
        st["openAlerts"] = left
        st["lastTick"] = t
    elif args.scmd == "note":  # add to the state between ticks (a coordinator's REGISTER, say): no tick, so no EARLY
        old = (st.get("state") or {}).get("text") or ""
        st["state"] = {"at": t, "text": f"{old} | {args.text}" if old else args.text}
        out = f"note added: {args.text}\nno tick recorded; the next tick --state replaces it, so carry what still matters"
    elif args.scmd == "paused":
        if args.clear:
            st.pop("pausedSince", None)
            out = "not paused"
        else:
            st.setdefault("pausedSince", t)
            out = f"paused since {st['pausedSince'][:19]}Z"
    if args.scmd == "tick":  # a tag that stays for 2 ticks was not acted on: say so, and member stale shows it
        keys = {a.split("×")[0] for a in acts} & {"OLD", "LATE"}
        since = {k: v for k, v in (st.get("actSince") or {}).items() if k in keys}
        for k in keys:
            since.setdefault(k, t)
        st["actSince"] = since
        stuck = sorted(k for k, v in since.items()
                       if now() - dt.datetime.fromisoformat(v) >= dt.timedelta(minutes=2 * tick_min))
        if stuck:
            acts.append("UNHANDLED")
            warn += (f"\nUNHANDLED {' '.join(stuck)} since {min(since[k] for k in stuck)[:16]}Z: act on each line above "
                     "per scout skill section 2; keep OLD during a known GAP until the next probe")
    write_json(scout_path(args.name), st)
    lines = (out + warn).split("\n")
    if acts:
        lines[0] += f"  ACT: {' '.join(acts)}"
    print("\n".join(lines))
    return 0


def argument_parser():
    p = argparse.ArgumentParser(prog="puppet.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    add_read_commands(sub)
    tl = sub.add_parser("tell", help="message your coordinator through the inbox when no app route works (puppet.py route)")
    tl.add_argument("--text", required=True, help=f"one message, at most {SEND_MAX} characters; never a secret")
    sc = sub.add_parser("scout", help="a scout's own watch state (references/scouts.md); never put a secret in --text, --state or --summary")
    scs = sc.add_subparsers(dest="scmd", required=True)
    for name, what in (("tick", "record a check; QUIET ticks go here only"), ("alert", "open or refresh an alert; prints whether to send it"),
                       ("resolve", "close an alert; prints whether to send UPDATE"), ("paused", "a send returned Paused"),
                       ("show", "print the state file"), ("note", "add a line to the state without a tick")):
        x = scs.add_parser(name, help=what)
        x.add_argument("--coordinator", help="default: the one coordinator whose roster has you as a scout")
        x.add_argument("--name", required=True, help="your scout name")
        if name == "tick":
            checkpoint = x.add_mutually_exclusive_group()
            checkpoint.add_argument("--state", help="this tick's own state (counters, coverage, cursor or checkpoint); it replaces "
                           "the last one and never touches the daily summary")
            checkpoint.add_argument("--file", help="read the replacement checkpoint from a UTF-8 file")
            x.add_argument("--summary", help="the daily SUMMARY, kept in the file instead of a message")
            x.add_argument("--reread", action="store_true", help="you read the LATE window again: clears LATE")
        if name in ("alert", "resolve"):
            x.add_argument("--fingerprint", required=True, help="monitor or issue id plus the cause")
        if name == "alert":
            x.add_argument("--severity", required=True, choices=SCOUT_SEVERITIES)
            x.add_argument("--kind", choices=("alert", "gap"), default="alert", help="gap: your own read failed")
            x.add_argument("--text", required=True, help="one line; the location of a secret, never its value")
        if name == "resolve":
            x.add_argument("--accepted", action="store_true",
                           help="close an accepted or out-of-scope alert immediately without waiting 2 clean ticks (requires --text)")
            x.add_argument("--text", help="why it is resolved (one line), kept with the resolution")
        if name == "note":
            x.add_argument("--text", required=True, help="one line added to the state; never a secret")
        if name == "paused":
            x.add_argument("--clear", action="store_true", help="sends work again")
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    p = argument_parser()
    args = p.parse_args(argv)
    adopt_thread_identity()  # a provider switch in a T3 Code thread keeps the member's name
    note_member_route()
    if args.cmd == "scout":
        if args.scmd == "show":
            return scout_cmd(args)
        if args.scmd == "tick" and args.file is not None:
            if not os.path.isfile(args.file):
                p.error(f"checkpoint is not a regular file: {args.file}")
            try:
                with open(args.file, encoding="utf-8", newline="") as checkpoint:
                    args.state = checkpoint.read()
            except (OSError, UnicodeError) as err:
                p.error(f"cannot read checkpoint: {err}")
        lock()
        try:
            return scout_cmd(args)
        finally:
            unlock()
    if args.cmd == "tell":
        return tell_cmd(args)
    if args.cmd in ("roster", "whoami"):
        version_warning(member=True)
    if args.cmd in READS:
        return read_cmd(args)
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "-h" in argv or "--help" in argv:
        # argparse exits on help. If parsing returns, the command still belongs on the server.
        argument_parser().parse_args(argv)
    sys.exit(forward("puppet", argv))
